import hashlib
import hmac
import http.client
import json
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from opengittracker.github import verify_signature
from opengittracker.server import create_tracker_server
from opengittracker.state import DeliveryState


_SECRET = "example-test-only-secret-with-enough-characters"
_BEFORE = "a" * 40
_AFTER = "b" * 40


def _push(**overrides):
    return {
        "repository": {"full_name": "sample/docs"},
        "ref": "refs/heads/main",
        "before": _BEFORE,
        "after": _AFTER,
        "commits": [{"id": _AFTER, "message": "Update résumé\n\nDetails"}],
        **overrides,
    }


class _Recorder:
    def __init__(self, name, fails=0):
        self.name = name
        self.fails = fails
        self.calls = []

    def send(self, message):
        self.calls.append(message)
        if len(self.calls) <= self.fails:
            raise RuntimeError("temporary test failure")


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.state_file = Path(self.directory.name, "state.sqlite3")
        self.server = None
        self.addCleanup(self.stop)

    def start(self, *channels, repositories=(), retry_delays=(0,)):
        self.server = create_tracker_server(
            secret=_SECRET,
            notifiers=channels,
            state_file=self.state_file,
            repositories=repositories,
            port=0,
            retry_delays=retry_delays,
        )
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.thread.join(timeout=3)
            self.server.server_close()
            self.server = None

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.request(method, path, body, headers or {})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def post(self, payload, *, delivery_id=None, secret=_SECRET, event="push"):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        signature = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        return self.request(
            "POST",
            "/webhooks/github",
            body,
            {
                "Content-Type": "application/json",
                "X-Hub-Signature-256": f"sha256={signature}",
                "X-GitHub-Delivery": delivery_id if delivery_id is not None else str(uuid.uuid4()),
                "X-GitHub-Event": event,
            },
        )

    def wait_for_jobs(self, expected):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            connection = sqlite3.connect(self.state_file)
            try:
                jobs = connection.execute("SELECT channel, status FROM jobs ORDER BY channel").fetchall()
            finally:
                connection.close()
            if jobs == expected:
                return
            time.sleep(0.02)
        self.assertEqual(jobs, expected)

    def test_signature_matches_github_reference(self):
        self.assertTrue(verify_signature(
            b"It's a Secret to Everybody",
            b"Hello, World!",
            "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17",
        ))

    def test_health_signed_push_and_deduplication_across_restart(self):
        channel = _Recorder("email")
        self.start(channel)
        delivery_id = str(uuid.uuid4())
        self.assertEqual(self.request("GET", "/healthz"), (200, {"status": "ok"}))
        self.assertEqual(self.post(_push(), delivery_id=delivery_id)[0], 202)
        self.wait_for_jobs([("email", "sent")])
        self.assertEqual(channel.calls, [{
            "title": "sample/docs: Updated branch main",
            "lines": ["bbbbbbb  Update résumé"],
            "url": f"https://github.com/sample/docs/compare/{_BEFORE}...{_AFTER}",
        }])
        self.stop()

        restarted_channel = _Recorder("email")
        self.start(restarted_channel)
        self.assertEqual(self.post(_push(), delivery_id=delivery_id)[0], 200)
        self.assertEqual(self.post(_push(forced=True), delivery_id=delivery_id)[0], 409)
        self.assertEqual(restarted_channel.calls, [])

    def test_ignores_ping_and_other_repositories_and_rejects_invalid_requests(self):
        channel = _Recorder("discord")
        self.start(channel, repositories=("Sample/Docs",))
        self.assertEqual(self.post({}, event="ping")[0], 200)
        self.assertEqual(self.post(_push(repository={"full_name": "other/docs"}))[0], 200)
        self.assertEqual(self.post(_push(), secret="incorrect-fixture-secret")[0], 401)
        self.assertEqual(self.post(_push(ref=""))[0], 400)
        self.assertEqual(self.post(_push(), delivery_id="missing-id")[0], 400)
        self.assertEqual(channel.calls, [])

    def test_automatically_retries_only_the_failed_channel(self):
        email = _Recorder("email")
        slack = _Recorder("slack", fails=1)
        self.start(email, slack)
        deletion = _push(ref="refs/tags/v1.0", after="0" * 40, commits=[])
        self.assertEqual(self.post(deletion)[0], 202)
        self.wait_for_jobs([("email", "sent"), ("slack", "sent")])
        self.assertEqual(len(email.calls), 1)
        self.assertEqual(len(slack.calls), 2)
        self.assertEqual(email.calls[0]["title"], "sample/docs: Deleted tag v1.0")

    def test_redelivery_retries_exhausted_channel_only(self):
        first_email = _Recorder("email")
        first_slack = _Recorder("slack", fails=1)
        delivery_id = str(uuid.uuid4())
        self.start(first_email, first_slack, retry_delays=())
        self.assertEqual(self.post(_push(), delivery_id=delivery_id)[0], 202)
        self.wait_for_jobs([("email", "sent"), ("slack", "failed")])
        self.stop()

        email = _Recorder("email")
        slack = _Recorder("slack")
        self.start(email, slack)
        self.assertEqual(self.post(_push(), delivery_id=delivery_id)[0], 202)
        self.wait_for_jobs([("email", "sent"), ("slack", "sent")])
        self.assertEqual(len(slack.calls), 1)
        self.assertEqual(email.calls, [])

    def test_worker_recovers_a_queued_notification_on_startup(self):
        state = DeliveryState(self.state_file)
        message = {"title": "Pending alert", "lines": [], "url": None}
        try:
            state.enqueue(str(uuid.uuid4()), "test-fingerprint", message, ["discord"])
        finally:
            state.close()

        channel = _Recorder("discord")
        self.start(channel)
        self.wait_for_jobs([("discord", "sent")])
        self.assertEqual(channel.calls, [message])

    def test_worker_does_not_resend_if_recording_success_needs_a_retry(self):
        email = _Recorder("email")
        self.start(email)
        finish_attempt = self.server.state.finish_attempt
        outcomes = iter((sqlite3.OperationalError("database temporarily unavailable"), None))

        def finish(*args):
            error = next(outcomes)
            if error:
                raise error
            finish_attempt(*args)

        with patch.object(self.server.state, "finish_attempt", side_effect=finish):
            self.assertEqual(self.post(_push())[0], 202)
            self.wait_for_jobs([("email", "sent")])
        self.assertEqual(len(email.calls), 1)
