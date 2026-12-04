"""Offline SMTP and durable discovery/delivery regression tests."""
import json
import os
from pathlib import Path
import smtplib
import tempfile
import unittest
from unittest.mock import Mock, patch

import watcher


class SMTPDeliveryTests(unittest.TestCase):
    def setUp(self):
        config = patch.dict(os.environ, {
            "SMTP_HOST": "mail.example.invalid", "SMTP_PORT": "465",
            "SMTP_USERNAME": "test@example.invalid", "SMTP_PASSWORD": "sample-only",
            "EMAIL_TO": "inbox@example.invalid",
        })
        self.addCleanup(config.stop)
        config.start()

    def test_login_disconnect_is_safe_to_retry_once_with_stable_id(self):
        first, second = Mock(), Mock()
        first.login.side_effect = smtplib.SMTPServerDisconnected("receiver private detail")
        second.sendmail.return_value = {}
        with patch.object(watcher.smtplib, "SMTP_SSL", side_effect=[first, second]), \
                patch.object(watcher.time, "sleep") as wait:
            watcher.send_email("Digest", "<b>test</b>", message_id="stable")
        first.sendmail.assert_not_called()
        first.close.assert_called_once()
        second.sendmail.assert_called_once()
        self.assertIn("Message-ID: <stable@internship-watcher.invalid>",
                      second.sendmail.call_args.args[2])
        wait.assert_called_once_with(2)

    def test_auth_refusal_is_never_retried_and_secret_response_is_not_exposed(self):
        conn = Mock()
        conn.login.side_effect = smtplib.SMTPAuthenticationError(535, b"sensitive receiver detail")
        with patch.object(watcher.smtplib, "SMTP_SSL", return_value=conn) as ssl:
            with self.assertRaises(watcher.MailDeliveryError) as raised:
                watcher.send_email("Digest", "test")
        ssl.assert_called_once()
        conn.sendmail.assert_not_called()
        self.assertIn("535", str(raised.exception))
        self.assertNotIn("sensitive", str(raised.exception))
        self.assertFalse(raised.exception.uncertain)

    def test_data_disconnect_is_ambiguous_and_never_retried_inline(self):
        conn = Mock()
        conn.sendmail.side_effect = smtplib.SMTPServerDisconnected("result unknown")
        with patch.object(watcher.smtplib, "SMTP_SSL", return_value=conn) as ssl:
            with self.assertRaises(watcher.MailDeliveryError) as raised:
                watcher.send_email("Digest", "test")
        ssl.assert_called_once()
        conn.sendmail.assert_called_once()
        self.assertTrue(raised.exception.uncertain)

    def test_explicit_data_rejection_is_not_ambiguous(self):
        conn = Mock()
        conn.sendmail.side_effect = smtplib.SMTPDataError(451, b"explicit rejection")
        with patch.object(watcher.smtplib, "SMTP_SSL", return_value=conn):
            with self.assertRaises(watcher.MailDeliveryError) as raised:
                watcher.send_email("Digest", "test")
        self.assertFalse(raised.exception.uncertain)

    def test_cleanup_error_after_accepted_data_does_not_resend(self):
        conn = Mock()
        conn.sendmail.return_value = {}
        conn.close.side_effect = OSError("cleanup failed")
        with patch.object(watcher.smtplib, "SMTP_SSL", return_value=conn):
            watcher.send_email("Digest", "test")
        conn.sendmail.assert_called_once()


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "state.json"
        guard = patch.object(watcher, "SEEN_FILE", self.path)
        self.addCleanup(guard.stop)
        guard.start()

    def test_legacy_state_migrates_and_partial_batch_delivery_survives_restart(self):
        legacy = {"legacy:job": {"title": "Existing"}}
        self.path.write_text(json.dumps(legacy))
        watcher.stage_state(watcher.load_seen_state(), [("First", "a"), ("Second", "b")])
        before = watcher.load_seen_state()
        self.assertEqual(before["legacy:job"], legacy["legacy:job"])
        ids = [item["id"] for item in watcher.pending_mail(before)]
        with patch.object(watcher, "send_email", side_effect=[
                None, watcher.MailDeliveryError("SMTP unavailable")]) as send:
            with self.assertRaises(watcher.MailDeliveryError):
                watcher.deliver_pending_mail()
        self.assertEqual(send.call_count, 2)
        self.assertEqual([item["id"] for item in watcher.pending_mail(watcher.load_seen_state())],
                         ids[1:])
        with patch.object(watcher, "send_email") as resumed:
            watcher.deliver_pending_mail()
        resumed.assert_called_once_with("Second", "b", message_id=ids[1])
        self.assertEqual(watcher.load_seen_state(), legacy)

    def test_ambiguity_is_bounded_and_retained_for_manual_retry(self):
        watcher.stage_state({}, [("Unknown", "a")])
        with patch.object(watcher, "send_email",
                          side_effect=watcher.MailDeliveryError("Unknown", uncertain=True)) as send:
            for _ in range(2):
                with self.assertRaises(watcher.MailDeliveryError):
                    watcher.deliver_pending_mail()
            watcher.deliver_pending_mail()
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args_list[0], send.call_args_list[1])
        queued = watcher.pending_mail(watcher.load_seen_state())
        self.assertEqual(queued[0]["uncertain_attempts"], 2)
        with patch.object(watcher, "send_email") as manual:
            watcher.deliver_pending_mail(retry_uncertain=True)
        manual.assert_called_once_with("Unknown", "a", message_id=queued[0]["id"])
        self.assertEqual(watcher.pending_mail(watcher.load_seen_state()), [])

    def test_accepted_messages_are_not_sent_when_staging(self):
        source = "Example"
        guard = watcher.SOURCE_PREFIX + source.lower()
        self.path.write_text(json.dumps({guard: {"warmed": True}}))
        job = dict(id="new", title="Firmware Intern", location="Atlanta, GA",
                   url="https://example.invalid/job", bypass_filters=True)
        config = {"firms": [{"name": source, "ats": "github_md"}]}
        with patch.dict(os.environ, {"DIGEST_MODE": "0", "GITHUB_STEP_SUMMARY": ""}), \
                patch.object(watcher, "load_config", return_value=config), \
                patch.dict(watcher.FETCHERS, {"github_md": lambda _: [job.copy()]}), \
                patch.object(watcher, "write_open_roles"), patch.object(watcher, "write_top_picks"), \
                patch.object(watcher.time, "sleep"), patch.object(watcher, "send_email") as send:
            watcher.main("stage")
            send.assert_not_called()
            state = watcher.load_seen_state()
            self.assertEqual(len(watcher.pending_mail(state)), 1)
            self.assertIn("https://example.invalid/job", state)
            watcher.main("stage")
            self.assertEqual(len(watcher.pending_mail(watcher.load_seen_state())), 1)
            watcher.main("deliver")
            send.assert_called_once()

    def test_invalid_state_fails_closed(self):
        self.path.write_text("{unreadable")
        with patch.object(watcher, "send_email") as send:
            with self.assertRaises(json.JSONDecodeError):
                watcher.deliver_pending_mail()
        send.assert_not_called()
        self.assertEqual(self.path.read_text(), "{unreadable")


if __name__ == "__main__":
    unittest.main()
