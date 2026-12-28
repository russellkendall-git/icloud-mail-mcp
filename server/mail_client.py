from __future__ import annotations

import copy
import datetime as dt
import imaplib
import re
import smtplib
import ssl
import time
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple, Union

from server.config import MailConfig, redact_secret
from server.imap_utils import (
    FolderInfo,
    build_mime_message,
    decode_mime_header,
    discover_special_folders,
    parse_email_message,
    parse_list_line,
    quote_mailbox,
    resolve_folder_name,
    resolve_reply_from_address,
)

_IMAP_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)

_UID_RE = re.compile(rb"\bUID\s+(\d+)\b", re.IGNORECASE)
_FLAGS_RE = re.compile(rb"\bFLAGS\s+\(([^)]*)\)", re.IGNORECASE)
_SIZE_RE = re.compile(rb"\bRFC822\.SIZE\s+(\d+)\b", re.IGNORECASE)
_INTERNALDATE_RE = re.compile(rb'\bINTERNALDATE\s+"([^"]+)"', re.IGNORECASE)
_STATUS_MESSAGES_RE = re.compile(rb"\bMESSAGES\s+(\d+)\b", re.IGNORECASE)
_STATUS_UNSEEN_RE = re.compile(rb"\bUNSEEN\s+(\d+)\b", re.IGNORECASE)
_APPENDUID_RE = re.compile(rb"APPENDUID\s+\d+\s+(\d+)", re.IGNORECASE)

_FOLDER_PRIORITY = {
    "inbox": 0,
    "archive": 1,
    "sent": 2,
    "drafts": 3,
    None: 4,
    "trash": 5,
    "junk": 6,
}


def _default_imap_factory(config: MailConfig) -> imaplib.IMAP4_SSL:
    ctx = ssl.create_default_context()
    return imaplib.IMAP4_SSL(
        config.imap_host,
        config.imap_port,
        ssl_context=ctx,
        timeout=30,
    )


def _default_smtp_factory(config: MailConfig) -> smtplib.SMTP:
    return smtplib.SMTP(config.smtp_host, config.smtp_port, timeout=30)


def _format_imap_date(iso_date: str) -> str:
    try:
        parsed = dt.datetime.strptime(iso_date.strip(), "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(
            f"Invalid date '{iso_date}'. Expected YYYY-MM-DD format."
        ) from exc
    return f"{parsed.day:02d}-{_IMAP_MONTHS[parsed.month - 1]}-{parsed.year}"


def _escape_imap_string(value: str) -> str:
    if "\r" in value or "\n" in value:
        raise ValueError("Search term must not contain CR or LF characters.")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _chunked(items: Sequence[int], size: int = 100) -> Iterator[Sequence[int]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _normalize_uids(uids: Iterable[int]) -> List[int]:
    out: List[int] = []
    seen = set()
    for raw in uids:
        uid = int(raw)
        if uid <= 0:
            raise ValueError(f"Invalid UID: {raw}")
        if uid not in seen:
            seen.add(uid)
            out.append(uid)
    if not out:
        raise ValueError("At least one message UID is required.")
    return out


def _parse_flags_list(flags_bytes: bytes) -> List[str]:
    tokens = flags_bytes.decode("ascii", errors="replace").split()
    mapping = {
        "\\seen": "seen",
        "\\flagged": "flagged",
        "\\answered": "answered",
        "\\draft": "draft",
        "\\deleted": "deleted",
    }
    return [mapping.get(tok.lower(), tok) for tok in tokens]


def _parse_sort_timestamp(date_str: str, internaldate_str: str) -> float:
    for candidate in (date_str, internaldate_str):
        if not candidate:
            continue
        try:
            parsed = parsedate_to_datetime(candidate)
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=dt.timezone.utc)
                return parsed.timestamp()
        except Exception:
            pass
    return 0.0


def _extract_addresses(header_val: str) -> List[str]:
    return [addr.strip() for _, addr in getaddresses([header_val or ""]) if addr.strip()]


class ICloudMailClient:
    def __init__(
        self,
        config: MailConfig,
        imap_factory: Optional[Callable[[MailConfig], object]] = None,
        smtp_factory: Optional[Callable[[MailConfig], object]] = None,
    ) -> None:
        self.config = config
        self._imap_factory = imap_factory or _default_imap_factory
        self._smtp_factory = smtp_factory or _default_smtp_factory

    def _safe_error(self, prefix: str, exc: Exception) -> RuntimeError:
        cleaned = redact_secret(str(exc), self.config.app_password)
        return RuntimeError(f"{prefix}: {cleaned}")

    @contextmanager
    def _imap_session(self):
        conn = None
        try:
            conn = self._imap_factory(self.config)
            typ, data = conn.login(self.config.username, self.config.app_password)
            if typ != "OK":
                raise RuntimeError(f"IMAP login failed: {data}")
            self._refresh_capabilities(conn)
            yield conn
        except (ValueError, FileNotFoundError):
            raise
        except Exception as exc:
            raise self._safe_error("IMAP error", exc) from None
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    def _refresh_capabilities(self, imap) -> None:
        if not hasattr(imap, "capability"):
            return
        try:
            typ, data = imap.capability()
            if typ == "OK" and data:
                tokens = set()
                for item in data:
                    if not item:
                        continue
                    text = (
                        item.decode("ascii", errors="ignore")
                        if isinstance(item, bytes)
                        else str(item)
                    )
                    tokens.update(tok.upper() for tok in text.split() if tok)
                if tokens:
                    existing = {
                        str(c).upper() for c in (getattr(imap, "capabilities", ()) or ())
                    }
                    imap.capabilities = tuple(sorted(existing | tokens))
        except Exception:
            pass

    @contextmanager
    def _smtp_session(self):
        conn = None
        try:
            conn = self._smtp_factory(self.config)
            conn.ehlo()
            ctx = ssl.create_default_context()
            conn.starttls(context=ctx)
            conn.ehlo()
            conn.login(self.config.username, self.config.app_password)
            yield conn
        except (ValueError, FileNotFoundError):
            raise
        except Exception as exc:
            raise self._safe_error("SMTP error", exc) from None
        finally:
            if conn is not None:
                try:
                    conn.quit()
                except Exception:
                    pass

    def _get_folders(self, imap) -> Tuple[List[FolderInfo], Dict[str, str]]:
        typ, data = imap.list()
        if typ != "OK":
            raise RuntimeError(f"Failed to list folders: {data}")
        folders: List[FolderInfo] = []
        for item in data or []:
            if not item:
                continue
            parsed = parse_list_line(item)
            if parsed is not None:
                folders.append(parsed)
        special = discover_special_folders(folders)
        return folders, special

    def _capabilities(self, imap) -> set:
        caps = getattr(imap, "capabilities", ()) or ()
        return {str(c).upper() for c in caps}

    def _select_folder(self, imap, folder_name: str, readonly: bool = True) -> int:
        typ, data = imap.select(quote_mailbox(folder_name), readonly=readonly)
        if typ != "OK":
            raise RuntimeError(f"Failed to select folder '{folder_name}': {data}")
        try:
            return int(data[0].decode("ascii")) if data and data[0] else 0
        except Exception:
            return 0

    def _uid_expunge(self, imap, uids: Sequence[int]) -> None:
        caps = self._capabilities(imap)
        if "UIDPLUS" in caps:
            for chunk in _chunked(list(uids)):
                uid_set = ",".join(str(u) for u in chunk)
                typ, data = imap.uid("EXPUNGE", uid_set)
                if typ == "OK":
                    continue
                # Fall back to standard EXPUNGE if server rejected UID EXPUNGE
                imap.expunge()
                return
        else:
            imap.expunge()

    def _move_uids_in_session(
        self, imap, source_folder: str, uids: List[int], destination_folder: str
    ) -> None:
        self._select_folder(imap, source_folder, readonly=False)
        dest_quoted = quote_mailbox(destination_folder)
        caps = self._capabilities(imap)
        use_move = "MOVE" in caps

        for chunk in _chunked(uids):
            uid_set = ",".join(str(u) for u in chunk)
            if use_move:
                typ, data = imap.uid("MOVE", uid_set, dest_quoted)
                if typ == "OK":
                    continue
                # Fallback if server rejects MOVE dynamically
                use_move = False

            typ_copy, data_copy = imap.uid("COPY", uid_set, dest_quoted)
            if typ_copy != "OK":
                raise RuntimeError(
                    f"Failed to copy UIDs {uid_set} to '{destination_folder}': {data_copy}"
                )
            typ_del, data_del = imap.uid("STORE", uid_set, "+FLAGS.SILENT", "(\\Deleted)")
            if typ_del != "OK":
                raise RuntimeError(f"Failed to mark UIDs {uid_set} deleted: {data_del}")
            self._uid_expunge(imap, chunk)

    def _fetch_summaries(
        self, imap, folder_name: str, uids: Sequence[int]
    ) -> List[dict]:
        if not uids:
            return []
        summaries: List[dict] = []
        fetch_spec = (
            "(UID FLAGS RFC822.SIZE INTERNALDATE "
            "BODY.PEEK[HEADER.FIELDS (FROM TO CC DATE SUBJECT MESSAGE-ID)])"
        )
        for chunk in _chunked(list(uids), size=50):
            uid_set = ",".join(str(u) for u in chunk)
            typ, data = imap.uid("FETCH", uid_set, fetch_spec)
            if typ != "OK":
                continue
            items = data or []
            i = 0
            while i < len(items):
                entry = items[i]
                if not isinstance(entry, tuple) or len(entry) < 2:
                    i += 1
                    continue
                meta_bytes = entry[0] if isinstance(entry[0], bytes) else b""
                header_bytes = entry[1] if isinstance(entry[1], bytes) else b""
                # Check trailing bytes item for flags placed after literal
                if i + 1 < len(items) and isinstance(items[i + 1], bytes):
                    meta_bytes = meta_bytes + b" " + items[i + 1]
                    i += 2
                else:
                    i += 1

                uid_m = _UID_RE.search(meta_bytes)
                if not uid_m:
                    continue
                uid_val = int(uid_m.group(1))
                flags_m = _FLAGS_RE.search(meta_bytes)
                size_m = _SIZE_RE.search(meta_bytes)
                idate_m = _INTERNALDATE_RE.search(meta_bytes)

                msg = BytesParser(policy=policy.default).parsebytes(header_bytes)
                date_str = decode_mime_header(msg.get("Date"))
                internal_date = (
                    idate_m.group(1).decode("ascii", errors="replace") if idate_m else ""
                )

                summaries.append(
                    {
                        "folder": folder_name,
                        "uid": uid_val,
                        "message_id": (msg.get("Message-ID") or "").strip(),
                        "date": date_str or internal_date,
                        "from": decode_mime_header(msg.get("From")),
                        "to": decode_mime_header(msg.get("To")),
                        "cc": decode_mime_header(msg.get("Cc")),
                        "subject": decode_mime_header(msg.get("Subject")),
                        "flags": _parse_flags_list(flags_m.group(1)) if flags_m else [],
                        "size": int(size_m.group(1)) if size_m else 0,
                        "_sort_ts": _parse_sort_timestamp(date_str, internal_date),
                    }
                )
        return summaries

    def _parse_append_uid(self, imap, data) -> Optional[int]:
        for item in data or []:
            raw = item if isinstance(item, bytes) else str(item).encode("ascii", errors="ignore")
            m = _APPENDUID_RE.search(raw)
            if m:
                return int(m.group(1))
        if hasattr(imap, "response"):
            try:
                _, resp = imap.response("APPENDUID")
                for item in resp or []:
                    if not item:
                        continue
                    parts = item.decode("ascii", errors="ignore").split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        return int(parts[1])
            except Exception:
                pass
        return None

    def _fetch_raw_message(
        self, imap, folder_name: str, uid: int, mark_read: bool = False
    ) -> Tuple[bytes, List[str]]:
        self._select_folder(imap, folder_name, readonly=not mark_read)
        body_item = "BODY[]" if mark_read else "BODY.PEEK[]"
        typ, data = imap.uid("FETCH", str(uid), f"(UID FLAGS {body_item})")
        if typ != "OK" or not data:
            raise RuntimeError(f"Message UID {uid} not found in '{folder_name}'.")
        raw_bytes = b""
        meta_bytes = b""
        for entry in data:
            if isinstance(entry, tuple) and len(entry) >= 2:
                meta_bytes += entry[0] if isinstance(entry[0], bytes) else b""
                raw_bytes = entry[1] if isinstance(entry[1], bytes) else b""
            elif isinstance(entry, bytes):
                meta_bytes += b" " + entry
        if not raw_bytes:
            raise RuntimeError(f"Message UID {uid} not found in '{folder_name}'.")
        flags_m = _FLAGS_RE.search(meta_bytes)
        flags = _parse_flags_list(flags_m.group(1)) if flags_m else []
        return raw_bytes, flags

    # ---- Public 14 MCP operations ----

    def status(self) -> dict:
        with self._imap_session() as imap:
            folders, special = self._get_folders(imap)
        with self._smtp_session():
            smtp_ok = True
        return {
            "ok": True,
            "username": self.config.username,
            "credential_source": self.config.source,
            "imap_host": f"{self.config.imap_host}:{self.config.imap_port}",
            "smtp_host": f"{self.config.smtp_host}:{self.config.smtp_port}",
            "smtp_ok": smtp_ok,
            "default_from": self.config.default_from,
            "from_aliases": list(self.config.from_aliases),
            "folder_count": len(folders),
            "special_folders": special,
        }

    def list_folders(self, include_counts: bool = True) -> dict:
        with self._imap_session() as imap:
            folders, special = self._get_folders(imap)
            items = []
            for folder in folders:
                entry = {
                    "name": folder.name,
                    "role": folder.role,
                    "selectable": folder.selectable,
                    "delimiter": folder.delimiter,
                }
                if include_counts and folder.selectable:
                    typ, st_data = imap.status(
                        quote_mailbox(folder.name), "(MESSAGES UNSEEN)"
                    )
                    if typ == "OK" and st_data:
                        joined = b" ".join(
                            d if isinstance(d, bytes) else str(d).encode("ascii", errors="ignore")
                            for d in st_data
                            if d
                        )
                        m_tot = _STATUS_MESSAGES_RE.search(joined)
                        m_unseen = _STATUS_UNSEEN_RE.search(joined)
                        entry["total"] = int(m_tot.group(1)) if m_tot else 0
                        entry["unread"] = int(m_unseen.group(1)) if m_unseen else 0
                items.append(entry)
        return {"folders": items, "special_folders": special}

    def create_folder(self, folder: str) -> dict:
        cleaned = (folder or "").strip()
        if not cleaned:
            raise ValueError("Folder name is required.")
        with self._imap_session() as imap:
            typ, data = imap.create(quote_mailbox(cleaned))
            if typ != "OK":
                raise RuntimeError(f"Failed to create folder '{cleaned}': {data}")
        return {"created": True, "folder": cleaned}

    def move_folder(self, source_folder: str, destination_folder: str) -> dict:
        src_req = (source_folder or "").strip()
        dst_req = (destination_folder or "").strip()
        if not src_req or not dst_req:
            raise ValueError("Both source_folder and destination_folder are required.")
        with self._imap_session() as imap:
            folders, special = self._get_folders(imap)
            src = resolve_folder_name(src_req, folders, special)
            if src.upper() == "INBOX" or src in special.values():
                raise ValueError(
                    f"Refusing to rename or move special system folder '{src}'."
                )
            typ, data = imap.rename(quote_mailbox(src), quote_mailbox(dst_req))
            if typ != "OK":
                raise RuntimeError(
                    f"Failed to move/rename folder '{src}' to '{dst_req}': {data}"
                )
        return {"moved": True, "source_folder": src, "destination_folder": dst_req}

    def delete_folder(
        self,
        folder: str,
        move_messages_to: Optional[str] = None,
        force: bool = False,
    ) -> dict:
        target_req = (folder or "").strip()
        if not target_req:
            raise ValueError("Folder name is required.")
        with self._imap_session() as imap:
            folders, special = self._get_folders(imap)
            target = resolve_folder_name(target_req, folders, special)
            if target.upper() == "INBOX" or target in special.values():
                raise ValueError(f"Refusing to delete special system folder '{target}'.")

            moved_count = 0
            count = self._select_folder(imap, target, readonly=False)
            if count > 0:
                if move_messages_to:
                    dest = resolve_folder_name(move_messages_to, folders, special)
                    if dest == target:
                        raise ValueError("move_messages_to must differ from the folder being deleted.")
                    typ_s, data_s = imap.uid("SEARCH", None, "ALL")
                    if typ_s != "OK":
                        raise RuntimeError(
                            f"Failed to search messages in '{target}' before deletion: {data_s}"
                        )
                    uids = (
                        [int(u) for u in data_s[0].split() if u.isdigit()]
                        if data_s and data_s[0]
                        else []
                    )
                    if uids:
                        self._move_uids_in_session(imap, target, uids, dest)
                        moved_count = len(uids)
                elif not force:
                    raise ValueError(
                        f"Folder '{target}' contains {count} message(s). "
                        "Provide move_messages_to to preserve them, or set force=true to delete anyway."
                    )

            # Deselect target before DELETE (some servers reject deleting the selected mailbox)
            try:
                imap.select(quote_mailbox(special.get("inbox", "INBOX")), readonly=True)
            except Exception:
                pass
            typ, data = imap.delete(quote_mailbox(target))
            if typ != "OK":
                raise RuntimeError(f"Failed to delete folder '{target}': {data}")

        return {
            "deleted": True,
            "folder": target,
            "moved_messages": moved_count,
        }

    def list_messages(
        self,
        folder: str = "INBOX",
        limit: int = 25,
        offset: int = 0,
        unread_only: bool = False,
        flagged_only: bool = False,
    ) -> dict:
        limit = max(1, min(int(limit), 100))
        offset = max(0, int(offset))
        with self._imap_session() as imap:
            folders, special = self._get_folders(imap)
            resolved = resolve_folder_name(folder, folders, special)
            self._select_folder(imap, resolved, readonly=True)

            criteria: List[str] = []
            if unread_only:
                criteria.append("UNSEEN")
            if flagged_only:
                criteria.append("FLAGGED")
            if not criteria:
                criteria.append("ALL")

            typ, data = imap.uid("SEARCH", None, *criteria)
            if typ != "OK":
                raise RuntimeError(f"Failed to list messages in '{resolved}': {data}")
            all_uids = (
                [int(u) for u in data[0].split() if u.isdigit()]
                if data and data[0]
                else []
            )
            all_uids.sort(reverse=True)  # newest UIDs first
            total_matching = len(all_uids)
            page_uids = all_uids[offset : offset + limit]
            summaries = self._fetch_summaries(imap, resolved, page_uids)
            summaries.sort(key=lambda m: (m["_sort_ts"], m["uid"]), reverse=True)
            for m in summaries:
                m.pop("_sort_ts", None)

        return {
            "folder": resolved,
            "total": total_matching,
            "offset": offset,
            "limit": limit,
            "messages": summaries,
        }

    def _run_uid_search(
        self,
        imap,
        ascii_criteria: List[str],
        unicode_terms: List[Tuple[str, str]],
    ) -> List[int]:
        if not unicode_terms:
            search_args = ascii_criteria or ["ALL"]
            typ, data = imap.uid("SEARCH", None, *search_args)
            if typ != "OK" or not data or not data[0]:
                return []
            return [int(u) for u in data[0].split() if u.isdigit()]

        # RFC 3501 UTF-8 literal search: one literal term per UID SEARCH CHARSET UTF-8,
        # intersecting UID sets when multiple non-ASCII terms are supplied.
        matched_set: Optional[set] = None
        for idx, (key, value) in enumerate(unicode_terms):
            prefix = list(ascii_criteria) if idx == 0 else []
            try:
                imap.literal = value.encode("utf-8")
                typ, data = imap.uid("SEARCH", "CHARSET", "UTF-8", *prefix, key)
            finally:
                imap.literal = None
            if typ != "OK":
                raise RuntimeError(
                    f"IMAP server rejected UTF-8 search for {key}: {data}"
                )
            uids = (
                {int(u) for u in data[0].split() if u.isdigit()}
                if data and data[0]
                else set()
            )
            matched_set = uids if matched_set is None else (matched_set & uids)
            if not matched_set:
                return []
        return sorted(matched_set or set())

    def search_messages(
        self,
        folder: Union[str, List[str]] = "ALL",
        query: Optional[str] = None,
        from_addr: Optional[str] = None,
        to_addr: Optional[str] = None,
        subject: Optional[str] = None,
        since: Optional[str] = None,
        before: Optional[str] = None,
        unread_only: bool = False,
        flagged_only: bool = False,
        limit: int = 25,
    ) -> dict:
        limit = max(1, min(int(limit), 100))
        ascii_criteria: List[str] = []
        unicode_terms: List[Tuple[str, str]] = []

        for key, value in (
            ("TEXT", query),
            ("FROM", from_addr),
            ("TO", to_addr),
            ("SUBJECT", subject),
        ):
            if not value:
                continue
            if "\r" in value or "\n" in value:
                raise ValueError("Search term must not contain CR or LF characters.")
            if value.isascii():
                ascii_criteria.extend([key, _escape_imap_string(value)])
            else:
                unicode_terms.append((key, value))

        if since:
            ascii_criteria.extend(["SINCE", _format_imap_date(since)])
        if before:
            ascii_criteria.extend(["BEFORE", _format_imap_date(before)])
        if unread_only:
            ascii_criteria.append("UNSEEN")
        if flagged_only:
            ascii_criteria.append("FLAGGED")

        with self._imap_session() as imap:
            folders, special = self._get_folders(imap)
            if isinstance(folder, list):
                target_folders = [
                    resolve_folder_name(f, folders, special) for f in folder if str(f).strip()
                ]
            elif str(folder or "ALL").strip().upper() == "ALL":
                selectable = [f for f in folders if f.selectable]
                selectable.sort(
                    key=lambda f: (_FOLDER_PRIORITY.get(f.role, 4), f.name.lower())
                )
                target_folders = [f.name for f in selectable]
            else:
                target_folders = [resolve_folder_name(str(folder), folders, special)]

            searched_folders: List[str] = []
            skipped_folders: List[dict] = []
            collected: List[dict] = []

            for fname in target_folders:
                try:
                    count = self._select_folder(imap, fname, readonly=True)
                except Exception as exc:
                    skipped_folders.append(
                        {
                            "folder": fname,
                            "reason": redact_secret(str(exc), self.config.app_password),
                        }
                    )
                    continue
                searched_folders.append(fname)
                if count == 0:
                    continue

                matched_uids = self._run_uid_search(imap, ascii_criteria, unicode_terms)
                if not matched_uids:
                    continue
                # Take newest up to `limit` per folder before merging globally
                matched_uids.sort(reverse=True)
                page_uids = matched_uids[:limit]
                collected.extend(self._fetch_summaries(imap, fname, page_uids))

            collected.sort(key=lambda m: (m["_sort_ts"], m["uid"]), reverse=True)
            total_found = len(collected)
            top = collected[:limit]
            for m in top:
                m.pop("_sort_ts", None)

        return {
            "searched_folders": searched_folders,
            "skipped_folders": skipped_folders,
            "total_returned": len(top),
            "total_matched_capped": total_found,
            "messages": top,
        }

    def get_message(
        self,
        folder: str,
        uid: int,
        include_html: bool = False,
        max_body_chars: int = 20000,
        mark_read: bool = False,
    ) -> dict:
        uid_int = int(uid)
        with self._imap_session() as imap:
            folders, special = self._get_folders(imap)
            resolved = resolve_folder_name(folder, folders, special)
            raw_bytes, flags = self._fetch_raw_message(
                imap, resolved, uid_int, mark_read=mark_read
            )
        parsed = parse_email_message(
            raw_bytes, include_html=include_html, max_body_chars=max_body_chars
        )
        parsed["folder"] = resolved
        parsed["uid"] = uid_int
        parsed["flags"] = flags
        return parsed

    def move_messages(
        self,
        source_folder: str,
        uids: List[int],
        destination_folder: str,
    ) -> dict:
        uid_list = _normalize_uids(uids)
        with self._imap_session() as imap:
            folders, special = self._get_folders(imap)
            src = resolve_folder_name(source_folder, folders, special)
            dst = resolve_folder_name(destination_folder, folders, special)
            if src == dst:
                return {
                    "source_folder": src,
                    "destination_folder": dst,
                    "moved_count": 0,
                    "uids": uid_list,
                    "note": "Source and destination folders are the same.",
                }
            self._move_uids_in_session(imap, src, uid_list, dst)
        return {
            "source_folder": src,
            "destination_folder": dst,
            "moved_count": len(uid_list),
            "uids": uid_list,
        }

    def delete_messages(
        self,
        folder: str,
        uids: List[int],
        permanent: bool = False,
    ) -> dict:
        uid_list = _normalize_uids(uids)
        with self._imap_session() as imap:
            folders, special = self._get_folders(imap)
            src = resolve_folder_name(folder, folders, special)
            trash = special.get("trash", "Deleted Messages")

            if not permanent:
                if src == trash:
                    return {
                        "action": "already_in_trash",
                        "folder": src,
                        "uids": uid_list,
                        "note": "Messages are already in Trash. Pass permanent=true to permanently erase them.",
                    }
                self._move_uids_in_session(imap, src, uid_list, trash)
                return {
                    "action": "moved_to_trash",
                    "source_folder": src,
                    "trash_folder": trash,
                    "deleted_count": len(uid_list),
                    "uids": uid_list,
                }

            self._select_folder(imap, src, readonly=False)
            for chunk in _chunked(uid_list):
                uid_set = ",".join(str(u) for u in chunk)
                typ, data = imap.uid("STORE", uid_set, "+FLAGS.SILENT", "(\\Deleted)")
                if typ != "OK":
                    raise RuntimeError(f"Failed to mark UIDs {uid_set} deleted: {data}")
                self._uid_expunge(imap, chunk)

        return {
            "action": "permanently_deleted",
            "folder": src,
            "deleted_count": len(uid_list),
            "uids": uid_list,
        }

    def update_flags(
        self,
        folder: str,
        uids: List[int],
        seen: Optional[bool] = None,
        flagged: Optional[bool] = None,
    ) -> dict:
        uid_list = _normalize_uids(uids)
        if seen is None and flagged is None:
            raise ValueError("Provide at least one of 'seen' or 'flagged'.")

        add_flags: List[str] = []
        rem_flags: List[str] = []
        if seen is True:
            add_flags.append("\\Seen")
        elif seen is False:
            rem_flags.append("\\Seen")
        if flagged is True:
            add_flags.append("\\Flagged")
        elif flagged is False:
            rem_flags.append("\\Flagged")

        with self._imap_session() as imap:
            folders, special = self._get_folders(imap)
            resolved = resolve_folder_name(folder, folders, special)
            self._select_folder(imap, resolved, readonly=False)
            for chunk in _chunked(uid_list):
                uid_set = ",".join(str(u) for u in chunk)
                if add_flags:
                    typ, data = imap.uid(
                        "STORE", uid_set, "+FLAGS.SILENT", f"({' '.join(add_flags)})"
                    )
                    if typ != "OK":
                        raise RuntimeError(f"Failed to add flags: {data}")
                if rem_flags:
                    typ, data = imap.uid(
                        "STORE", uid_set, "-FLAGS.SILENT", f"({' '.join(rem_flags)})"
                    )
                    if typ != "OK":
                        raise RuntimeError(f"Failed to remove flags: {data}")

        return {
            "folder": resolved,
            "updated_count": len(uid_list),
            "uids": uid_list,
            "added_flags": add_flags,
            "removed_flags": rem_flags,
        }

    def empty_trash(
        self,
        folder: str = "trash",
        older_than_days: Optional[int] = None,
    ) -> dict:
        role_req = (folder or "trash").strip().lower()
        if role_req not in ("trash", "deleted", "deleted messages", "junk", "spam"):
            raise ValueError(
                "empty_trash only operates on Trash or Junk folders. "
                "Use delete_messages(..., permanent=true) for specific messages in other folders."
            )
        with self._imap_session() as imap:
            folders, special = self._get_folders(imap)
            resolved = resolve_folder_name(role_req, folders, special)
            self._select_folder(imap, resolved, readonly=False)

            if older_than_days is not None:
                days = int(older_than_days)
                if days < 0:
                    raise ValueError("older_than_days must be >= 0.")
                cutoff = dt.date.today() - dt.timedelta(days=days)
                criteria = ["BEFORE", _format_imap_date(cutoff.isoformat())]
            else:
                criteria = ["ALL"]

            typ, data = imap.uid("SEARCH", None, *criteria)
            if typ != "OK":
                raise RuntimeError(f"Failed to search '{resolved}': {data}")
            uids = (
                [int(u) for u in data[0].split() if u.isdigit()]
                if data and data[0]
                else []
            )
            if uids:
                for chunk in _chunked(uids):
                    uid_set = ",".join(str(u) for u in chunk)
                    typ_s, data_s = imap.uid("STORE", uid_set, "+FLAGS.SILENT", "(\\Deleted)")
                    if typ_s != "OK":
                        raise RuntimeError(f"Failed to delete messages in '{resolved}': {data_s}")
                    self._uid_expunge(imap, chunk)

        return {
            "folder": resolved,
            "deleted_count": len(uids),
            "older_than_days": older_than_days,
        }

    def _resolve_reply_context(
        self,
        imap,
        folders: List[FolderInfo],
        special: Dict[str, str],
        reply_to_folder: Optional[str],
        reply_to_uid: Optional[int],
        explicit_from: Optional[str],
    ) -> Tuple[str, Optional[str], Optional[str], Optional[dict]]:
        if reply_to_folder and reply_to_uid is not None:
            resolved_reply_folder = resolve_folder_name(reply_to_folder, folders, special)
            raw_orig, _ = self._fetch_raw_message(
                imap, resolved_reply_folder, int(reply_to_uid), mark_read=False
            )
            orig = parse_email_message(raw_orig, include_html=False, max_body_chars=2000)
            from_addr = resolve_reply_from_address(
                orig,
                login_email=self.config.username,
                default_from=self.config.default_from,
                from_aliases=self.config.from_aliases,
                explicit_from=explicit_from,
            )
            orig_mid = orig.get("message_id") or None
            orig_refs = orig.get("references") or ""
            refs_parts = [p for p in orig_refs.split() if p]
            if orig_mid and orig_mid not in refs_parts:
                refs_parts.append(orig_mid)
            references = " ".join(refs_parts) if refs_parts else None
            return from_addr, orig_mid, references, orig

        from_addr = (explicit_from or self.config.default_from or self.config.username).strip()
        return from_addr, None, None, None

    def create_draft(
        self,
        to: Optional[List[str]] = None,
        subject: str = "",
        body_text: Optional[str] = None,
        body_html: Optional[str] = None,
        cc: Optional[List[str]] = None,
        bcc: Optional[List[str]] = None,
        from_address: Optional[str] = None,
        reply_to_folder: Optional[str] = None,
        reply_to_uid: Optional[int] = None,
        replace_draft_uid: Optional[int] = None,
        attachments: Optional[List[str]] = None,
    ) -> dict:
        if bool(reply_to_folder) != (reply_to_uid is not None):
            raise ValueError(
                "Both reply_to_folder and reply_to_uid must be provided together."
            )
        with self._imap_session() as imap:
            folders, special = self._get_folders(imap)
            drafts_folder = special.get("drafts", "Drafts")

            from_addr, in_reply_to, references, orig = self._resolve_reply_context(
                imap, folders, special, reply_to_folder, reply_to_uid, from_address
            )

            to_list = [addr.strip() for addr in (to or []) if addr and addr.strip()]
            if not to_list and orig:
                reply_target = orig.get("reply_to") or orig.get("from") or ""
                to_list = _extract_addresses(reply_target)

            final_subject = subject
            if not final_subject and orig and orig.get("subject"):
                orig_subj = orig["subject"]
                final_subject = (
                    orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}"
                )

            msg = build_mime_message(
                from_addr=from_addr,
                to=to_list,
                cc=cc,
                bcc=bcc,
                subject=final_subject,
                body_text=body_text,
                body_html=body_html,
                in_reply_to=in_reply_to,
                references=references,
                attachments=attachments,
            )

            typ, data = imap.append(
                quote_mailbox(drafts_folder),
                "(\\Draft \\Seen)",
                imaplib.Time2Internaldate(time.time()),
                msg.as_bytes(),
            )
            if typ != "OK":
                raise RuntimeError(f"Failed to save draft to '{drafts_folder}': {data}")
            new_uid = self._parse_append_uid(imap, data)

            replaced = False
            if replace_draft_uid is not None:
                self._select_folder(imap, drafts_folder, readonly=False)
                old_uid = int(replace_draft_uid)
                typ_d, _ = imap.uid("STORE", str(old_uid), "+FLAGS.SILENT", "(\\Deleted)")
                if typ_d == "OK":
                    self._uid_expunge(imap, [old_uid])
                    replaced = True

        return {
            "draft_saved": True,
            "folder": drafts_folder,
            "uid": new_uid,
            "replaced_uid": replace_draft_uid if replaced else None,
            "from": from_addr,
            "to": to_list,
            "cc": cc or [],
            "bcc": bcc or [],
            "subject": final_subject,
        }

    def send_email(
        self,
        to: Optional[List[str]] = None,
        subject: Optional[str] = None,
        body_text: Optional[str] = None,
        body_html: Optional[str] = None,
        cc: Optional[List[str]] = None,
        bcc: Optional[List[str]] = None,
        from_address: Optional[str] = None,
        reply_to_folder: Optional[str] = None,
        reply_to_uid: Optional[int] = None,
        draft_uid: Optional[int] = None,
        save_to_sent: bool = True,
        attachments: Optional[List[str]] = None,
    ) -> dict:
        sent_folder = "Sent Messages"
        drafts_folder = "Drafts"
        msg = None
        envelope_from = ""
        envelope_recipients: List[str] = []
        final_subject = subject or ""

        if bool(reply_to_folder) != (reply_to_uid is not None):
            raise ValueError(
                "Both reply_to_folder and reply_to_uid must be provided together."
            )
        if draft_uid is not None and any(
            v is not None
            for v in (
                to,
                subject,
                body_text,
                body_html,
                cc,
                bcc,
                reply_to_folder,
                reply_to_uid,
                attachments,
            )
        ):
            raise ValueError(
                "Cannot combine draft_uid with compose or reply fields. "
                "Update the draft first using icloud_mail_create_draft(..., replace_draft_uid=...)."
            )

        if draft_uid is not None:
            with self._imap_session() as imap:
                folders, special = self._get_folders(imap)
                drafts_folder = special.get("drafts", "Drafts")
                sent_folder = special.get("sent", "Sent Messages")
                raw_draft, _ = self._fetch_raw_message(
                    imap, drafts_folder, int(draft_uid), mark_read=False
                )
            msg = BytesParser(policy=policy.default).parsebytes(raw_draft)
            draft_from_addrs = _extract_addresses(msg.get("From") or "")
            draft_from_email = next(
                (a for a in draft_from_addrs if "@" in a), ""
            )
            envelope_from = (
                from_address
                or draft_from_email
                or self.config.default_from
                or self.config.username
            ).strip()
            if from_address:
                del msg["From"]
                msg["From"] = envelope_from
            to_addrs = _extract_addresses(msg.get("To") or "")
            cc_addrs = _extract_addresses(msg.get("Cc") or "")
            bcc_addrs = _extract_addresses(msg.get("Bcc") or "")
            envelope_recipients = to_addrs + cc_addrs + bcc_addrs
            final_subject = decode_mime_header(msg.get("Subject"))
            if not envelope_recipients:
                raise ValueError(f"Draft UID {draft_uid} has no recipients.")
        else:
            to_list = [addr.strip() for addr in (to or []) if addr and addr.strip()]
            cc_list = [addr.strip() for addr in (cc or []) if addr and addr.strip()]
            bcc_list = [addr.strip() for addr in (bcc or []) if addr and addr.strip()]
            in_reply_to = None
            references = None
            orig = None

            if reply_to_folder and reply_to_uid is not None:
                with self._imap_session() as imap:
                    folders, special = self._get_folders(imap)
                    sent_folder = special.get("sent", "Sent Messages")
                    envelope_from, in_reply_to, references, orig = self._resolve_reply_context(
                        imap, folders, special, reply_to_folder, reply_to_uid, from_address
                    )
                if not to_list and orig:
                    reply_target = orig.get("reply_to") or orig.get("from") or ""
                    to_list = _extract_addresses(reply_target)
                if not final_subject and orig and orig.get("subject"):
                    orig_subj = orig["subject"]
                    final_subject = (
                        orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}"
                    )
            else:
                envelope_from = (
                    from_address or self.config.default_from or self.config.username
                ).strip()

            envelope_recipients = to_list + cc_list + bcc_list
            if not envelope_recipients:
                raise ValueError("At least one recipient (to, cc, or bcc) is required.")

            msg = build_mime_message(
                from_addr=envelope_from,
                to=to_list,
                cc=cc_list,
                bcc=bcc_list,
                subject=final_subject,
                body_text=body_text,
                body_html=body_html,
                in_reply_to=in_reply_to,
                references=references,
                attachments=attachments,
            )

        # Strip Bcc from the wire message sent over SMTP, preserving it in Sent copy
        wire_msg = copy.deepcopy(msg)
        if "Bcc" in wire_msg:
            del wire_msg["Bcc"]

        with self._smtp_session() as smtp:
            smtp.sendmail(envelope_from, envelope_recipients, wire_msg.as_bytes())

        saved_to_sent = False
        draft_removed = False
        post_send_errors: List[str] = []
        if save_to_sent or draft_uid is not None:
            try:
                with self._imap_session() as imap:
                    folders, special = self._get_folders(imap)
                    sent_folder = special.get("sent", sent_folder)
                    drafts_folder = special.get("drafts", drafts_folder)
                    if save_to_sent:
                        try:
                            typ, data = imap.append(
                                quote_mailbox(sent_folder),
                                "(\\Seen)",
                                imaplib.Time2Internaldate(time.time()),
                                msg.as_bytes(),
                            )
                            if typ == "OK":
                                saved_to_sent = True
                            else:
                                post_send_errors.append(
                                    f"Failed to save copy to '{sent_folder}': {data}"
                                )
                        except Exception as exc:
                            post_send_errors.append(
                                f"Failed to save copy to '{sent_folder}': "
                                f"{redact_secret(str(exc), self.config.app_password)}"
                            )
                    if draft_uid is not None:
                        try:
                            self._select_folder(imap, drafts_folder, readonly=False)
                            typ_d, data_d = imap.uid(
                                "STORE", str(int(draft_uid)), "+FLAGS.SILENT", "(\\Deleted)"
                            )
                            if typ_d == "OK":
                                self._uid_expunge(imap, [int(draft_uid)])
                                draft_removed = True
                            else:
                                post_send_errors.append(
                                    f"Failed to remove draft UID {draft_uid}: {data_d}"
                                )
                        except Exception as exc:
                            post_send_errors.append(
                                f"Failed to remove draft UID {draft_uid}: "
                                f"{redact_secret(str(exc), self.config.app_password)}"
                            )
            except Exception as exc:
                post_send_errors.append(redact_secret(str(exc), self.config.app_password))

        result = {
            "sent": True,
            "from": envelope_from,
            "recipients": envelope_recipients,
            "subject": final_subject,
            "saved_to_sent": saved_to_sent,
            "sent_folder": sent_folder if saved_to_sent else None,
            "draft_removed": draft_removed if draft_uid is not None else None,
        }
        if post_send_errors:
            result["post_send_error"] = redact_secret(
                "; ".join(post_send_errors), self.config.app_password
            )
        return result
