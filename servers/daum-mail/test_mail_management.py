import base64
import email
import unittest
from email.message import EmailMessage
from unittest.mock import Mock, patch

import server


class MailManagementTests(unittest.TestCase):
    def setUp(self):
        self.conn = Mock()
        self.conn.capabilities = ("IMAP4REV1", "UIDPLUS", "MOVE")
        self.conn.response.return_value = ("UIDVALIDITY", [b"73"])
        self.conn.uid.return_value = ("OK", [b"10 11"])
        self.conn.list.return_value = ("OK", [b'() "/" "INBOX"'])
        self.connect = self.enterContext(patch("server.connect", return_value=self.conn))

    def test_status_has_counts_and_uidvalidity(self):
        self.conn.status.return_value = ("OK", [b'"INBOX" (MESSAGES 56 UNSEEN 13 UIDNEXT 201 UIDVALIDITY 73)'])
        self.assertEqual(server.mailbox_status(), {"mailbox": "INBOX", "messages": 56, "unseen": 13, "uidnext": 201, "uidvalidity": 73})

    def test_create_korean_folder(self):
        self.conn.create.return_value = ("OK", [b"created"])
        self.assertTrue(server.create_mailbox("업무 메일")["created"])
        self.conn.create.assert_called_once_with(server.quote(server.mutf7_encode("업무 메일")))

    def test_move_uses_explicit_uids_and_native_move(self):
        result = server.move_emails(["10", "11", "10"], "업무", 73)
        self.assertEqual(result["requested"], 2)
        self.assertEqual(result["method"], "MOVE")
        self.connect.assert_called_once_with("INBOX", readonly=False)
        self.conn.uid.assert_any_call("MOVE", "10,11", server.quote(server.mutf7_encode("업무")))
        self.conn.expunge.assert_not_called()

    def test_move_rejects_stale_uidvalidity(self):
        with self.assertRaisesRegex(RuntimeError, "UIDVALIDITY"):
            server.move_emails(["10"], "업무", 74)
        self.conn.uid.assert_not_called()

    def test_move_refuses_non_targeted_expunge(self):
        self.conn.capabilities = ("IMAP4REV1",)
        with self.assertRaisesRegex(RuntimeError, "MOVE|UIDPLUS"):
            server.move_emails(["10", "11"], "업무", 73)
        self.conn.uid.assert_not_called()

    def test_copy_plus_uid_expunge_fallback_never_global_expunge(self):
        self.conn.capabilities = ("IMAP4REV1", "UIDPLUS")
        result = server.move_emails(["10", "11"], "업무", 73)
        self.assertEqual(result["method"], "COPY+UIDPLUS")
        self.conn.uid.assert_any_call("COPY", "10,11", server.quote(server.mutf7_encode("업무")))
        self.conn.uid.assert_any_call("STORE", "10,11", "+FLAGS.SILENT", r"(\Deleted)")
        self.conn.uid.assert_any_call("EXPUNGE", "10,11")
        self.conn.expunge.assert_not_called()

    def test_invalid_uid_cannot_select_range(self):
        with self.assertRaises(ValueError):
            server.move_emails(["1:*"], "업무", 73)
        self.connect.assert_not_called()

    def test_flag_changes_only_requested_flags(self):
        server.set_email_flags(["10", "11"], 73, seen=False, flagged=True)
        self.conn.uid.assert_any_call("STORE", "10,11", "-FLAGS.SILENT", r"(\Seen)")
        self.conn.uid.assert_any_call("STORE", "10,11", "+FLAGS.SILENT", r"(\Flagged)")

    def test_read_attachment_uses_peek_and_bounded_payload(self):
        msg = EmailMessage()
        msg.set_content("body")
        msg.add_attachment(b"example", maintype="application", subtype="octet-stream", filename="data.bin")
        self.conn.uid.return_value = ("OK", [(b"1 (BODY[]", msg.as_bytes())])
        result = server.read_attachment("10", 1)
        self.assertEqual(base64.b64decode(result["content_base64"]), b"example")
        self.assertEqual(result["filename"], "data.bin")
        self.conn.uid.assert_called_once_with("FETCH", "10", "(BODY.PEEK[])")
        self.connect.assert_called_once_with("INBOX")

    def test_search_page_walks_older_uid_matches(self):
        self.conn.uid.side_effect = [
            ("OK", [b"1 2 3 4"]),
            ("OK", [(b"4 (UID 4 FLAGS ()", b"Subject: unrelated\r\n"), b")",
                    (b"3 (UID 3 FLAGS ()", b"Subject: unrelated\r\n"), b")"]),
            ("OK", [b"1 2 3 4"]),
            ("OK", [(b"2 (UID 2 FLAGS ()", b"Subject: target\r\n"), b")",
                    (b"1 (UID 1 FLAGS ()", b"Subject: another\r\n"), b")"]),
        ]
        page1 = server.search_emails_page(text="target", scan_limit=2)
        self.assertEqual(page1["emails"], [])
        self.assertEqual(page1["next_before_uid"], "3")
        page2 = server.search_emails_page(text="target", scan_limit=2, before_uid=page1["next_before_uid"], uidvalidity=73)
        self.assertEqual([m["uid"] for m in page2["emails"]], ["2"])
        self.assertIsNone(page2["next_before_uid"])
        self.assertEqual(page2["uidvalidity"], 73)

    def test_reply_draft_references_original_and_never_sends(self):
        msg = EmailMessage()
        msg["From"] = "sender@example.com"
        msg["Reply-To"] = "reply@example.com"
        msg["Subject"] = "Question"
        msg["Message-ID"] = "<old@example.com>"
        msg.set_content("original")
        self.conn.uid.return_value = ("OK", [(b"1 (BODY[]", msg.as_bytes())])
        self.conn.append.return_value = ("OK", [b"[APPENDUID 73 12]"])
        with patch("server.credentials", return_value=("me@example.com", "fake")), patch("server.smtplib.SMTP_SSL") as smtp:
            server.save_reply_draft("10", "answer")
        draft = email.message_from_bytes(self.conn.append.call_args.args[3])
        self.assertEqual(draft["To"], "reply@example.com")
        self.assertEqual(draft["In-Reply-To"], "<old@example.com>")
        self.assertEqual(draft["Subject"], "Re: Question")
        smtp.assert_not_called()

    def test_update_draft_appends_before_removing_old(self):
        self.conn.append.return_value = ("OK", [b"[APPENDUID 73 12]"])
        self.conn.uid.side_effect = [("OK", [b"10"]), ("OK", [(b"1 (UID 10 FLAGS (\\Draft) BODY[]", b"From: me@example.com\r\nSubject: old\r\n\r\nold"), b")"]), ("OK", []), ("OK", [])]
        with patch("server.credentials", return_value=("me@example.com", "fake")):
            result = server.update_draft("10", 73, "updated", "body")
        self.assertEqual(result["new_uid"], "12")
        self.conn.uid.assert_any_call("STORE", "10", "+FLAGS.SILENT", r"(\Deleted)")
        self.conn.uid.assert_any_call("EXPUNGE", "10")
        self.conn.expunge.assert_not_called()

    def test_body_and_attachment_search_peeks_not_marks_seen(self):
        msg = EmailMessage()
        msg.set_content("important contents")
        msg.add_attachment(b"sample", maintype="application", subtype="octet-stream", filename="a.bin")
        self.conn.uid.side_effect = [
            ("OK", [b"10"]),
            ("OK", [(b"1 (UID 10 FLAGS () RFC822.SIZE 1000", b"Subject: example\r\n"), b")"]),
            ("OK", [(b"1 (BODY[]", msg.as_bytes())]),
        ]
        page = server.search_emails_page(body_text="important", has_attachment=True)
        self.assertEqual([r["uid"] for r in page["emails"]], ["10"])
        self.conn.uid.assert_any_call("FETCH", "10", "(BODY.PEEK[])")

    def test_failed_copy_does_not_delete_source(self):
        self.conn.capabilities = ("UIDPLUS",)
        self.conn.uid.side_effect = [("OK", [b"10"]), ("NO", [b"failed"])]
        with self.assertRaisesRegex(RuntimeError, "복사"):
            server.move_emails(["10"], "업무", 73)
        self.assertEqual(self.conn.uid.call_count, 2)
        self.conn.expunge.assert_not_called()

    def test_send_draft_partial_keeps_original(self):
        self.conn.uid.side_effect = [("OK", [b"10"]),
                                     ("OK", [(b"1 (UID 10 FLAGS (\\Draft) BODY[]", b"From: me@example.com\r\nTo: a@example.com, b@example.com\r\nSubject: draft\r\n\r\nbody"), b")"])]
        with patch("server.credentials", return_value=("me@example.com", "fake")), patch("server.smtplib.SMTP_SSL") as smtp:
            smtp.return_value.__enter__.return_value.send_message.return_value = {"b@example.com": (550, b"bad")}
            result = server.send_draft("10", 73)
        self.assertEqual(result["status"], "partial")
        self.assertFalse(result["draft_removed"])
        self.assertEqual(self.conn.uid.call_count, 2)

    def test_forward_draft_preserves_original_mime(self):
        original = EmailMessage()
        original["Subject"] = "Original"
        original.set_content("body")
        original.add_attachment(b"payload", maintype="application", subtype="octet-stream", filename="a.bin")
        self.conn.uid.return_value = ("OK", [(b"1 (BODY[]", original.as_bytes())])
        self.conn.append.return_value = ("OK", [b"[APPENDUID 73 12]"])
        with patch("server.credentials", return_value=("me@example.com", "fake")):
            server.save_forward_draft("10", ["a@example.com"])
        draft = email.message_from_bytes(self.conn.append.call_args.args[3])
        attachment = next(p for p in draft.walk() if p.get_filename() == "forwarded.eml")
        decoded = email.message_from_bytes(attachment.get_payload(decode=True))
        self.assertEqual(decoded["Subject"], "Original")
        self.assertTrue(any(p.get_filename() == "a.bin" for p in decoded.walk()))

    def test_read_email_rejects_non_single_uid(self):
        with self.assertRaises(ValueError):
            server.read_email("1:2")
        self.connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
