from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path

from server.config import ConfigError, MailConfig
from server.icloud_mail_mcp import TOOLS, handle_message, handle_tool_call

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SERVER_SCRIPT = PLUGIN_ROOT / "server" / "icloud_mail_mcp.py"

EXPECTED_TOOLS = {
    "icloud_mail_status",
    "icloud_mail_list_folders",
    "icloud_mail_create_folder",
    "icloud_mail_move_folder",
    "icloud_mail_delete_folder",
    "icloud_mail_list_messages",
    "icloud_mail_search_messages",
    "icloud_mail_get_message",
    "icloud_mail_move_messages",
    "icloud_mail_delete_messages",
    "icloud_mail_update_flags",
    "icloud_mail_empty_trash",
    "icloud_mail_create_draft",
    "icloud_mail_send_email",
}


class FakeClient:
    def __init__(self, password: str = "super-secret-pw") -> None:
        self.config = MailConfig(
            username="u@icloud.com",
            app_password=password,
            source="env",
            default_from="u@icloud.com",
        )

    def status(self):
        return {"ok": True, "username": "u@icloud.com"}

    def list_folders(self, include_counts: bool = True):
        raise RuntimeError(f"IMAP error: rejected {self.config.app_password}")


class TestMcpServer(unittest.TestCase):
    def test_initialize_and_tools_list_succeed_without_credentials(self) -> None:
        init_resp = handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            },
            client_factory=lambda: (_ for _ in ()).throw(ConfigError("no creds")),
        )
        self.assertEqual(init_resp["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "icloud-mail")

        self.assertIsNone(
            handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
        )

        ping_resp = handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(ping_resp["result"], {})

        tools_resp = handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        names = {t["name"] for t in tools_resp["result"]["tools"]}
        self.assertEqual(names, EXPECTED_TOOLS)
        self.assertEqual(len(TOOLS), 14)

    def test_tool_call_without_credentials_returns_setup_guidance(self) -> None:
        def failing_factory():
            raise ConfigError("No credentials found. Run setup-keychain.sh.")

        res = handle_tool_call("icloud_mail_status", {}, client_factory=failing_factory)
        self.assertTrue(res["isError"])
        self.assertIn("setup-keychain.sh", res["content"][0]["text"])

    def test_tool_call_dispatches_and_redacts_errors(self) -> None:
        client = FakeClient(password="super-secret-pw")
        ok = handle_tool_call("icloud_mail_status", {}, client_factory=lambda: client)
        self.assertFalse(ok.get("isError", False))
        parsed = json.loads(ok["content"][0]["text"])
        self.assertTrue(parsed["ok"])

        err = handle_tool_call("icloud_mail_list_folders", {}, client_factory=lambda: client)
        self.assertTrue(err["isError"])
        err_text = err["content"][0]["text"]
        self.assertNotIn("super-secret-pw", err_text)
        self.assertIn("[REDACTED]", err_text)

    def test_create_draft_reply_omitting_to_and_subject_succeeds(self) -> None:
        from server.mail_client import ICloudMailClient
        from tests.test_mail_client import FakeIMAP, FakeMailboxStore, FakeSMTP, _make_raw_email

        store = FakeMailboxStore()
        orig_uid = store.add_message(
            "INBOX",
            _make_raw_email(
                "alice@example.com",
                "hi@custom.example",
                "Dinner tonight?",
                "Are you free?",
                message_id="<dinner-1@example.com>",
            ),
        )
        cfg = MailConfig(
            username="u@icloud.com",
            app_password="pw",
            source="env",
            default_from="me@custom.example",
            from_aliases=["@custom.example"],
        )
        real_client = ICloudMailClient(
            cfg,
            imap_factory=lambda c: FakeIMAP(store),
            smtp_factory=lambda c: FakeSMTP(store),
        )
        res = handle_tool_call(
            "icloud_mail_create_draft",
            {
                "reply_to_folder": "INBOX",
                "reply_to_uid": orig_uid,
                "body_text": "Yes, 7pm works!",
            },
            client_factory=lambda: real_client,
        )
        self.assertFalse(res.get("isError", False), msg=res)
        payload = json.loads(res["content"][0]["text"])
        self.assertEqual(payload["to"], ["alice@example.com"])
        self.assertEqual(payload["subject"], "Re: Dinner tonight?")
        self.assertEqual(payload["from"], "hi@custom.example")

    def test_notifications_with_no_id_return_none(self) -> None:
        self.assertIsNone(handle_message({"jsonrpc": "2.0", "method": "tools/list"}))
        self.assertIsNone(
            handle_message(
                {"jsonrpc": "2.0", "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
            )
        )
        self.assertIsNone(
            handle_message(
                {
                    "jsonrpc": "2.0",
                    "method": "tools/call",
                    "params": {"name": "icloud_mail_status", "arguments": {}},
                },
                client_factory=lambda: FakeClient(),
            )
        )

    def test_subprocess_handles_unicode_under_ascii_locale(self) -> None:
        env = dict(os.environ)
        env["LC_ALL"] = "C"
        env["LANG"] = "C"
        env.pop("PYTHONIOENCODING", None)
        env["ICLOUD_MAIL_KEYCHAIN_SERVICE"] = "nonexistent-test-service-xyz"
        env.pop("ICLOUD_MAIL_USER", None)
        env.pop("ICLOUD_MAIL_APP_PASSWORD", None)

        payload = (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "unknown_tool_café_日本語", "arguments": {}},
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        proc = subprocess.run(
            ["/usr/bin/python3", str(SERVER_SCRIPT)],
            input=payload.encode("utf-8"),
            capture_output=True,
            env=env,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr.decode("utf-8", errors="replace"))
        resp = json.loads(proc.stdout.decode("utf-8").strip())
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("café_日本語", resp["result"]["content"][0]["text"])

    def test_subprocess_stdio_roundtrip(self) -> None:
        env = dict(os.environ)
        env["ICLOUD_MAIL_KEYCHAIN_SERVICE"] = "nonexistent-test-service-xyz"
        env.pop("ICLOUD_MAIL_USER", None)
        env.pop("ICLOUD_MAIL_APP_PASSWORD", None)

        payload = (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"},
                }
            )
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            + "\n"
        )
        proc = subprocess.run(
            ["/usr/bin/python3", str(SERVER_SCRIPT)],
            input=payload,
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr: {proc.stderr}")
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        resp1 = json.loads(lines[0])
        resp2 = json.loads(lines[1])
        self.assertEqual(resp1["id"], 1)
        self.assertEqual(resp2["id"], 2)
        self.assertEqual({t["name"] for t in resp2["result"]["tools"]}, EXPECTED_TOOLS)


if __name__ == "__main__":
    unittest.main()
