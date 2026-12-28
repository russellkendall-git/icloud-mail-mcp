#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from server.config import ConfigError, load_config, redact_secret
from server.mail_client import ICloudMailClient

SERVER_INFO = {
    "name": "icloud-mail",
    "version": "1.0.0",
}

SUPPORTED_PROTOCOLS = {
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
    "2025-11-25",
}
DEFAULT_PROTOCOL = "2025-03-26"

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "icloud_mail_status",
        "description": (
            "Verify iCloud Mail credentials (macOS Keychain or env), test IMAP & SMTP "
            "connectivity, and list discovered special folders (Inbox, Archive, Trash, "
            "Drafts, Sent, Junk) plus default From settings."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "icloud_mail_list_folders",
        "description": (
            "List all folders/mailboxes in iCloud Mail (including INBOX, Archive, Trash, "
            "Junk, Sent, Drafts, and custom folders) with special-use roles and optional "
            "total/unread counts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_counts": {
                    "type": "boolean",
                    "description": "Include total and unread message counts per folder (default true).",
                    "default": True,
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "icloud_mail_create_folder",
        "description": "Create a new folder in iCloud Mail. Use '/' for nested folders (e.g. 'Receipts/2026').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {
                    "type": "string",
                    "description": "Folder name or nested path (e.g. 'Receipts' or 'Receipts/2026').",
                }
            },
            "required": ["folder"],
            "additionalProperties": False,
        },
    },
    {
        "name": "icloud_mail_move_folder",
        "description": "Rename a folder or move it under another parent folder in iCloud Mail.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_folder": {
                    "type": "string",
                    "description": "Existing folder name or path.",
                },
                "destination_folder": {
                    "type": "string",
                    "description": "New folder name or nested destination path (e.g. 'Archive/OldReceipts').",
                },
            },
            "required": ["source_folder", "destination_folder"],
            "additionalProperties": False,
        },
    },
    {
        "name": "icloud_mail_delete_folder",
        "description": (
            "Delete a custom folder in iCloud Mail. Refuses to delete non-empty folders "
            "unless move_messages_to is supplied or force=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {
                    "type": "string",
                    "description": "Folder name or path to delete.",
                },
                "move_messages_to": {
                    "type": "string",
                    "description": "Optional destination folder to move existing messages into before deleting.",
                },
                "force": {
                    "type": "boolean",
                    "description": "Delete even if folder is non-empty (default false).",
                    "default": False,
                },
            },
            "required": ["folder"],
            "additionalProperties": False,
        },
    },
    {
        "name": "icloud_mail_list_messages",
        "description": (
            "List newest messages in a folder (supports aliases: inbox, archive, trash, "
            "drafts, sent, junk, or any custom folder name) with headers and flags."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {
                    "type": "string",
                    "description": "Folder name or alias (default 'INBOX').",
                    "default": "INBOX",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum messages to return (1-100, default 25).",
                    "default": 25,
                },
                "offset": {
                    "type": "integer",
                    "description": "Pagination offset from newest message (default 0).",
                    "default": 0,
                },
                "unread_only": {
                    "type": "boolean",
                    "description": "Return only unread messages (default false).",
                    "default": False,
                },
                "flagged_only": {
                    "type": "boolean",
                    "description": "Return only flagged messages (default false).",
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "icloud_mail_search_messages",
        "description": (
            "Search emails across ALL folders by default (including INBOX, Archive, Trash, "
            "Sent, Drafts, Junk, and custom folders), or narrow to a specific folder or list of folders."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {
                    "oneOf": [
                        {"type": "string"},
                        {"type": "array", "items": {"type": "string"}},
                    ],
                    "description": "'ALL' (default, searches every selectable folder including Archive and Trash), a single folder/alias, or an array of folders.",
                    "default": "ALL",
                },
                "query": {
                    "type": "string",
                    "description": "Full-text search query across headers and body.",
                },
                "from_addr": {
                    "type": "string",
                    "description": "Filter by sender address or name.",
                },
                "to_addr": {
                    "type": "string",
                    "description": "Filter by recipient address (useful for custom domains).",
                },
                "subject": {
                    "type": "string",
                    "description": "Filter by subject text.",
                },
                "since": {
                    "type": "string",
                    "description": "Messages on or after date (YYYY-MM-DD).",
                },
                "before": {
                    "type": "string",
                    "description": "Messages before date (YYYY-MM-DD).",
                },
                "unread_only": {
                    "type": "boolean",
                    "description": "Only unread messages (default false).",
                    "default": False,
                },
                "flagged_only": {
                    "type": "boolean",
                    "description": "Only flagged messages (default false).",
                    "default": False,
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum messages to return (1-100, default 25).",
                    "default": 25,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "icloud_mail_get_message",
        "description": (
            "Read the full contents of a message by folder and UID, including headers, "
            "decoded plain-text body (with HTML fallback), flags, and attachment metadata. "
            "Does not mark unread messages as read unless mark_read=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {
                    "type": "string",
                    "description": "Folder name or alias containing the message.",
                },
                "uid": {
                    "type": "integer",
                    "description": "IMAP UID of the message.",
                },
                "include_html": {
                    "type": "boolean",
                    "description": "Include raw HTML body if present (default false).",
                    "default": False,
                },
                "max_body_chars": {
                    "type": "integer",
                    "description": "Maximum body characters returned (default 20000).",
                    "default": 20000,
                },
                "mark_read": {
                    "type": "boolean",
                    "description": "Mark the message as read when fetching (default false).",
                    "default": False,
                },
            },
            "required": ["folder", "uid"],
            "additionalProperties": False,
        },
    },
    {
        "name": "icloud_mail_move_messages",
        "description": "Move one or more messages (by UID list) from source_folder to destination_folder.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_folder": {
                    "type": "string",
                    "description": "Source folder name or alias.",
                },
                "uids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "List of message UIDs to move.",
                },
                "destination_folder": {
                    "type": "string",
                    "description": "Destination folder name or alias (e.g. 'Archive', 'Receipts/2026').",
                },
            },
            "required": ["source_folder", "uids", "destination_folder"],
            "additionalProperties": False,
        },
    },
    {
        "name": "icloud_mail_delete_messages",
        "description": (
            "Delete one or more messages. Moves them to Trash ('Deleted Messages') by default; "
            "set permanent=true to permanently expunge them."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {
                    "type": "string",
                    "description": "Folder name or alias containing the messages.",
                },
                "uids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "List of message UIDs to delete.",
                },
                "permanent": {
                    "type": "boolean",
                    "description": "Permanently expunge instead of moving to Trash (default false).",
                    "default": False,
                },
            },
            "required": ["folder", "uids"],
            "additionalProperties": False,
        },
    },
    {
        "name": "icloud_mail_update_flags",
        "description": "Mark one or more messages read/unread and/or flagged/unflagged.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {
                    "type": "string",
                    "description": "Folder name or alias containing the messages.",
                },
                "uids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "List of message UIDs to update.",
                },
                "seen": {
                    "type": "boolean",
                    "description": "True to mark read, False to mark unread.",
                },
                "flagged": {
                    "type": "boolean",
                    "description": "True to flag, False to unflag.",
                },
            },
            "required": ["folder", "uids"],
            "additionalProperties": False,
        },
    },
    {
        "name": "icloud_mail_empty_trash",
        "description": "Permanently delete messages in Trash (or Junk), optionally only those older than N days.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {
                    "type": "string",
                    "description": "'trash' (default) or 'junk'.",
                    "default": "trash",
                },
                "older_than_days": {
                    "type": "integer",
                    "description": "Optional: only permanently delete messages older than this many days.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "icloud_mail_create_draft",
        "description": (
            "Save a draft email into iCloud's Drafts folder (syncs automatically to Apple Mail "
            "on Mac/iPhone/iPad). Supports replying with threading headers, choosing a custom-domain "
            "From address, and replacing an existing draft UID."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Recipient email addresses (optional when replying with reply_to_folder + reply_to_uid).",
                    "default": [],
                },
                "subject": {
                    "type": "string",
                    "description": "Email subject (optional when replying; defaults to 'Re: <original>').",
                    "default": "",
                },
                "body_text": {
                    "type": "string",
                    "description": "Plain-text body of the draft.",
                },
                "body_html": {
                    "type": "string",
                    "description": "Optional HTML body of the draft.",
                },
                "cc": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional CC recipients.",
                },
                "bcc": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional BCC recipients.",
                },
                "from_address": {
                    "type": "string",
                    "description": "Optional From address (e.g. an iCloud+ custom domain or alias).",
                },
                "reply_to_folder": {
                    "type": "string",
                    "description": "Folder of message being replied to (for In-Reply-To/References & From matching).",
                },
                "reply_to_uid": {
                    "type": "integer",
                    "description": "UID of message being replied to.",
                },
                "replace_draft_uid": {
                    "type": "integer",
                    "description": "Optional existing draft UID to replace/delete after saving the updated draft.",
                },
                "attachments": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional local file paths to attach.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "icloud_mail_send_email",
        "description": (
            "Send an email via iCloud SMTP and save a copy to Sent Messages. Supports sending "
            "a newly composed email, replying to an existing message, or sending an existing "
            "draft by draft_uid (and removing it from Drafts)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Recipient email addresses (not required if draft_uid or reply_to_* is supplied).",
                },
                "subject": {
                    "type": "string",
                    "description": "Email subject.",
                },
                "body_text": {
                    "type": "string",
                    "description": "Plain-text body.",
                },
                "body_html": {
                    "type": "string",
                    "description": "Optional HTML body.",
                },
                "cc": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional CC recipients.",
                },
                "bcc": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional BCC recipients.",
                },
                "from_address": {
                    "type": "string",
                    "description": "Optional From address (e.g. an iCloud+ custom domain or alias).",
                },
                "reply_to_folder": {
                    "type": "string",
                    "description": "Folder of message being replied to.",
                },
                "reply_to_uid": {
                    "type": "integer",
                    "description": "UID of message being replied to.",
                },
                "draft_uid": {
                    "type": "integer",
                    "description": "Optional UID of an existing draft in Drafts to send and remove.",
                },
                "save_to_sent": {
                    "type": "boolean",
                    "description": "Save a copy to Sent Messages after sending (default true).",
                    "default": True,
                },
                "attachments": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional local file paths to attach.",
                },
            },
            "additionalProperties": False,
        },
    },
]

_TOOL_METHOD_MAP = {
    "icloud_mail_status": "status",
    "icloud_mail_list_folders": "list_folders",
    "icloud_mail_create_folder": "create_folder",
    "icloud_mail_move_folder": "move_folder",
    "icloud_mail_delete_folder": "delete_folder",
    "icloud_mail_list_messages": "list_messages",
    "icloud_mail_search_messages": "search_messages",
    "icloud_mail_get_message": "get_message",
    "icloud_mail_move_messages": "move_messages",
    "icloud_mail_delete_messages": "delete_messages",
    "icloud_mail_update_flags": "update_flags",
    "icloud_mail_empty_trash": "empty_trash",
    "icloud_mail_create_draft": "create_draft",
    "icloud_mail_send_email": "send_email",
}


def _default_client_factory() -> ICloudMailClient:
    return ICloudMailClient(load_config())


def handle_tool_call(
    name: str,
    arguments: Optional[Dict[str, Any]],
    client_factory: Optional[Callable[[], Any]] = None,
) -> Dict[str, Any]:
    method_name = _TOOL_METHOD_MAP.get(name)
    if not method_name:
        return {
            "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
            "isError": True,
        }

    args = arguments if isinstance(arguments, dict) else {}
    factory = client_factory or _default_client_factory
    client = None
    try:
        client = factory()
        method = getattr(client, method_name)
        result = method(**args)
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(result, indent=2, ensure_ascii=False),
                }
            ]
        }
    except ConfigError as exc:
        return {
            "content": [{"type": "text", "text": str(exc)}],
            "isError": True,
        }
    except Exception as exc:
        msg = str(exc)
        secret = getattr(getattr(client, "config", None), "app_password", None)
        msg = redact_secret(msg, secret)
        msg = redact_secret(msg, os.environ.get("ICLOUD_MAIL_APP_PASSWORD"))
        return {
            "content": [{"type": "text", "text": f"Error: {msg}"}],
            "isError": True,
        }


def handle_message(
    msg: Any,
    client_factory: Optional[Callable[[], Any]] = None,
) -> Optional[Dict[str, Any]]:
    if not isinstance(msg, dict):
        return None

    msg_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    is_notification = "id" not in msg or msg_id is None

    try:
        if method in ("notifications/initialized", "notifications/cancelled"):
            return None

        if method == "initialize":
            requested = params.get("protocolVersion") if isinstance(params, dict) else None
            protocol = requested if requested in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
            if is_notification:
                return None
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": protocol,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                },
            }

        if method == "ping":
            if is_notification:
                return None
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

        if method == "tools/list":
            if is_notification:
                return None
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"tools": TOOLS},
            }

        if method == "tools/call":
            tool_name = params.get("name") if isinstance(params, dict) else ""
            tool_args = params.get("arguments") if isinstance(params, dict) else {}
            result = handle_tool_call(
                str(tool_name or ""),
                tool_args if isinstance(tool_args, dict) else {},
                client_factory=client_factory,
            )
            if is_notification:
                return None
            return {"jsonrpc": "2.0", "id": msg_id, "result": result}

        if not is_notification:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        return None
    except Exception as exc:
        if is_notification:
            return None
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32603, "message": str(exc) or "Internal server error"},
        }


def _send(payload: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except ValueError as exc:
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
            )
            continue

        response = handle_message(parsed)
        if response is not None:
            _send(response)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
