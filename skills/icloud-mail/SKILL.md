---
name: icloud-mail
description: Search, read, filter, move, delete, draft, and send emails across all folders (including Archive and Trash) of the user's Apple iCloud Mail account and iCloud+ custom domains via the icloud-mail MCP server.
---

# iCloud Mail Skill

Use the `icloud-mail` MCP server tools (`icloud_mail_*`) to manage the user's Apple iCloud Mail account (including iCloud+ custom domain addresses that arrive in the same inbox).

## First-Time Setup Check

If any tool reports missing macOS Keychain credentials, do **not** ask the user to paste their App-Specific Password in chat. Instead, direct them to run the local Keychain setup script in their terminal:

```bash
bash ~/.gemini/config/plugins/icloud-mail/scripts/setup-keychain.sh
```

Once they have run it, verify connectivity with `icloud_mail_status`.

## Folder Aliases & Special Folders

Every tool accepting a folder name resolves iCloud's real mailbox names automatically via IMAP `SPECIAL-USE` discovery. You can pass either exact folder names (e.g., `Receipts/2026`, `Bills & Receipts`) or friendly aliases:

- `inbox` → `INBOX`
- `archive` → `Archive`
- `trash` / `deleted` → `Deleted Messages`
- `drafts` → `Drafts`
- `sent` → `Sent Messages`
- `junk` / `spam` → `Junk`

Call `icloud_mail_list_folders` first when you need to see custom folders or check unread counts.

## Core Workflows

### 1. Look Up Emails Across All Folders (Including Archive & Trash)
- Call `icloud_mail_search_messages` with `folder: "ALL"` (the default) to search every selectable folder — including `INBOX`, `Archive`, `Deleted Messages` (Trash), `Sent Messages`, `Drafts`, `Junk`, and custom folders.
- Narrow with `query`, `from_addr`, `to_addr`, `subject`, `since` (`YYYY-MM-DD`), `before` (`YYYY-MM-DD`), `unread_only`, or `flagged_only`.
- Read full content with `icloud_mail_get_message(folder, uid)`. Note: `mark_read` defaults to `false` so inspecting messages does not unexpectedly flip unread state.

### 2. Filter, Triage & Organize
- Use `icloud_mail_list_messages` or `icloud_mail_search_messages` to gather matching UIDs.
- Move messages in bulk with `icloud_mail_move_messages(source_folder, uids, destination_folder)`.
- Mark read/unread or flagged/unflagged in bulk with `icloud_mail_update_flags(folder, uids, seen=..., flagged=...)`.
- Delete messages with `icloud_mail_delete_messages(folder, uids)` (moves to Trash by default; pass `permanent: true` only when the user explicitly asks to permanently delete).
- Empty Trash or Junk with `icloud_mail_empty_trash(folder="trash"|"junk", older_than_days=...)`.
- Manage folders themselves with `icloud_mail_create_folder`, `icloud_mail_move_folder` (rename or nest under a parent path using `/`), and `icloud_mail_delete_folder` (pass `move_messages_to` to preserve contents).

### 3. Draft & Send Emails (Including Custom Domains)
- **Drafting:** Call `icloud_mail_create_draft` to save into iCloud's `Drafts` folder (syncs immediately to Apple Mail on Mac, iPhone, and iPad). Pass `replace_draft_uid` when revising an existing draft.
- **Sending:** Call `icloud_mail_send_email` to send directly via iCloud SMTP (and append a copy to `Sent Messages`). To send an existing draft and remove it from `Drafts`, pass `draft_uid`.
- **Replying & Custom Domains:** Pass `reply_to_folder` and `reply_to_uid` so `In-Reply-To`, `References`, and `From` are populated automatically. If the original email's `To`/`Delivered-To` shows a specific owned custom domain address that isn't in `settings.json`'s `from_aliases`, pass it explicitly as `from_address`.
