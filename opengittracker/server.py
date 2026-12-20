"""Receive GitHub pushes and deliver queued notifications."""

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .github import DELIVERY_ID, SIGNATURE, format_push, valid_repository, verify_signature
from .notifiers import create_notifiers
from .state import DeliveryConflict, DeliveryState, QueueFull


_MAX_BODY = 25 * 1024 * 1024
_RETRY_DELAYS = (2, 10, 60, 300, 900, 3600, 21600)
_CHANNEL_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_LOG = logging.getLogger("opengittracker")


class _WebhookHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def log_message(self, *_args):
        # Request paths and headers are not needed in application logs.
        pass

    def _reply(self, status, message):
        body = json.dumps({"status": message}).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/healthz":
            self._reply(200, "ok")
        else:
            self._reply(404, "not found")

    def do_POST(self):
        if self.path != "/webhooks/github":
            self._reply(404, "not found")
            return
        if self.headers.get("Transfer-Encoding") is not None:
            self._reply(400, "send a request with Content-Length")
            return

        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,12}", lengths[0]):
            self._reply(411, "valid Content-Length required")
            return
        size = int(lengths[0])
        if size > _MAX_BODY:
            self._reply(413, "request body too large")
            return
        if self.headers.get_content_type() != "application/json":
            self._reply(415, "application/json required")
            return

        signature = self.headers.get("X-Hub-Signature-256", "")
        if SIGNATURE.fullmatch(signature) is None:
            self._reply(401, "signature rejected")
            return
        body = self.rfile.read(size)
        if len(body) != size:
            self._reply(400, "incomplete request body")
            return
        if not verify_signature(self.server.secret, body, signature):
            self._reply(401, "signature rejected")
            return

        event = self.headers.get("X-GitHub-Event")
        if event != "push":
            self._reply(200, "event ignored")
            return
        delivery_id = self.headers.get("X-GitHub-Delivery", "").lower()
        if DELIVERY_ID.fullmatch(delivery_id) is None:
            self._reply(400, "invalid delivery ID")
            return
        try:
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Expected a JSON object")
            message = format_push(payload, self.server.repositories)
        except (ValueError, RecursionError):
            self._reply(400, "invalid push payload")
            return
        if message is None:
            self._reply(200, "repository ignored")
            return

        fingerprint = hashlib.sha256(body).hexdigest()
        try:
            queued = self.server.state.enqueue(delivery_id, fingerprint, message, self.server.notifiers)
        except DeliveryConflict:
            self._reply(409, "delivery ID already used for a different request")
            return
        except (QueueFull, sqlite3.Error):
            self._reply(503, "delivery queue unavailable")
            return
        if queued:
            self.server.wake_worker.set()
            self._reply(202, "accepted")
        else:
            self._reply(200, "already accepted")


class _TrackerServer(ThreadingHTTPServer):
    daemon_threads = False
    request_queue_size = 16

    def __init__(self, address, *, secret, notifiers, state, repositories, retry_delays):
        super().__init__(address, _WebhookHandler)
        self.secret = secret
        self.notifiers = notifiers
        self.state = state
        self.repositories = repositories
        self.retry_delays = retry_delays
        self.wake_worker = threading.Event()
        self._stopping = threading.Event()
        self._connections = threading.BoundedSemaphore(8)
        self._worker = threading.Thread(target=self._work, name="notification-worker", daemon=True)
        self._worker.start()

    def process_request(self, request, client_address):
        if not self._connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()

    def _work(self):
        finished = None
        while not self._stopping.is_set():
            self.wake_worker.clear()
            try:
                if finished is None:
                    job = self.state.next_job()
                    if job is not None:
                        finished = self._deliver(*job)
                if finished is not None:
                    self.state.finish_attempt(*finished)
                    finished = None
                    continue
            except sqlite3.Error:
                _LOG.warning("Could not update the notification queue")
            self.wake_worker.wait(timeout=1)

    def _deliver(self, delivery_id, channel, attempts, message_json):
        try:
            self.notifiers[channel].send(json.loads(message_json))
        except Exception:
            if attempts < len(self.retry_delays):
                _LOG.warning("Delivery %s to %s failed and will retry", delivery_id, channel)
                return delivery_id, channel, attempts + 1, "pending", self.retry_delays[attempts]
            _LOG.error("Delivery %s to %s failed after all attempts", delivery_id, channel)
            return delivery_id, channel, attempts + 1, "failed", 0
        return delivery_id, channel, attempts + 1, "sent", 0

    def server_close(self):
        super().server_close()
        if hasattr(self, "_stopping") and not self._stopping.is_set():
            self._stopping.set()
            self.wake_worker.set()
            self._worker.join()
            self.state.close()


def create_tracker_server(
    *, secret, notifiers, state_file, repositories=(), host="127.0.0.1", port=3000, retry_delays=_RETRY_DELAYS
):
    if not isinstance(secret, str) or not 32 <= len(secret) <= 250:
        raise ValueError("GITHUB_WEBHOOK_SECRET must contain 32 to 250 characters")
    if any(not valid_repository(repository) for repository in repositories):
        raise ValueError("TRACKER_REPOSITORIES must contain comma-separated owner/repo names")
    allowed_repositories = frozenset(repository.casefold() for repository in repositories)
    channels = {}
    for notifier in notifiers:
        if not _CHANNEL_NAME.fullmatch(notifier.name) or notifier.name in channels:
            raise ValueError("Notification channel names must be valid and unique")
        channels[notifier.name] = notifier
    if not channels:
        raise ValueError("Configure at least one notification channel")

    state = DeliveryState(state_file)
    try:
        return _TrackerServer(
            (host, port),
            secret=secret.encode("utf-8"),
            notifiers=channels,
            state=state,
            repositories=allowed_repositories,
            retry_delays=retry_delays,
        )
    except Exception:
        state.close()
        raise


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    env = os.environ
    try:
        port = int(env.get("PORT", "3000"))
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        _LOG.error("PORT must be an integer between 1 and 65535")
        return 1
    repositories = [item.strip() for item in env.get("TRACKER_REPOSITORIES", "").split(",") if item.strip()]
    try:
        server = create_tracker_server(
            secret=env.get("GITHUB_WEBHOOK_SECRET", ""),
            notifiers=create_notifiers(env),
            state_file=env.get("TRACKER_STATE_FILE", ".data/deliveries.sqlite3"),
            repositories=repositories,
            host=env.get("HOST", "127.0.0.1"),
            port=port,
        )
    except ValueError as error:
        _LOG.error("%s", error)
        return 1
    except (OSError, sqlite3.Error):
        _LOG.error("Could not open the HTTP listener or notification state")
        return 1

    with server:
        _LOG.info("OpenGitTracker listening on port %s", port)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
