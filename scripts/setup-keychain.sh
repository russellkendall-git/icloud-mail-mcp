#!/usr/bin/env bash
set -euo pipefail

PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE="${ICLOUD_MAIL_KEYCHAIN_SERVICE:-antigravity-icloud-mail}"
SETTINGS_FILE="${PLUGIN_DIR}/settings.json"

echo "=== Antigravity iCloud Mail Keychain Setup ==="
echo
echo "Before continuing, generate an App-Specific Password at:"
echo "  https://account.apple.com -> Sign-In and Security -> App-Specific Passwords"
echo

read -r -p "Apple ID email (e.g. you@icloud.com or you@mac.com): " ICLOUD_EMAIL
ICLOUD_EMAIL="${ICLOUD_EMAIL#"${ICLOUD_EMAIL%%[![:space:]]*}"}"
ICLOUD_EMAIL="${ICLOUD_EMAIL%"${ICLOUD_EMAIL##*[![:space:]]}"}"
if [[ -z "${ICLOUD_EMAIL}" ]]; then
  echo "Error: Apple ID email is required." >&2
  exit 1
fi

read -r -s -p "App-Specific Password (input hidden, format xxxx-xxxx-xxxx-xxxx): " APP_PASSWORD
echo
APP_PASSWORD="${APP_PASSWORD#"${APP_PASSWORD%%[![:space:]]*}"}"
APP_PASSWORD="${APP_PASSWORD%"${APP_PASSWORD##*[![:space:]]}"}"
if [[ -z "${APP_PASSWORD}" ]]; then
  echo "Error: App-Specific Password is required." >&2
  exit 1
fi

# Inspect any existing account under this service first (so we only clean up a changed
# account AFTER the new Keychain entry is safely written), and pass the password via
# `security -i` stdin so it never appears in process arguments (`ps`).
OLD_EMAIL="$(PYTHONPATH="${PLUGIN_DIR}" /usr/bin/python3 - "${SERVICE}" <<'PY'
import subprocess, sys
from server.config import _parse_keychain_account
proc = subprocess.run(
    ["/usr/bin/security", "find-generic-password", "-s", sys.argv[1]],
    capture_output=True, text=True, check=False,
)
if proc.returncode == 0:
    acct = _parse_keychain_account(proc.stdout)
    if acct:
        print(acct)
PY
)"

printf '%s' "${APP_PASSWORD}" | /usr/bin/python3 -c '
import subprocess, sys
service, account = sys.argv[1], sys.argv[2]
password = sys.stdin.read().rstrip("\r\n")
def q(val: str) -> str:
    return "\"" + val.replace("\\", "\\\\").replace("\"", "\\\"") + "\""
cmd = f"add-generic-password -U -s {q(service)} -a {q(account)} -w {q(password)}\n"
proc = subprocess.run(["/usr/bin/security", "-i"], input=cmd, text=True, capture_output=True, check=False)
if proc.returncode != 0:
    err = proc.stderr.replace(password, "[REDACTED]") if password else proc.stderr
    print(f"Failed to save credentials to Keychain: {err.strip()}", file=sys.stderr)
    sys.exit(proc.returncode)
' "${SERVICE}" "${ICLOUD_EMAIL}"
unset APP_PASSWORD

if [[ -n "${OLD_EMAIL}" && "${OLD_EMAIL}" != "${ICLOUD_EMAIL}" ]]; then
  /usr/bin/security delete-generic-password -s "${SERVICE}" -a "${OLD_EMAIL}" >/dev/null 2>&1 || true
fi

echo "Saved credentials to macOS Keychain under service '${SERVICE}'."
echo

read -r -p "Default From address (optional, press Enter to use ${ICLOUD_EMAIL}): " DEFAULT_FROM
read -r -p "Owned custom domains / aliases, comma-separated (optional, e.g. @yourdomain.com,alt@other.com): " ALIASES_CSV

/usr/bin/python3 - "${SETTINGS_FILE}" "${DEFAULT_FROM}" "${ALIASES_CSV}" <<'PY'
import json
import sys
from pathlib import Path

settings_path = Path(sys.argv[1])
default_from = sys.argv[2].strip()
aliases_csv = sys.argv[3].strip()

aliases = [a.strip() for a in aliases_csv.split(",") if a.strip()]
if default_from or aliases:
    data = {}
    if settings_path.is_file():
        try:
            existing = json.loads(settings_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                data = existing
        except Exception:
            pass
    if default_from:
        data["default_from"] = default_from
    if aliases:
        data["from_aliases"] = aliases
    settings_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(f"Saved non-secret sender settings to {settings_path}.")
else:
    print("Skipped optional settings.json (using Apple ID as default From).")
PY

IMAP_TARGET="${ICLOUD_MAIL_IMAP_HOST:-imap.mail.me.com}:${ICLOUD_MAIL_IMAP_PORT:-993}"
SMTP_TARGET="${ICLOUD_MAIL_SMTP_HOST:-smtp.mail.me.com}:${ICLOUD_MAIL_SMTP_PORT:-587}"
echo
echo "Testing live IMAP (${IMAP_TARGET}) & SMTP (${SMTP_TARGET}) connection using Keychain..."
env -u ICLOUD_MAIL_USER -u ICLOUD_MAIL_APP_PASSWORD PYTHONPATH="${PLUGIN_DIR}" ICLOUD_MAIL_KEYCHAIN_SERVICE="${SERVICE}" /usr/bin/python3 - <<'PY'
import json
import sys
from server.config import load_config
from server.mail_client import ICloudMailClient

try:
    cfg = load_config()
    status = ICloudMailClient(cfg).status()
    print(json.dumps(status, indent=2))
except Exception as exc:
    print(f"Connection test failed: {exc}", file=sys.stderr)
    sys.exit(1)
PY

echo
echo "Setup complete! Your iCloud Mail plugin is ready."
