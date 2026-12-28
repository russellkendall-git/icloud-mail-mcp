from __future__ import annotations

import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path

from server.imap_utils import (
    build_mime_message,
    decode_imap_utf7,
    decode_mime_header,
    discover_special_folders,
    encode_imap_utf7,
    html_to_text,
    parse_email_message,
    parse_list_line,
    quote_mailbox,
    resolve_folder_name,
    resolve_reply_from_address,
)


class TestImapUtils(unittest.TestCase):
    def test_imap_utf7_roundtrip_ampersand_and_unicode(self) -> None:
        samples = [
            "INBOX",
            "Bills & Receipts",
            "A&B&C",
            "✈️ Travel",
            "Café & Résumé",
            "Receipts/2026 & Taxes",
        ]
        for sample in samples:
            encoded = encode_imap_utf7(sample)
            self.assertTrue(encoded.isascii(), f"Expected ASCII for {sample!r}, got {encoded!r}")
            decoded = decode_imap_utf7(encoded)
            self.assertEqual(decoded, sample)
        self.assertEqual(encode_imap_utf7("Bills & Receipts"), "Bills &- Receipts")
        self.assertEqual(quote_mailbox("Bills & Receipts"), '"Bills &- Receipts"')

    def test_parse_list_line_and_special_use(self) -> None:
        lines = [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren \\Trash) "/" "Deleted Messages"',
            b'(\\HasNoChildren \\Archive) "/" "Archive"',
            b'(\\HasNoChildren \\Drafts) "/" "Drafts"',
            b'(\\HasNoChildren \\Sent) "/" "Sent Messages"',
            b'(\\HasNoChildren \\Junk) "/" "Junk"',
            b'(\\Noselect \\HasChildren) "/" "Projects"',
            b'(\\HasNoChildren) "/" "Bills &- Receipts"',
        ]
        folders = [parse_list_line(line) for line in lines]
        self.assertTrue(all(f is not None for f in folders))
        by_name = {f.name: f for f in folders if f is not None}

        self.assertIn("Bills & Receipts", by_name)
        self.assertEqual(by_name["Bills & Receipts"].raw_name, "Bills &- Receipts")
        self.assertFalse(by_name["Projects"].selectable)
        self.assertTrue(by_name["Archive"].selectable)
        self.assertEqual(by_name["Deleted Messages"].role, "trash")

        special = discover_special_folders([f for f in folders if f is not None])
        self.assertEqual(special["inbox"], "INBOX")
        self.assertEqual(special["trash"], "Deleted Messages")
        self.assertEqual(special["archive"], "Archive")
        self.assertEqual(special["drafts"], "Drafts")
        self.assertEqual(special["sent"], "Sent Messages")
        self.assertEqual(special["junk"], "Junk")

    def test_resolve_folder_name_aliases_and_custom(self) -> None:
        lines = [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren \\Trash) "/" "Deleted Messages"',
            b'(\\HasNoChildren \\Archive) "/" "Archive"',
            b'(\\HasNoChildren \\Junk) "/" "Junk"',
            b'(\\HasNoChildren) "/" "Receipts/2026"',
        ]
        folders = [f for f in (parse_list_line(l) for l in lines) if f is not None]
        special = discover_special_folders(folders)

        self.assertEqual(resolve_folder_name("trash", folders, special), "Deleted Messages")
        self.assertEqual(resolve_folder_name("DELETED", folders, special), "Deleted Messages")
        self.assertEqual(resolve_folder_name("archive", folders, special), "Archive")
        self.assertEqual(resolve_folder_name("spam", folders, special), "Junk")
        self.assertEqual(resolve_folder_name("Receipts/2026", folders, special), "Receipts/2026")
        self.assertEqual(resolve_folder_name("receipts/2026", folders, special), "Receipts/2026")

    def test_decode_mime_header(self) -> None:
        self.assertEqual(
            decode_mime_header("=?UTF-8?B?SGVsbG8gV29ybGQ=?="),
            "Hello World",
        )
        self.assertEqual(decode_mime_header(None), "")

    def test_parse_html_only_email_strips_style_script_and_truncates(self) -> None:
        msg = EmailMessage()
        msg["From"] = "News <news@example.com>"
        msg["To"] = "me@custom.example"
        msg["Subject"] = "Weekly Digest"
        msg["Date"] = "Mon, 28 Dec 2026 10:00:00 -0800"
        msg["Message-ID"] = "<digest-1@example.com>"
        msg.set_content(
            "<html><head><style>body{color:red;}</style><script>alert('x')</script></head>"
            "<body><p>Hello <b>World</b></p><p>" + ("A" * 100) + "</p></body></html>",
            subtype="html",
        )

        parsed = parse_email_message(msg.as_bytes(), include_html=False, max_body_chars=30)
        self.assertEqual(parsed["subject"], "Weekly Digest")
        self.assertNotIn("color:red", parsed["body_text"])
        self.assertNotIn("alert", parsed["body_text"])
        self.assertIn("Hello World", parsed["body_text"])
        self.assertTrue(parsed["body_truncated"])
        self.assertNotIn("body_html", parsed)

        parsed_full = parse_email_message(msg.as_bytes(), include_html=True, max_body_chars=500)
        self.assertFalse(parsed_full["body_truncated"])
        self.assertIn("<b>World</b>", parsed_full["body_html"])
        self.assertIn("Hello World", html_to_text("<p>Hello <b>World</b></p>"))

    def test_parse_blank_plain_part_falls_back_to_html(self) -> None:
        msg = EmailMessage()
        msg["From"] = "sender@example.com"
        msg["To"] = "me@custom.example"
        msg["Subject"] = "Blank Plain"
        msg.set_content("   \n\t  ")
        msg.add_alternative("<html><body><p>Real HTML Content</p></body></html>", subtype="html")
        parsed = parse_email_message(msg.as_bytes())
        self.assertEqual(parsed["body_text"], "Real HTML Content")

    def test_parse_list_line_handles_literal_tuple(self) -> None:
        literal_entry = (b'(\\HasNoChildren) "/" {13}', b'Quoted "Name"')
        info = parse_list_line(literal_entry)
        self.assertIsNotNone(info)
        self.assertEqual(info.name, 'Quoted "Name"')
        self.assertEqual(info.delimiter, "/")
        self.assertTrue(info.selectable)

    def test_minor_imap_utils_hardening(self) -> None:
        # 1. Malformed modified UTF-7 falls back verbatim (validate=True)
        self.assertEqual(decode_imap_utf7("Bad&***-Name"), "Bad&***-Name")

        # 2. quote_mailbox rejects CR/LF
        with self.assertRaises(ValueError):
            quote_mailbox("INBOX\r\nLOGOUT")

        # 3. discover_special_folders skips non-selectable folders even with special-use attr
        noselect_archive = parse_list_line(b'(\\Noselect \\Archive) "/" "FakeArchive"')
        real_archive = parse_list_line(b'(\\HasNoChildren) "/" "Archive"')
        special = discover_special_folders([noselect_archive, real_archive])
        self.assertEqual(special.get("archive"), "Archive")

        # 4. HTML table cell separation & truncation suffix with total count
        self.assertEqual(
            html_to_text("<table><tr><td>Total:</td><td>$49.99</td></tr></table>"),
            "Total: $49.99",
        )
        msg_long = EmailMessage()
        msg_long["From"] = "a@b.com"
        msg_long["To"] = "c@d.com"
        msg_long["Subject"] = "Long"
        msg_long.set_content("X" * 100)
        parsed_long = parse_email_message(msg_long.as_bytes(), max_body_chars=20)
        self.assertIn("100 chars total", parsed_long["body_text"])

        # 5. Multiple Delivered-To headers combined
        msg_multi = EmailMessage()
        msg_multi["From"] = "sender@example.com"
        msg_multi["To"] = "list@example.com"
        msg_multi["Delivered-To"] = "first@thirdparty.org"
        msg_multi["Delivered-To"] = "me@custom.example"
        msg_multi["Subject"] = "Forwarded"
        msg_multi.set_content("hi")
        parsed_multi = parse_email_message(msg_multi.as_bytes())
        self.assertIn("me@custom.example", parsed_multi["delivered_to"])
        self.assertEqual(
            resolve_reply_from_address(
                parsed_multi,
                login_email="alex@icloud.com",
                default_from="default@icloud.com",
                from_aliases=["@custom.example"],
            ),
            "me@custom.example",
        )

        # 6. Message-ID domain extraction handles display name + trailing whitespace
        msg_built = build_mime_message(
            from_addr='Alex Smith <me@custom.example> ',
            to=["alice@example.com"],
            subject="Test",
            body_text="hi",
        )
        self.assertTrue(msg_built["Message-ID"].endswith("@custom.example>"))
        self.assertNotIn(" ", msg_built["Message-ID"])

    def test_resolve_reply_from_address_strict_allowlist(self) -> None:
        headers_with_custom = {
            "to": "Friend <friend@example.com>, Alex <hi@custom.example>",
            "delivered_to": "alex@icloud.com",
            "cc": "",
        }
        self.assertEqual(
            resolve_reply_from_address(
                headers_with_custom,
                login_email="alex@icloud.com",
                default_from="default@custom.example",
                from_aliases=["@custom.example", "info@studio.example"],
            ),
            "hi@custom.example",
        )

        headers_third_party_only = {
            "to": "Someone Else <friend@example.com>",
            "delivered_to": "other@thirdparty.org",
            "cc": "another@thirdparty.org",
        }
        self.assertEqual(
            resolve_reply_from_address(
                headers_third_party_only,
                login_email="alex@icloud.com",
                default_from="default@custom.example",
                from_aliases=["@custom.example"],
            ),
            "default@custom.example",
        )

        # Explicit from always wins
        self.assertEqual(
            resolve_reply_from_address(
                headers_with_custom,
                login_email="alex@icloud.com",
                default_from="default@custom.example",
                from_aliases=["@custom.example"],
                explicit_from="override@alt.example",
            ),
            "override@alt.example",
        )

    def test_build_mime_message_multipart_reply_and_attachment(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            att = Path(td) / "note.txt"
            att.write_text("hello attachment", encoding="utf-8")
            msg = build_mime_message(
                from_addr="me@custom.example",
                to=["alice@example.com"],
                cc=["bob@example.com"],
                bcc=["hidden@example.com"],
                subject="Re: Hello",
                body_text="Plain body",
                body_html="<p>HTML body</p>",
                in_reply_to="<orig@example.com>",
                references="<root@example.com> <orig@example.com>",
                attachments=[str(att)],
            )

        self.assertEqual(msg["From"], "me@custom.example")
        self.assertEqual(msg["To"], "alice@example.com")
        self.assertEqual(msg["Cc"], "bob@example.com")
        self.assertEqual(msg["Bcc"], "hidden@example.com")
        self.assertEqual(msg["In-Reply-To"], "<orig@example.com>")
        self.assertEqual(msg["References"], "<root@example.com> <orig@example.com>")

        parsed = parse_email_message(msg.as_bytes(), include_html=True)
        self.assertIn("Plain body", parsed["body_text"])
        self.assertIn("<p>HTML body</p>", parsed["body_html"])
        self.assertEqual(len(parsed["attachments"]), 1)
        self.assertEqual(parsed["attachments"][0]["filename"], "note.txt")


if __name__ == "__main__":
    unittest.main()
