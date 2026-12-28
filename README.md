# iCloud Mail MCP Server & Antigravity Plugin

A zero-dependency Python 3 MCP (Model Context Protocol) server and [Antigravity](https://antigravity.google) plugin for **Apple iCloud Mail** (including **iCloud+ Custom Email Domains**).

Connects directly to iCloud Mail over TLS IMAP (`imap.mail.me.com:993`) and SMTP STARTTLS (`smtp.mail.me.com:587`) — fast, headless (Apple Mail does not need to be open), and stores your App-Specific Password securely in **macOS Keychain** rather than plaintext files.

## Features

- **14 MCP tools** (`icloud_mail_*`) using Python 3 standard library only (no `pip install` or `npm install` required)
- **Search & read across all folders** — `INBOX`, `Archive`, `Deleted Messages` (Trash), `Sent Messages`, `Drafts`, `Junk`, and nested custom folders (including `&` and Unicode/emoji folder names via RFC 3501 Modified UTF-7)
- **Filter & triage** — bulk move messages (`UID MOVE` with `COPY`+`EXPUNGE` fallback), mark read/unread, flag/unflag, delete to Trash (default) or permanently expunge, empty Trash/Junk
- **Folder management** — list with total/unread counts, create nested folders, rename/move folders, delete folders with optional message migration
- **Draft & send** — save drafts straight into iCloud `Drafts` (syncing automatically to Apple Mail on Mac, iPhone, and iPad), send emails or existing drafts via SMTP (saving a copy to `Sent Messages`), reply threading (`In-Reply-To`/`References`), and strict allowlist matching for iCloud+ custom domain `From:` addresses

## Requirements

- macOS with `/usr/bin/python3` (Python 3.9+) and macOS Keychain (`/usr/bin/security`)
- An Apple **App-Specific Password** from [account.apple.com](https://account.apple.com) → **Sign-In and Security** → **App-Specific Passwords**

## Quick Install (Antigravity)

```bash
git clone https://github.com/russellkendall-git/icloud-mail-mcp.git /tmp/icloud-mail-mcp
bash /tmp/icloud-mail-mcp/install.sh
```

`install.sh`:
1. Installs the plugin to `~/.gemini/config/plugins/icloud-mail/` (preserving any existing local `settings.json`)
2. Generates a machine-specific `mcp_config.json` with your `$HOME` path
3. Runs the unit test suite
4. Launches `scripts/setup-keychain.sh` to store your Apple ID and App-Specific Password in macOS Keychain (`antigravity-icloud-mail`) and test live IMAP + SMTP login

Restart or refresh Antigravity if the plugin does not appear immediately under **Plugins → Installed**.

### Updating an Existing Install

```bash
git pull
bash install.sh --no-setup
```

### Re-running Keychain & Custom Domain Setup

```bash
bash ~/.gemini/config/plugins/icloud-mail/scripts/setup-keychain.sh
```

## Using with Other MCP Clients (Claude Desktop, Cursor, etc.)

`server/icloud_mail_mcp.py` speaks standard MCP newline-delimited JSON-RPC 2.0 over stdio (`2024-11-05` through `2025-11-25`). After running `scripts/setup-keychain.sh` once, point any MCP client at:

```json
{
  "mcpServers": {
    "icloud-mail": {
      "command": "/usr/bin/python3",
      "args": ["/path/to/icloud-mail-mcp/server/icloud_mail_mcp.py"]
    }
  }
}
```

## Security Notes

- Credentials are stored in macOS Keychain under service `antigravity-icloud-mail` (never written to `mcp_config.json`, `settings.json`, or logs) and redacted from all error messages.
- `rules/AGENTS.md` configures low-friction personal-email behavior (deleting moves to Trash by default; permanent deletion only when explicitly asked). Edit `rules/AGENTS.md` if you prefer confirmation prompts before sending.

## Running Tests

```bash
PYTHONPATH=. /usr/bin/python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
