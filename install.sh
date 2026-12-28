#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="${ANTIGRAVITY_ICLOUD_MAIL_DIR:-${HOME}/.gemini/config/plugins/icloud-mail}"
SERVICE="${ICLOUD_MAIL_KEYCHAIN_SERVICE:-antigravity-icloud-mail}"
RUN_SETUP="auto"

for arg in "$@"; do
  case "${arg}" in
    --setup) RUN_SETUP="yes" ;;
    --no-setup) RUN_SETUP="no" ;;
    -h|--help)
      echo "Usage: bash install.sh [--setup | --no-setup]"
      echo "  Installs/updates the icloud-mail Antigravity plugin into:"
      echo "    ${TARGET_DIR}"
      echo "  Options:"
      echo "    --setup     Always run interactive macOS Keychain setup after install"
      echo "    --no-setup  Skip Keychain setup (only install files and run unit tests)"
      exit 0
      ;;
    *)
      echo "Unknown option: ${arg}" >&2
      exit 1
      ;;
  esac
done

echo "Installing icloud-mail plugin to: ${TARGET_DIR}"
mkdir -p "${TARGET_DIR}"

REPO_REAL="$(cd "${REPO_DIR}" && pwd -P)"
TARGET_REAL="$(cd "${TARGET_DIR}" && pwd -P)"

# Sync plugin components without touching local settings.json (skip copy if running in-place)
if [[ "${REPO_REAL}" != "${TARGET_REAL}" ]]; then
  for item in plugin.json README.md assets server scripts skills rules tests; do
    if [[ -e "${REPO_DIR}/${item}" ]]; then
      rm -rf "${TARGET_DIR:?}/${item}"
      cp -R "${REPO_DIR}/${item}" "${TARGET_DIR}/${item}"
    fi
  done
fi

# Clean any __pycache__ copied over
find "${TARGET_DIR}" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true
find "${TARGET_DIR}" -name '*.pyc' -delete 2>/dev/null || true

chmod +x "${TARGET_DIR}/server/icloud_mail_mcp.py" "${TARGET_DIR}/scripts/setup-keychain.sh"

# Generate machine-specific mcp_config.json using the current user's absolute path
/usr/bin/python3 - "${TARGET_DIR}" <<'PY'
import json
import sys
from pathlib import Path

target = Path(sys.argv[1]).resolve()
mcp_cfg = {
    "mcpServers": {
        "icloud-mail": {
            "command": "/usr/bin/python3",
            "args": [str(target / "server" / "icloud_mail_mcp.py")],
        }
    }
}
(target / "mcp_config.json").write_text(
    json.dumps(mcp_cfg, indent=2) + "\n", encoding="utf-8"
)
print(f"Wrote {target / 'mcp_config.json'}")
PY

echo "Running unit tests..."
PYTHONPATH="${TARGET_DIR}" /usr/bin/python3 -m unittest discover -s "${TARGET_DIR}/tests" -q
echo "Unit tests passed."

if [[ "${RUN_SETUP}" == "no" ]]; then
  echo "Install complete (--no-setup specified)."
  exit 0
fi

HAS_KEYCHAIN="no"
if /usr/bin/security find-generic-password -s "${SERVICE}" >/dev/null 2>&1; then
  HAS_KEYCHAIN="yes"
fi

if [[ "${RUN_SETUP}" == "yes" || "${HAS_KEYCHAIN}" == "no" ]]; then
  echo
  bash "${TARGET_DIR}/scripts/setup-keychain.sh"
else
  echo
  echo "Existing macOS Keychain credentials found (service '${SERVICE}')."
  echo "Re-run 'bash ${TARGET_DIR}/scripts/setup-keychain.sh' anytime to update credentials or aliases."
fi

echo
echo "Done! Refresh or restart Antigravity if the plugin does not appear immediately."
