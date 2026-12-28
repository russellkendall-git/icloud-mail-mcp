from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Mapping, Optional, Sequence, Tuple

PLUGIN_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SETTINGS_PATH = PLUGIN_DIR / "settings.json"
DEFAULT_SETUP_SCRIPT = PLUGIN_DIR / "scripts" / "setup-keychain.sh"
DEFAULT_KEYCHAIN_SERVICE = "antigravity-icloud-mail"

IMAP_HOST = "imap.mail.me.com"
IMAP_PORT = 993
SMTP_HOST = "smtp.mail.me.com"
SMTP_PORT = 587

_ACCT_RE = re.compile(r'"acct"<blob>="([^"]+)"')
_ACCT_HEX_RE = re.compile(r'"acct"<blob>=0x([0-9A-Fa-f]+)')


class ConfigError(Exception):
    """Raised when iCloud Mail credentials or settings cannot be loaded."""


@dataclass
class MailConfig:
    username: str
    app_password: str
    source: str
    default_from: str
    from_aliases: List[str] = field(default_factory=list)
    imap_host: str = IMAP_HOST
    imap_port: int = IMAP_PORT
    smtp_host: str = SMTP_HOST
    smtp_port: int = SMTP_PORT


SecurityRunner = Callable[[Sequence[str]], Tuple[int, str, str]]


def _default_security_runner(args: Sequence[str]) -> Tuple[int, str, str]:
    proc = subprocess.run(
        ["/usr/bin/security", *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    return (proc.returncode, proc.stdout, proc.stderr)


def load_settings(settings_path: Optional[Path] = None) -> dict:
    path = settings_path if settings_path is not None else DEFAULT_SETTINGS_PATH
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"Failed to read settings file {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"Invalid settings file {path}: expected a JSON object.")
    return raw


def _parse_keychain_account(stdout: str) -> Optional[str]:
    match = _ACCT_RE.search(stdout)
    if match:
        return match.group(1).strip()
    hex_match = _ACCT_HEX_RE.search(stdout)
    if hex_match:
        try:
            return bytes.fromhex(hex_match.group(1)).decode("utf-8").strip()
        except ValueError:
            return None
    return None


def _read_keychain_credentials(
    service: str, security_runner: SecurityRunner
) -> Tuple[str, str]:
    rc_meta, out_meta, _ = security_runner(["find-generic-password", "-s", service])
    if rc_meta != 0:
        raise ConfigError(
            f"No iCloud Mail credentials found in macOS Keychain (service '{service}'). "
            f"Run 'bash {DEFAULT_SETUP_SCRIPT}' in your terminal to save your Apple ID and "
            "App-Specific Password to Keychain."
        )

    username = _parse_keychain_account(out_meta)
    if not username:
        raise ConfigError(
            f"Keychain item '{service}' is missing an account email. "
            f"Re-run 'bash {DEFAULT_SETUP_SCRIPT}' to update it."
        )

    rc_pw, out_pw, _ = security_runner(["find-generic-password", "-s", service, "-w"])
    app_password = out_pw.strip()
    if rc_pw != 0 or not app_password:
        raise ConfigError(
            f"Could not read App-Specific Password from macOS Keychain (service '{service}'). "
            f"Re-run 'bash {DEFAULT_SETUP_SCRIPT}' or unlock your login Keychain."
        )

    return username, app_password


def load_config(
    env: Optional[Mapping[str, str]] = None,
    settings_path: Optional[Path] = None,
    security_runner: Optional[SecurityRunner] = None,
) -> MailConfig:
    env_map = os.environ if env is None else env
    runner = _default_security_runner if security_runner is None else security_runner

    env_user = (env_map.get("ICLOUD_MAIL_USER") or "").strip()
    env_password = (env_map.get("ICLOUD_MAIL_APP_PASSWORD") or "").strip()

    if env_user and env_password:
        username = env_user
        app_password = env_password
        source = "env"
    else:
        service = (
            env_map.get("ICLOUD_MAIL_KEYCHAIN_SERVICE") or DEFAULT_KEYCHAIN_SERVICE
        ).strip()
        username, app_password = _read_keychain_credentials(service, runner)
        source = "keychain"

    settings = load_settings(settings_path)
    default_from = (
        (env_map.get("ICLOUD_MAIL_DEFAULT_FROM") or "").strip()
        or str(settings.get("default_from") or "").strip()
        or username
    )

    raw_aliases = settings.get("from_aliases")
    from_aliases: List[str] = []
    if raw_aliases is None:
        pass
    elif isinstance(raw_aliases, str):
        cleaned = raw_aliases.strip()
        if cleaned:
            from_aliases.append(cleaned)
    elif isinstance(raw_aliases, list):
        for item in raw_aliases:
            if not isinstance(item, str):
                raise ConfigError(
                    "Invalid 'from_aliases' in settings.json: every entry must be a string."
                )
            cleaned = item.strip()
            if cleaned and cleaned not in from_aliases:
                from_aliases.append(cleaned)
    else:
        raise ConfigError(
            "Invalid 'from_aliases' in settings.json: expected a list of strings."
        )

    imap_host = (env_map.get("ICLOUD_MAIL_IMAP_HOST") or IMAP_HOST).strip()
    smtp_host = (env_map.get("ICLOUD_MAIL_SMTP_HOST") or SMTP_HOST).strip()
    imap_port = _parse_port(env_map.get("ICLOUD_MAIL_IMAP_PORT"), IMAP_PORT, "ICLOUD_MAIL_IMAP_PORT")
    smtp_port = _parse_port(env_map.get("ICLOUD_MAIL_SMTP_PORT"), SMTP_PORT, "ICLOUD_MAIL_SMTP_PORT")

    return MailConfig(
        username=username,
        app_password=app_password,
        source=source,
        default_from=default_from,
        from_aliases=from_aliases,
        imap_host=imap_host,
        imap_port=imap_port,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
    )


def _parse_port(raw: Optional[str], default: int, name: str) -> int:
    text = (raw or "").strip()
    if not text:
        return default
    try:
        port = int(text)
    except ValueError:
        raise ConfigError(f"Invalid {name} '{text}': must be an integer between 1 and 65535.") from None
    if not (1 <= port <= 65535):
        raise ConfigError(f"Invalid {name} '{text}': port must be between 1 and 65535.")
    return port


def redact_secret(text: str, secret: Optional[str]) -> str:
    if not text or not secret:
        return text
    variants = [secret]
    str_repr = repr(secret)[1:-1]
    if str_repr and str_repr not in variants:
        variants.append(str_repr)
    bytes_repr = repr(secret.encode("utf-8"))[2:-1]
    if bytes_repr and bytes_repr not in variants:
        variants.append(bytes_repr)
    variants.sort(key=len, reverse=True)
    result = text
    for variant in variants:
        result = result.replace(variant, "[REDACTED]")
    return result
