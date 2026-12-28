from __future__ import annotations

import imaplib
import re
import traceback
import unittest
from email.message import EmailMessage
from typing import Dict, List, Optional, Tuple

from server.config import MailConfig
from server.imap_utils import decode_imap_utf7, encode_imap_utf7, parse_email_message
from server.mail_client import ICloudMailClient


def _make_raw_email(
    from_addr: str,
    to_addr: str,
    subject: str,
    body: str,
    date: str = "Mon, 28 Dec 2026 10:00:00 +0000",
    message_id: str = "<m1@example.com>",
    delivered_to: Optional[str] = None,
    bcc: Optional[str] = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Date"] = date
    msg["Message-ID"] = message_id
    if delivered_to:
        msg["Delivered-To"] = delivered_to
    if bcc:
        msg["Bcc"] = bcc
    msg.set_content(body)
    return msg.as_bytes()


class FakeMailboxStore:
    def __init__(self) -> None:
        self.folders: Dict[str, Dict] = {
            "INBOX": {"attrs": ["\\HasNoChildren"], "messages": {}},
            "Archive": {"attrs": ["\\HasNoChildren", "\\Archive"], "messages": {}},
            "Deleted Messages": {"attrs": ["\\HasNoChildren", "\\Trash"], "messages": {}},
            "Drafts": {"attrs": ["\\HasNoChildren", "\\Drafts"], "messages": {}},
            "Sent Messages": {"attrs": ["\\HasNoChildren", "\\Sent"], "messages": {}},
            "Junk": {"attrs": ["\\HasNoChildren", "\\Junk"], "messages": {}},
            "Projects": {"attrs": ["\\Noselect", "\\HasChildren"], "messages": {}},
            "Empty": {"attrs": ["\\HasNoChildren"], "messages": {}},
        }
        self.next_uid = 100
        self.capabilities = ("IMAP4REV1", "UIDPLUS", "MOVE", "SPECIAL-USE")
        self.sent_via_smtp: List[Tuple[str, List[str], bytes]] = []
        self.fail_login_error: Optional[Exception] = None
        self.used_uid_move = False

    def add_message(
        self, folder: str, raw: bytes, flags: Optional[List[str]] = None
    ) -> int:
        uid = self.next_uid
        self.next_uid += 1
        self.folders[folder]["messages"][uid] = {
            "raw": raw,
            "flags": set(flags or []),
        }
        return uid


class FakeIMAP:
    def __init__(self, store: FakeMailboxStore) -> None:
        self.store = store
        self.capabilities = store.capabilities
        self.post_login_capabilities = store.capabilities
        self.selected: Optional[str] = None
        self.logged_out = False
        self.literal: Optional[bytes] = None

    def capability(self):
        return ("OK", [" ".join(self.post_login_capabilities).encode("ascii")])

    def _unquote(self, mbx: str) -> str:
        s = mbx.strip()
        if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            s = s[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        return decode_imap_utf7(s)

    def login(self, user: str, password: str):
        if self.store.fail_login_error is not None:
            raise self.store.fail_login_error
        return ("OK", [b"Logged in"])

    def logout(self):
        self.logged_out = True
        return ("BYE", [b"Logout"])

    def list(self):
        lines = []
        for name, info in self.store.folders.items():
            attrs = " ".join(info["attrs"])
            encoded = encode_imap_utf7(name)
            lines.append(f'({attrs}) "/" "{encoded}"'.encode("ascii"))
        return ("OK", lines)

    def status(self, mailbox: str, names: str):
        name = self._unquote(mailbox)
        if name not in self.store.folders:
            return ("NO", [b"Mailbox does not exist"])
        msgs = self.store.folders[name]["messages"]
        total = len(msgs)
        unseen = sum(1 for m in msgs.values() if "\\Seen" not in m["flags"])
        return (
            "OK",
            [f'"{encode_imap_utf7(name)}" (MESSAGES {total} UNSEEN {unseen})'.encode("ascii")],
        )

    def select(self, mailbox: str = "INBOX", readonly: bool = False):
        name = self._unquote(mailbox)
        if name not in self.store.folders:
            return ("NO", [b"Mailbox does not exist"])
        if "\\Noselect" in self.store.folders[name]["attrs"]:
            return ("NO", [b"Mailbox is not selectable"])
        self.selected = name
        return ("OK", [str(len(self.store.folders[name]["messages"])).encode("ascii")])

    def create(self, mailbox: str):
        name = self._unquote(mailbox)
        if name in self.store.folders:
            return ("NO", [b"Mailbox already exists"])
        self.store.folders[name] = {"attrs": ["\\HasNoChildren"], "messages": {}}
        return ("OK", [b"Created"])

    def rename(self, oldmailbox: str, newmailbox: str):
        old_name = self._unquote(oldmailbox)
        new_name = self._unquote(newmailbox)
        if old_name not in self.store.folders:
            return ("NO", [b"Source mailbox does not exist"])
        self.store.folders[new_name] = self.store.folders.pop(old_name)
        return ("OK", [b"Renamed"])

    def delete(self, mailbox: str):
        name = self._unquote(mailbox)
        if name not in self.store.folders:
            return ("NO", [b"Mailbox does not exist"])
        del self.store.folders[name]
        return ("OK", [b"Deleted"])

    def append(self, mailbox: str, flags: Optional[str], date_time, message: bytes):
        name = self._unquote(mailbox)
        if name not in self.store.folders:
            return ("NO", [b"Mailbox does not exist"])
        flag_set = set()
        if flags:
            flag_set = set(flags.strip("() ").split())
        uid = self.store.add_message(name, message, list(flag_set))
        return ("OK", [f"[APPENDUID 1 {uid}] APPEND completed".encode("ascii")])

    def expunge(self):
        if not self.selected:
            return ("NO", [b"No mailbox selected"])
        msgs = self.store.folders[self.selected]["messages"]
        for uid in [u for u, m in msgs.items() if "\\Deleted" in m["flags"]]:
            del msgs[uid]
        return ("OK", [b"Expunged"])

    def uid(self, command: str, *args):
        cmd = command.upper()
        if not self.selected:
            return ("NO", [b"No mailbox selected"])
        msgs = self.store.folders[self.selected]["messages"]

        if cmd == "SEARCH":
            # Enforce real Python 3.9 imaplib ASCII encoding on non-literal args
            arg_list = [a for a in args if a is not None]
            for a in arg_list:
                str(a).encode("ascii")
            # Real imap.uid("SEARCH", ...) requires explicit "CHARSET" keyword if charset given
            if arg_list and str(arg_list[0]).upper() == "UTF-8":
                return ("BAD", [b"Missing CHARSET keyword"])
            literal_bytes = self.literal
            self.literal = None
            criteria = " ".join(str(a) for a in arg_list)
            matched = []
            for uid, entry in sorted(msgs.items()):
                parsed_msg = parse_email_message(entry["raw"])
                searchable_text = "\n".join(
                    [
                        parsed_msg["from"],
                        parsed_msg["to"],
                        parsed_msg["subject"],
                        parsed_msg["body_text"],
                    ]
                ).lower()
                flags = entry["flags"]
                ok = True
                if "UNSEEN" in criteria and "\\Seen" in flags:
                    ok = False
                if "FLAGGED" in criteria and "\\Flagged" not in flags:
                    ok = False
                for key in ("TEXT", "FROM", "TO", "SUBJECT"):
                    for m in re.finditer(rf'{key}\s+"([^"]+)"', criteria):
                        if m.group(1).lower() not in searchable_text:
                            ok = False
                if literal_bytes is not None:
                    needle = literal_bytes.decode("utf-8", errors="replace").lower()
                    if needle not in searchable_text:
                        ok = False
                if ok:
                    matched.append(str(uid))
            return ("OK", [" ".join(matched).encode("ascii")])

        if cmd == "FETCH":
            uid_spec = str(args[0])
            fetch_spec = str(args[1]).upper()
            target_uids = [int(u) for u in uid_spec.split(",") if u.strip().isdigit()]
            result = []
            for uid in target_uids:
                if uid not in msgs:
                    continue
                entry = msgs[uid]
                if "BODY[]" in fetch_spec and "PEEK" not in fetch_spec:
                    entry["flags"].add("\\Seen")
                flags_str = " ".join(sorted(entry["flags"]))
                raw = entry["raw"]
                header_bytes = raw.split(b"\r\n\r\n", 1)[0]
                if "HEADER" in fetch_spec:
                    payload = header_bytes + b"\r\n\r\n"
                else:
                    payload = raw
                meta = (
                    f"{uid} (UID {uid} FLAGS ({flags_str}) RFC822.SIZE {len(raw)} "
                    f'INTERNALDATE "28-Dec-2026 10:00:00 +0000" BODY[] {{{len(payload)}}}'
                ).encode("ascii")
                result.append((meta, payload))
                result.append(b")")
            return ("OK", result)

        if cmd == "MOVE":
            self.store.used_uid_move = True
            target_uids = [int(u) for u in str(args[0]).split(",") if u.strip().isdigit()]
            dest = self._unquote(str(args[1]))
            if dest not in self.store.folders:
                return ("NO", [b"Destination does not exist"])
            for uid in target_uids:
                if uid in msgs:
                    entry = msgs.pop(uid)
                    self.store.add_message(dest, entry["raw"], list(entry["flags"]))
            return ("OK", [b"Moved"])

        if cmd == "COPY":
            target_uids = [int(u) for u in str(args[0]).split(",") if u.strip().isdigit()]
            dest = self._unquote(str(args[1]))
            if dest not in self.store.folders:
                return ("NO", [b"Destination does not exist"])
            for uid in target_uids:
                if uid in msgs:
                    entry = msgs[uid]
                    self.store.add_message(dest, entry["raw"], list(entry["flags"]))
            return ("OK", [b"Copied"])

        if cmd == "STORE":
            target_uids = [int(u) for u in str(args[0]).split(",") if u.strip().isdigit()]
            op = str(args[1]).upper()
            flag_tokens = str(args[2]).strip("() ").split()
            for uid in target_uids:
                if uid not in msgs:
                    continue
                if op.startswith("+FLAGS"):
                    msgs[uid]["flags"].update(flag_tokens)
                elif op.startswith("-FLAGS"):
                    msgs[uid]["flags"].difference_update(flag_tokens)
            return ("OK", [b"Stored"])

        if cmd == "EXPUNGE":
            target_uids = {int(u) for u in str(args[0]).split(",") if u.strip().isdigit()}
            for uid in list(msgs.keys()):
                if uid in target_uids and "\\Deleted" in msgs[uid]["flags"]:
                    del msgs[uid]
            return ("OK", [b"UID Expunged"])

        return ("BAD", [f"Unsupported UID {cmd}".encode("ascii")])


class FakeSMTP:
    def __init__(self, store: FakeMailboxStore) -> None:
        self.store = store
        self.started_tls = False
        self.logged_in = False
        self.quit_called = False

    def ehlo(self):
        return (250, b"OK")

    def starttls(self, context=None):
        self.started_tls = True
        return (220, b"Ready")

    def login(self, user: str, password: str):
        self.logged_in = True
        return (235, b"OK")

    def sendmail(self, from_addr: str, to_addrs: List[str], msg: bytes):
        self.store.sent_via_smtp.append((from_addr, list(to_addrs), msg))
        return {}

    def quit(self):
        self.quit_called = True
        return (221, b"Bye")


class TestMailClient(unittest.TestCase):
    def setUp(self) -> None:
        self.store = FakeMailboxStore()
        self.config = MailConfig(
            username="alex@icloud.com",
            app_password="secret-app-password",
            source="env",
            default_from="me@custom.example",
            from_aliases=["@custom.example", "hi@studio.example"],
        )
        self.client = ICloudMailClient(
            self.config,
            imap_factory=lambda cfg: FakeIMAP(self.store),
            smtp_factory=lambda cfg: FakeSMTP(self.store),
        )

    def test_status_and_folder_lifecycle(self) -> None:
        status = self.client.status()
        self.assertTrue(status["ok"])
        self.assertEqual(status["special_folders"]["trash"], "Deleted Messages")
        self.assertEqual(status["special_folders"]["archive"], "Archive")

        created = self.client.create_folder("Receipts/2026")
        self.assertEqual(created["folder"], "Receipts/2026")

        moved = self.client.move_folder("Receipts/2026", "Finance/2026")
        self.assertEqual(moved["destination_folder"], "Finance/2026")
        self.assertIn("Finance/2026", self.store.folders)
        self.assertNotIn("Receipts/2026", self.store.folders)

        # Put a message in Finance/2026 -> delete refuses unless move_messages_to or force
        self.store.add_message(
            "Finance/2026",
            _make_raw_email("a@b.com", "me@custom.example", "Receipt", "body"),
        )
        with self.assertRaises(ValueError):
            self.client.delete_folder("Finance/2026")

        deleted = self.client.delete_folder("Finance/2026", move_messages_to="archive")
        self.assertEqual(deleted["moved_messages"], 1)
        self.assertNotIn("Finance/2026", self.store.folders)
        self.assertEqual(len(self.store.folders["Archive"]["messages"]), 1)

    def test_search_all_folders_includes_archive_and_trash_and_skips_noselect(self) -> None:
        self.store.add_message(
            "INBOX",
            _make_raw_email(
                "billing@acme.com",
                "me@custom.example",
                "Invoice 101",
                "Amount due",
                date="Mon, 28 Dec 2026 12:00:00 +0000",
            ),
        )
        self.store.add_message(
            "Archive",
            _make_raw_email(
                "billing@acme.com",
                "me@custom.example",
                "Invoice 100",
                "Paid invoice",
                date="Sun, 27 Dec 2026 12:00:00 +0000",
            ),
        )
        self.store.add_message(
            "Deleted Messages",
            _make_raw_email(
                "billing@acme.com",
                "me@custom.example",
                "Invoice 99",
                "Deleted invoice",
                date="Sat, 26 Dec 2026 12:00:00 +0000",
            ),
        )
        res = self.client.search_messages(folder="ALL", query="Invoice")
        found_folders = [m["folder"] for m in res["messages"]]
        self.assertEqual(found_folders, ["INBOX", "Archive", "Deleted Messages"])
        self.assertNotIn("Projects", res["searched_folders"])

    def test_move_messages_uses_uid_move_and_falls_back(self) -> None:
        uid1 = self.store.add_message(
            "INBOX", _make_raw_email("a@b.com", "me@custom.example", "Subj 1", "hi")
        )
        res = self.client.move_messages("inbox", [uid1], "archive")
        self.assertTrue(self.store.used_uid_move)
        self.assertEqual(res["moved_count"], 1)
        self.assertEqual(len(self.store.folders["INBOX"]["messages"]), 0)
        self.assertEqual(len(self.store.folders["Archive"]["messages"]), 1)

        # Fallback when MOVE is not advertised
        self.store.capabilities = ("IMAP4REV1", "UIDPLUS")
        self.store.used_uid_move = False
        uid2 = self.store.add_message(
            "INBOX", _make_raw_email("a@b.com", "me@custom.example", "Subj 2", "hi")
        )
        res2 = self.client.move_messages("inbox", [uid2], "archive")
        self.assertFalse(self.store.used_uid_move)
        self.assertEqual(res2["moved_count"], 1)
        self.assertEqual(len(self.store.folders["INBOX"]["messages"]), 0)
        self.assertEqual(len(self.store.folders["Archive"]["messages"]), 2)

    def test_delete_messages_trash_default_and_permanent_and_flags(self) -> None:
        uid1 = self.store.add_message(
            "INBOX", _make_raw_email("a@b.com", "me@custom.example", "Spammy", "hi")
        )
        self.client.update_flags("INBOX", [uid1], seen=True, flagged=True)
        self.assertIn("\\Seen", self.store.folders["INBOX"]["messages"][uid1]["flags"])
        self.assertIn("\\Flagged", self.store.folders["INBOX"]["messages"][uid1]["flags"])

        # Default delete moves to Trash
        res = self.client.delete_messages("INBOX", [uid1], permanent=False)
        self.assertEqual(res["action"], "moved_to_trash")
        self.assertEqual(len(self.store.folders["INBOX"]["messages"]), 0)
        self.assertEqual(len(self.store.folders["Deleted Messages"]["messages"]), 1)

        # Permanent delete expunges
        trash_uid = next(iter(self.store.folders["Deleted Messages"]["messages"].keys()))
        res_perm = self.client.delete_messages("trash", [trash_uid], permanent=True)
        self.assertEqual(res_perm["action"], "permanently_deleted")
        self.assertEqual(len(self.store.folders["Deleted Messages"]["messages"]), 0)

        # Empty trash
        self.store.add_message(
            "Deleted Messages",
            _make_raw_email("x@y.com", "me@custom.example", "Old", "bye"),
        )
        emptied = self.client.empty_trash("trash")
        self.assertEqual(emptied["deleted_count"], 1)
        self.assertEqual(len(self.store.folders["Deleted Messages"]["messages"]), 0)

    def test_get_message_peeks_without_marking_read_by_default(self) -> None:
        uid = self.store.add_message(
            "INBOX", _make_raw_email("alice@example.com", "hi@studio.example", "Hi", "Hello there")
        )
        msg = self.client.get_message("INBOX", uid, mark_read=False)
        self.assertEqual(msg["subject"], "Hi")
        self.assertNotIn("\\Seen", self.store.folders["INBOX"]["messages"][uid]["flags"])

        self.client.get_message("INBOX", uid, mark_read=True)
        self.assertIn("\\Seen", self.store.folders["INBOX"]["messages"][uid]["flags"])

    def test_create_and_replace_draft_with_reply_threading(self) -> None:
        orig_uid = self.store.add_message(
            "INBOX",
            _make_raw_email(
                "client@example.com",
                "hi@studio.example",
                "Project Question",
                "Can we talk?",
                message_id="<orig-123@example.com>",
                delivered_to="alex@icloud.com",
            ),
        )
        draft1 = self.client.create_draft(
            to=["client@example.com"],
            subject="Re: Project Question",
            body_text="Sure, tomorrow works.",
            reply_to_folder="INBOX",
            reply_to_uid=orig_uid,
        )
        self.assertEqual(draft1["from"], "hi@studio.example")
        self.assertIsNotNone(draft1["uid"])
        self.assertEqual(len(self.store.folders["Drafts"]["messages"]), 1)

        # Replace draft
        draft2 = self.client.create_draft(
            to=["client@example.com"],
            subject="Re: Project Question",
            body_text="Actually, 2pm works.",
            reply_to_folder="INBOX",
            reply_to_uid=orig_uid,
            replace_draft_uid=draft1["uid"],
        )
        self.assertEqual(len(self.store.folders["Drafts"]["messages"]), 1)
        self.assertNotEqual(draft2["uid"], draft1["uid"])

    def test_send_email_direct_and_from_draft_strips_bcc_and_saves_to_sent(self) -> None:
        sent = self.client.send_email(
            to=["alice@example.com"],
            cc=["bob@example.com"],
            bcc=["secret@example.com"],
            subject="Hello",
            body_text="Body text",
            save_to_sent=True,
        )
        self.assertTrue(sent["sent"])
        self.assertTrue(sent["saved_to_sent"])
        self.assertEqual(len(self.store.sent_via_smtp), 1)
        from_addr, rcpts, wire_bytes = self.store.sent_via_smtp[0]
        self.assertEqual(from_addr, "me@custom.example")
        self.assertEqual(rcpts, ["alice@example.com", "bob@example.com", "secret@example.com"])
        self.assertNotIn(b"secret@example.com", wire_bytes)
        self.assertEqual(len(self.store.folders["Sent Messages"]["messages"]), 1)

        # Send existing draft and remove from Drafts
        draft = self.client.create_draft(
            to=["dana@example.com"],
            subject="Draft Subject",
            body_text="Draft Body",
        )
        sent_draft = self.client.send_email(draft_uid=draft["uid"])
        self.assertTrue(sent_draft["sent"])
        self.assertEqual(len(self.store.folders["Drafts"]["messages"]), 0)
        self.assertEqual(len(self.store.folders["Sent Messages"]["messages"]), 2)

    def test_auth_error_redacts_password(self) -> None:
        self.store.fail_login_error = imaplib.IMAP4.error(
            "LOGIN failed for secret-app-password"
        )
        tb_text = ""
        try:
            self.client.list_folders()
            self.fail("Expected RuntimeError")
        except RuntimeError as exc:
            tb_text = traceback.format_exc()
            self.assertIsNone(exc.__cause__)
            self.assertNotIn("secret-app-password", str(exc))
            self.assertIn("[REDACTED]", str(exc))
        self.assertNotIn("secret-app-password", tb_text)

    def test_search_unicode_uses_charset_utf8_and_literal_without_stripping(self) -> None:
        self.store.add_message(
            "INBOX",
            _make_raw_email("a@b.com", "me@custom.example", "Café 日本語 Receipt", "Latte €5"),
        )
        self.store.add_message(
            "INBOX",
            _make_raw_email("a@b.com", "me@custom.example", "Unrelated", "Nothing here"),
        )
        res = self.client.search_messages(folder="INBOX", query="日本語")
        subjects = [m["subject"] for m in res["messages"]]
        self.assertEqual(subjects, ["Café 日本語 Receipt"])

    def test_send_email_post_send_imap_failure_still_reports_sent(self) -> None:
        def failing_imap(_cfg):
            self.store.fail_login_error = imaplib.IMAP4.error(
                "disconnect secret-app-password"
            )
            return FakeIMAP(self.store)

        client = ICloudMailClient(
            self.config,
            imap_factory=failing_imap,
            smtp_factory=lambda cfg: FakeSMTP(self.store),
        )
        res = client.send_email(
            to=["alice@example.com"],
            subject="Hello",
            body_text="Body",
            save_to_sent=True,
        )
        self.assertTrue(res["sent"])
        self.assertFalse(res["saved_to_sent"])
        self.assertIn("post_send_error", res)
        self.assertNotIn("secret-app-password", res["post_send_error"])
        self.assertIn("[REDACTED]", res["post_send_error"])

    def test_post_login_capability_refresh_enables_move(self) -> None:
        self.store.capabilities = ("IMAP4REV1",)  # pre-auth lacks MOVE
        uid = self.store.add_message(
            "INBOX", _make_raw_email("a@b.com", "me@custom.example", "Move me", "hi")
        )

        def post_login_imap(_cfg):
            conn = FakeIMAP(self.store)
            conn.capabilities = ("IMAP4REV1",)
            conn.post_login_capabilities = ("IMAP4REV1", "UIDPLUS", "MOVE")
            return conn

        client = ICloudMailClient(
            self.config,
            imap_factory=post_login_imap,
            smtp_factory=lambda cfg: FakeSMTP(self.store),
        )
        self.store.used_uid_move = False
        client.move_messages("INBOX", [uid], "Archive")
        self.assertTrue(self.store.used_uid_move)

    def test_minor_mail_client_guards_and_validation(self) -> None:
        # 1. Guard move_folder against special system folders
        with self.assertRaises(ValueError):
            self.client.move_folder("INBOX", "OldInbox")
        with self.assertRaises(ValueError):
            self.client.move_folder("trash", "MyTrash")

        # 2. Reject CR/LF in search criteria
        with self.assertRaises(ValueError):
            self.client.search_messages(folder="INBOX", query="hello\r\nLOGOUT")

        # 3. Validate partial reply_to_* arguments
        with self.assertRaises(ValueError):
            self.client.create_draft(reply_to_folder="INBOX", body_text="missing uid")
        with self.assertRaises(ValueError):
            self.client.send_email(to=["a@b.com"], reply_to_uid=123, body_text="missing folder")

        # 4. Validate mixed draft_uid with compose/reply fields
        with self.assertRaises(ValueError):
            self.client.send_email(draft_uid=100, subject="Conflict")

        # 5. Guard malformed non-empty From header in existing draft
        bad_draft_uid = self.store.add_message(
            "Drafts",
            b"From: not-an-email-address\r\nTo: alice@example.com\r\nSubject: Malformed\r\n\r\nHi\r\n",
            flags=["\\Draft", "\\Seen"],
        )
        res = self.client.send_email(draft_uid=bad_draft_uid)
        self.assertTrue(res["sent"])
        self.assertEqual(res["from"], "me@custom.example")


if __name__ == "__main__":
    unittest.main()
