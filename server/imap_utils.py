from __future__ import annotations

import base64
import mimetypes
import re
from dataclasses import dataclass, field
from email import policy
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate, getaddresses, make_msgid, parseaddr
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple, Union


@dataclass
class FolderInfo:
    name: str
    raw_name: str
    delimiter: str
    attributes: List[str] = field(default_factory=list)
    role: Optional[str] = None
    selectable: bool = True


_ROLE_BY_ATTR = {
    "\\inbox": "inbox",
    "\\archive": "archive",
    "\\trash": "trash",
    "\\drafts": "drafts",
    "\\sent": "sent",
    "\\junk": "junk",
}

_FALLBACK_NAMES_BY_ROLE = {
    "inbox": ("inbox",),
    "archive": ("archive",),
    "trash": ("deleted messages", "trash", "bin"),
    "drafts": ("drafts", "draft"),
    "sent": ("sent messages", "sent", "sent items"),
    "junk": ("junk", "spam"),
}

_ALIAS_TO_ROLE = {
    "inbox": "inbox",
    "archive": "archive",
    "trash": "trash",
    "deleted": "trash",
    "deleted messages": "trash",
    "bin": "trash",
    "draft": "drafts",
    "drafts": "drafts",
    "sent": "sent",
    "sent messages": "sent",
    "sent items": "sent",
    "junk": "junk",
    "spam": "junk",
}

_LIST_LINE_RE = re.compile(
    r'^\((?P<attrs>[^)]*)\)\s+(?P<delim>"(?:\\.|[^"\\])*"|NIL)\s+(?P<name>.*)$'
)


def encode_imap_utf7(name: str) -> str:
    """Encode a Unicode mailbox name into IMAP Modified UTF-7 (RFC 3501 §5.1.3)."""
    out: List[str] = []
    buf: List[str] = []

    def flush_buf() -> None:
        if not buf:
            return
        chunk = "".join(buf).encode("utf-16-be")
        b64 = base64.b64encode(chunk).decode("ascii").rstrip("=").replace("/", ",")
        out.append(f"&{b64}-")
        buf.clear()

    for ch in name:
        code = ord(ch)
        if 0x20 <= code <= 0x7E:
            flush_buf()
            if ch == "&":
                out.append("&-")
            else:
                out.append(ch)
        else:
            buf.append(ch)
    flush_buf()
    return "".join(out)


def decode_imap_utf7(raw: str) -> str:
    """Decode an IMAP Modified UTF-7 mailbox name into Unicode."""
    out: List[str] = []
    i = 0
    n = len(raw)
    while i < n:
        if raw[i] != "&":
            out.append(raw[i])
            i += 1
            continue
        end = raw.find("-", i + 1)
        if end == -1:
            out.append(raw[i:])
            break
        if end == i + 1:
            out.append("&")
        else:
            b64 = raw[i + 1 : end].replace(",", "/")
            pad = (-len(b64)) % 4
            try:
                decoded = base64.b64decode(
                    b64 + ("=" * pad), validate=True
                ).decode("utf-16-be")
                out.append(decoded)
            except Exception:
                out.append(raw[i : end + 1])
        i = end + 1
    return "".join(out)


def _unescape_imap_quoted(value: str) -> str:
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        inner = value[1:-1]
        return inner.replace('\\"', '"').replace("\\\\", "\\")
    return value


def quote_mailbox(name: str) -> str:
    """Encode a mailbox name in modified UTF-7 and quote it for IMAP commands."""
    if "\r" in name or "\n" in name:
        raise ValueError("Mailbox name must not contain CR or LF characters.")
    encoded = encode_imap_utf7(name)
    escaped = encoded.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


_LIST_LITERAL_PREFIX_RE = re.compile(
    r'^\((?P<attrs>[^)]*)\)\s+(?P<delim>"(?:\\.|[^"\\])*"|NIL)\s+\{\d+\}$'
)


def parse_list_line(
    line: Union[bytes, str, Tuple[bytes, bytes]]
) -> Optional[FolderInfo]:
    if isinstance(line, tuple):
        if len(line) < 2:
            return None
        meta_raw, name_raw = line[0], line[1]
        meta_text = (
            meta_raw.decode("ascii", errors="replace").strip()
            if isinstance(meta_raw, bytes)
            else str(meta_raw).strip()
        )
        match = _LIST_LITERAL_PREFIX_RE.match(meta_text)
        if not match:
            return None
        attrs_raw = match.group("attrs").strip()
        delim_raw = match.group("delim")
        raw_name = (
            name_raw.decode("ascii", errors="replace")
            if isinstance(name_raw, bytes)
            else str(name_raw)
        )
    else:
        if isinstance(line, bytes):
            text = line.decode("ascii", errors="replace").strip()
        else:
            text = line.strip()
        if not text:
            return None
        match = _LIST_LINE_RE.match(text)
        if not match:
            return None
        attrs_raw = match.group("attrs").strip()
        delim_raw = match.group("delim")
        raw_name = _unescape_imap_quoted(match.group("name").strip())

    attributes = attrs_raw.split() if attrs_raw else []
    delimiter = "" if delim_raw.upper() == "NIL" else _unescape_imap_quoted(delim_raw)
    decoded_name = decode_imap_utf7(raw_name)

    attrs_lower = {a.lower() for a in attributes}
    selectable = "\\noselect" not in attrs_lower
    role: Optional[str] = None
    for attr_key, mapped_role in _ROLE_BY_ATTR.items():
        if attr_key in attrs_lower:
            role = mapped_role
            break
    if role is None and decoded_name.lower() == "inbox":
        role = "inbox"

    return FolderInfo(
        name=decoded_name,
        raw_name=raw_name,
        delimiter=delimiter or "/",
        attributes=attributes,
        role=role,
        selectable=selectable,
    )


def discover_special_folders(folders: Iterable[FolderInfo]) -> Dict[str, str]:
    folder_list = list(folders)
    special: Dict[str, str] = {}

    for folder in folder_list:
        if folder.selectable and folder.role and folder.role not in special:
            special[folder.role] = folder.name

    for role, candidates in _FALLBACK_NAMES_BY_ROLE.items():
        if role in special:
            continue
        for folder in folder_list:
            if not folder.selectable:
                continue
            if folder.name.lower() in candidates:
                special[role] = folder.name
                break

    return special


def resolve_folder_name(
    requested: str,
    folders: Iterable[FolderInfo],
    special_map: Dict[str, str],
) -> str:
    cleaned = (requested or "").strip()
    if not cleaned:
        return special_map.get("inbox", "INBOX")

    folder_list = list(folders)
    # Exact match first
    for folder in folder_list:
        if folder.name == cleaned:
            return folder.name

    lowered = cleaned.lower()
    role = _ALIAS_TO_ROLE.get(lowered)
    if role and role in special_map:
        return special_map[role]

    # Case-insensitive fallback match against existing folders
    for folder in folder_list:
        if folder.name.lower() == lowered:
            return folder.name

    return cleaned


def decode_mime_header(value: Optional[str]) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(str(value)))).strip()
    except Exception:
        return str(value).strip()


class _HTMLTextExtractor(HTMLParser):
    _BLOCK_TAGS = {
        "p",
        "div",
        "br",
        "li",
        "tr",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "blockquote",
        "hr",
    }
    _CELL_TAGS = {"td", "th"}
    _SKIP_TAGS = {"script", "style", "head", "noscript"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        lowered = tag.lower()
        if lowered in self._SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0:
            if lowered in self._BLOCK_TAGS:
                self._parts.append("\n")
            elif lowered in self._CELL_TAGS:
                self._parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0:
            if lowered in self._BLOCK_TAGS:
                self._parts.append("\n")
            elif lowered in self._CELL_TAGS:
                self._parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
        collapsed: List[str] = []
        blank = False
        for line in lines:
            if not line:
                if not blank and collapsed:
                    collapsed.append("")
                blank = True
            else:
                collapsed.append(line)
                blank = False
        return "\n".join(collapsed).strip()


def html_to_text(html_content: str) -> str:
    parser = _HTMLTextExtractor()
    parser.feed(html_content or "")
    parser.close()
    return parser.get_text()


def _decode_part_text(part) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        raw = part.get_payload()
        return raw if isinstance(raw, str) else ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def parse_email_message(
    raw_bytes: bytes,
    include_html: bool = False,
    max_body_chars: int = 20000,
) -> dict:
    msg = BytesParser(policy=policy.default).parsebytes(raw_bytes)

    plain_parts: List[str] = []
    html_parts: List[str] = []
    attachments: List[dict] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            disposition = (part.get_content_disposition() or "").lower()
            filename = part.get_filename()
            content_type = (part.get_content_type() or "").lower()
            if disposition == "attachment" or filename:
                payload = part.get_payload(decode=True) or b""
                attachments.append(
                    {
                        "filename": decode_mime_header(filename) if filename else "(unnamed)",
                        "content_type": content_type,
                        "size": len(payload),
                    }
                )
                continue
            if content_type == "text/plain":
                plain_parts.append(_decode_part_text(part))
            elif content_type == "text/html":
                html_parts.append(_decode_part_text(part))
    else:
        content_type = (msg.get_content_type() or "").lower()
        if content_type == "text/html":
            html_parts.append(_decode_part_text(msg))
        else:
            plain_parts.append(_decode_part_text(msg))

    plain_combined = "\n".join(plain_parts).strip()
    html_combined = "\n".join(html_parts).strip()
    if plain_combined:
        body_text = plain_combined
    elif html_combined:
        body_text = html_to_text(html_combined)
    else:
        body_text = ""

    body_truncated = False
    if max_body_chars > 0 and len(body_text) > max_body_chars:
        total_body_len = len(body_text)
        body_text = (
            body_text[:max_body_chars]
            + f"\n...[truncated, {total_body_len} chars total]"
        )
        body_truncated = True

    delivered_to_values = [
        decode_mime_header(v) for v in msg.get_all("Delivered-To", []) if v
    ]

    result = {
        "from": decode_mime_header(msg.get("From")),
        "to": decode_mime_header(msg.get("To")),
        "cc": decode_mime_header(msg.get("Cc")),
        "bcc": decode_mime_header(msg.get("Bcc")),
        "reply_to": decode_mime_header(msg.get("Reply-To")),
        "delivered_to": ", ".join(delivered_to_values),
        "date": decode_mime_header(msg.get("Date")),
        "subject": decode_mime_header(msg.get("Subject")),
        "message_id": (msg.get("Message-ID") or "").strip(),
        "in_reply_to": (msg.get("In-Reply-To") or "").strip(),
        "references": (msg.get("References") or "").strip(),
        "body_text": body_text,
        "body_truncated": body_truncated,
        "attachments": attachments,
    }
    if include_html:
        if max_body_chars > 0 and len(html_combined) > max_body_chars:
            total_html_len = len(html_combined)
            result["body_html"] = (
                html_combined[:max_body_chars]
                + f"\n...[truncated, {total_html_len} chars total]"
            )
            result["html_truncated"] = True
        else:
            result["body_html"] = html_combined
            result["html_truncated"] = False
    return result


def _address_matches_pattern(address: str, pattern: str) -> bool:
    addr = address.strip().lower()
    pat = pattern.strip().lower()
    if not addr or not pat or "@" not in addr:
        return False
    if pat.startswith("@"):
        return addr.endswith(pat)
    return addr == pat


def resolve_reply_from_address(
    headers: Dict[str, str],
    login_email: str,
    default_from: str,
    from_aliases: Iterable[str],
    explicit_from: Optional[str] = None,
) -> str:
    if explicit_from and explicit_from.strip():
        return explicit_from.strip()

    aliases = [a.strip() for a in from_aliases if a and a.strip()]
    preferred_patterns: List[str] = []
    if default_from and default_from.strip():
        preferred_patterns.append(default_from.strip())
    preferred_patterns.extend(aliases)

    all_patterns = list(preferred_patterns)
    if login_email and login_email.strip():
        all_patterns.append(login_email.strip())

    # Inspect To, Cc, then Delivered-To so custom domain addressed in To/Cc beats
    # iCloud's primary login email in Delivered-To.
    candidates: List[str] = []
    for key in ("to", "cc", "delivered_to"):
        raw = headers.get(key) or ""
        for _, addr in getaddresses([raw]):
            cleaned = addr.strip()
            if cleaned and cleaned.lower() not in {c.lower() for c in candidates}:
                candidates.append(cleaned)

    for candidate in candidates:
        if any(_address_matches_pattern(candidate, pat) for pat in preferred_patterns):
            return candidate

    for candidate in candidates:
        if any(_address_matches_pattern(candidate, pat) for pat in all_patterns):
            return candidate

    return (default_from or login_email).strip()


def build_mime_message(
    from_addr: str,
    to: List[str],
    subject: str,
    body_text: Optional[str] = None,
    body_html: Optional[str] = None,
    cc: Optional[List[str]] = None,
    bcc: Optional[List[str]] = None,
    in_reply_to: Optional[str] = None,
    references: Optional[str] = None,
    attachments: Optional[List[str]] = None,
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = from_addr
    if to:
        msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:
        msg["Bcc"] = ", ".join(bcc)
    msg["Subject"] = subject or ""
    msg["Date"] = formatdate(localtime=True)
    _, parsed_from_email = parseaddr(from_addr or "")
    domain = (
        parsed_from_email.split("@", 1)[1].strip()
        if "@" in parsed_from_email
        else None
    )
    msg["Message-ID"] = make_msgid(domain=domain)
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references

    text_content = body_text if body_text is not None else ""
    if body_html and text_content:
        msg.set_content(text_content)
        msg.add_alternative(body_html, subtype="html")
    elif body_html:
        msg.set_content(html_to_text(body_html))
        msg.add_alternative(body_html, subtype="html")
    else:
        msg.set_content(text_content)

    for raw_path in attachments or []:
        path = Path(raw_path).expanduser()
        if not path.is_file():
            raise FileNotFoundError(f"Attachment file not found: {path}")
        ctype, _ = mimetypes.guess_type(str(path))
        if ctype and "/" in ctype:
            maintype, subtype = ctype.split("/", 1)
        else:
            maintype, subtype = "application", "octet-stream"
        msg.add_attachment(
            path.read_bytes(),
            maintype=maintype,
            subtype=subtype,
            filename=path.name,
        )

    return msg
