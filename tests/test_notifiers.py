import smtplib
import unittest
from unittest.mock import patch

from opengittracker.notifiers import NotificationError, create_notifiers


MESSAGE = {
    "title": "owner/project: Updated branch main",
    "lines": ["a1b2c3d  Keep <@everyone> and the markup **plain**"],
    "url": "https://github.com/owner/project/compare/abc...def",
}


class NotificationTests(unittest.TestCase):
    def test_discord_uses_channel_webhook_and_disables_mentions(self):
        url = "https://discord.com/api/webhooks/123/test_token"
        with patch("opengittracker.notifiers._post_json") as post:
            create_notifiers({"DISCORD_WEBHOOK_URL": url})[0].send(MESSAGE)
        requested_url, payload = post.call_args.args
        self.assertEqual(requested_url, url + "?wait=true")
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertIn(r"\*\*plain\*\*", payload["content"])
        self.assertTrue(payload["content"].endswith(f"<{MESSAGE['url']}>"))

    def test_slack_uses_plain_text_with_separate_github_button(self):
        url = "https://hooks.slack.com/services/T123/B123/test_token"
        with patch("opengittracker.notifiers._post_json") as post:
            create_notifiers({"SLACK_WEBHOOK_URL": url})[0].send(MESSAGE)
        requested_url, payload = post.call_args.args
        section = payload["blocks"][0]
        self.assertEqual(requested_url, url)
        self.assertEqual(section["text"]["type"], "plain_text")
        self.assertFalse(payload["unfurl_links"])
        self.assertEqual(section["accessory"]["url"], MESSAGE["url"])

    def test_webhook_rejects_non_provider_hosts_without_exposing_url(self):
        url = "https://discord.com.example.com/api/webhooks/123/private_value"
        with self.assertRaisesRegex(ValueError, "^DISCORD_WEBHOOK_URL must be a valid incoming webhook URL$"):
            create_notifiers({"DISCORD_WEBHOOK_URL": url})

    def test_email_requires_tls_before_credentials_and_message(self):
        settings = {
            "SMTP_HOST": "smtp.example.com", "SMTP_USER": "user",
            "SMTP_PASSWORD": "test", "SMTP_FROM": "sender@example.com",
            "SMTP_TO": "reader@example.com",
        }
        with patch("opengittracker.notifiers.smtplib.SMTP") as smtp:
            create_notifiers(settings)[0].send(MESSAGE)
        smtp.assert_called_once_with("smtp.example.com", 587, timeout=10)
        connection = smtp.return_value
        self.assertEqual([call[0] for call in connection.method_calls], [
            "starttls", "login", "send_message", "close",
        ])
        email = connection.send_message.call_args.args[0]
        self.assertEqual(email["To"], "reader@example.com")
        self.assertEqual(email["Subject"], MESSAGE["title"])
        self.assertIn(MESSAGE["url"], email.get_content())

    def test_smtp_failure_does_not_leak_provider_response(self):
        settings = {
            "SMTP_HOST": "smtp.example.com", "SMTP_USER": "user",
            "SMTP_PASSWORD": "test", "SMTP_FROM": "sender@example.com",
            "SMTP_TO": "reader@example.com", "SMTP_TLS": "implicit",
        }
        with patch("opengittracker.notifiers.smtplib.SMTP_SSL") as smtp:
            smtp.return_value.login.side_effect = smtplib.SMTPAuthenticationError(535, b"private response")
            with self.assertRaisesRegex(NotificationError, "^SMTP delivery failed$"):
                create_notifiers(settings)[0].send(MESSAGE)
        self.assertEqual(smtp.call_args.args, ("smtp.example.com", 465))
