from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from server.config import (
    DEFAULT_KEYCHAIN_SERVICE,
    IMAP_HOST,
    IMAP_PORT,
    SMTP_HOST,
    SMTP_PORT,
    ConfigError,
    load_config,
    redact_secret,
)


class TestConfig(unittest.TestCase):
    def test_env_overrides_keychain(self) -> None:
        called = False

        def fake_security(args):
            nonlocal called
            called = True
            return (0, "", "")

        cfg = load_config(
            env={
                "ICLOUD_MAIL_USER": "test@icloud.com",
                "ICLOUD_MAIL_APP_PASSWORD": "abcd-efgh-ijkl-mnop",
            },
            settings_path=Path("/nonexistent/settings.json"),
            security_runner=fake_security,
        )
        self.assertFalse(called)
        self.assertEqual(cfg.username, "test@icloud.com")
        self.assertEqual(cfg.app_password, "abcd-efgh-ijkl-mnop")
        self.assertEqual(cfg.source, "env")
        self.assertEqual(cfg.default_from, "test@icloud.com")
        self.assertEqual(cfg.from_aliases, [])
        self.assertEqual(cfg.imap_host, IMAP_HOST)
        self.assertEqual(cfg.imap_port, IMAP_PORT)
        self.assertEqual(cfg.smtp_host, SMTP_HOST)
        self.assertEqual(cfg.smtp_port, SMTP_PORT)

    def test_keychain_reads_account_and_password_and_settings(self) -> None:
        seen_services = []

        def fake_security(args):
            if "-s" in args:
                seen_services.append(args[args.index("-s") + 1])
            if "-w" in args:
                return (0, "xxxx-yyyy-zzzz-wwww\n", "")
            return (
                0,
                'keychain: "/Users/u/Library/Keychains/login.keychain-db"\n'
                'class: "genp"\n'
                'attributes:\n'
                '    "acct"<blob>="alex@icloud.com"\n'
                '    "svce"<blob>="antigravity-icloud-mail"\n',
                "",
            )

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "settings.json"
            sp.write_text(
                json.dumps(
                    {
                        "default_from": "me@custom.example",
                        "from_aliases": ["@custom.example", "alt@studio.example"],
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(env={}, settings_path=sp, security_runner=fake_security)

        self.assertEqual(cfg.username, "alex@icloud.com")
        self.assertEqual(cfg.app_password, "xxxx-yyyy-zzzz-wwww")
        self.assertEqual(cfg.source, "keychain")
        self.assertEqual(cfg.default_from, "me@custom.example")
        self.assertEqual(cfg.from_aliases, ["@custom.example", "alt@studio.example"])
        self.assertTrue(all(s == DEFAULT_KEYCHAIN_SERVICE for s in seen_services))

    def test_custom_keychain_service_and_default_from_env(self) -> None:
        seen_services = []

        def fake_security(args):
            if "-s" in args:
                seen_services.append(args[args.index("-s") + 1])
            if "-w" in args:
                return (0, "pw-1234\n", "")
            return (0, '    "acct"<blob>="user@icloud.com"\n', "")

        cfg = load_config(
            env={
                "ICLOUD_MAIL_KEYCHAIN_SERVICE": "custom-svc",
                "ICLOUD_MAIL_DEFAULT_FROM": "override@custom.example",
            },
            settings_path=Path("/nonexistent/settings.json"),
            security_runner=fake_security,
        )
        self.assertEqual(seen_services, ["custom-svc", "custom-svc"])
        self.assertEqual(cfg.default_from, "override@custom.example")

    def test_missing_credentials_raises_actionable_error(self) -> None:
        def fake_security(args):
            return (
                44,
                "",
                "security: SecKeychainSearchCopyNext: The specified item could not be found",
            )

        with self.assertRaises(ConfigError) as ctx:
            load_config(
                env={},
                settings_path=Path("/nonexistent/settings.json"),
                security_runner=fake_security,
            )
        self.assertIn("bash ", str(ctx.exception))
        self.assertIn("setup-keychain.sh", str(ctx.exception))

    def test_redact_secret_removes_password(self) -> None:
        msg = "LOGIN failed for user with abcd-efgh-ijkl-mnop rejected"
        self.assertEqual(
            redact_secret(msg, "abcd-efgh-ijkl-mnop"),
            "LOGIN failed for user with [REDACTED] rejected",
        )
        self.assertEqual(redact_secret("clean message", None), "clean message")
        self.assertEqual(redact_secret("clean message", ""), "clean message")

    def test_settings_from_aliases_coerces_string_and_rejects_invalid_type(self) -> None:
        env = {"ICLOUD_MAIL_USER": "u@icloud.com", "ICLOUD_MAIL_APP_PASSWORD": "pw"}
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "settings.json"
            sp.write_text(json.dumps({"from_aliases": "@custom.example"}), encoding="utf-8")
            cfg = load_config(env=env, settings_path=sp)
            self.assertEqual(cfg.from_aliases, ["@custom.example"])

            sp.write_text(json.dumps({"from_aliases": 12345}), encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(env=env, settings_path=sp)


if __name__ == "__main__":
    unittest.main()
