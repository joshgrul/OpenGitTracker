"""Send a formatted push to the destinations configured on this server."""

import json
import re
import smtplib
import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NotificationError(Exception):
    """A delivery failed. The message is safe to log."""


@dataclass(frozen=True)
class Notifier:
    name: str
    send: Callable[[dict], None] = field(repr=False)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _webhook_url(value, name, hosts, pattern):
    try:
        value_parts = urlsplit(value)
    except ValueError:
        raise ValueError(f"{name} must be a valid incoming webhook URL") from None
    if (
        value != value.strip()
        or any(char.isspace() or ord(char) < 32 for char in value)
        or value_parts.scheme != "https"
        or value_parts.netloc not in hosts
        or not re.fullmatch(pattern, value_parts.path, re.ASCII)
        or value_parts.query
        or value_parts.fragment
    ):
        raise ValueError(f"{name} must be a valid incoming webhook URL")
    return value


def _post_json(url, payload):
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "OpenGitTracker/1.0",
        },
        method="POST",
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            if not 200 <= response.status < 300:
                raise NotificationError(f"Webhook returned HTTP {response.status}")
    except HTTPError as error:
        error.close()
        raise NotificationError(f"Webhook returned HTTP {error.code}") from None
    except (URLError, OSError):
        raise NotificationError("Webhook connection failed") from None


def _shorten(text, limit):
    data = text.encode("utf-16-le")
    if len(data) <= 2 * limit:
        return text
    return data[: 2 * (limit - 3)].decode("utf-16-le", errors="ignore") + "..."


def _message_text(message):
    return "\n".join([message["title"], *message["lines"]])


def _discord(url):
    def send(message):
        text = re.sub(r"([\\`*_~|<>\[\]])", r"\\\1", _message_text(message))
        link = f"\n<{message['url']}>" if message.get("url") else ""
        link_size = len(link.encode("utf-16-le")) // 2
        _post_json(
            url + "?wait=true",
            {
                "content": _shorten(text, 2000 - link_size) + link,
                "allowed_mentions": {"parse": []},
            },
        )

    return Notifier("discord", send)


def _slack(url):
    def send(message):
        section = {
            "type": "section",
            "text": {"type": "plain_text", "text": _shorten(_message_text(message), 2900)},
        }
        if message.get("url"):
            section["accessory"] = {
                "type": "button",
                "text": {"type": "plain_text", "text": "View on GitHub"},
                "url": message["url"],
                "action_id": "view_github_push",
            }
        title = message["title"].replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        _post_json(
            url,
            {
                "text": _shorten(title, 300),
                "mrkdwn": False,
                "unfurl_links": False,
                "unfurl_media": False,
                "blocks": [section],
            },
        )

    return Notifier("slack", send)


def _email(env):
    required = ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM", "SMTP_TO")
    missing = [name for name in required if not env.get(name)]
    if missing:
        raise ValueError("Missing email settings: " + ", ".join(missing))
    tls = env.get("SMTP_TLS", "starttls")
    if tls not in {"starttls", "implicit"}:
        raise ValueError("SMTP_TLS must be starttls or implicit")
    try:
        port = int(env.get("SMTP_PORT", "465" if tls == "implicit" else "587"))
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise ValueError("SMTP_PORT must be between 1 and 65535") from None
    try:
        sender = Address(addr_spec=env["SMTP_FROM"])
        recipient = Address(addr_spec=env["SMTP_TO"])
        if not all(a.username and a.domain for a in (sender, recipient)):
            raise ValueError
    except (ValueError, IndexError, HeaderParseError):
        raise ValueError("SMTP_FROM and SMTP_TO each need one email address") from None

    def send(message):
        email = EmailMessage()
        email["From"] = sender
        email["To"] = recipient
        email["Subject"] = message["title"]
        body = _message_text(message)
        if message.get("url"):
            body += "\n\n" + message["url"]
        email.set_content(body)
        context = ssl.create_default_context()
        connection = None
        try:
            if tls == "implicit":
                connection = smtplib.SMTP_SSL(env["SMTP_HOST"], port, timeout=10, context=context)
            else:
                connection = smtplib.SMTP(env["SMTP_HOST"], port, timeout=10)
                connection.starttls(context=context)
            connection.login(env["SMTP_USER"], env["SMTP_PASSWORD"])
            connection.send_message(email)
        except (smtplib.SMTPException, OSError):
            raise NotificationError("SMTP delivery failed") from None
        finally:
            if connection is not None:
                connection.close()

    return Notifier("email", send)


def create_notifiers(env: Mapping[str, str]) -> list[Notifier]:
    notifiers = []
    if any(env.get(name) for name in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM", "SMTP_TO")):
        notifiers.append(_email(env))
    if discord := env.get("DISCORD_WEBHOOK_URL"):
        notifiers.append(_discord(_webhook_url(
            discord,
            "DISCORD_WEBHOOK_URL",
            {"discord.com"},
            r"/api(?:/v[0-9]+)?/webhooks/[0-9]+/[A-Za-z0-9_-]+",
        )))
    if slack := env.get("SLACK_WEBHOOK_URL"):
        notifiers.append(_slack(_webhook_url(
            slack,
            "SLACK_WEBHOOK_URL",
            {"hooks.slack.com", "hooks.slack-gov.com"},
            r"/services/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+",
        )))
    if not notifiers:
        raise ValueError("Configure email, Discord, or Slack before starting OpenGitTracker")
    return notifiers
