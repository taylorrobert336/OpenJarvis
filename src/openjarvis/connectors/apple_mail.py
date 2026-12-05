"""Apple Mail connector — read-only access to a mail account via AppleScript.

Built for accounts that cannot be reached over IMAP/OAuth (for example a
work Exchange account with basic auth disabled) but that are already set up in
macOS Mail.  The connector shells out to ``osascript`` and only ever *reads*:
it never sends, replies, moves, deletes, flags, or changes read status.

Requires macOS, Mail.app running, and Automation permission for the terminal /
app to control Mail (System Settings → Privacy & Security → Automation).

Performance notes
-----------------
Mail.app answers AppleScript slowly on large mailboxes (roughly one second per
message header) and handles one request at a time.  To avoid freezing Mail the
connector fetches headers in small chunks, reads bodies in small batches, and
bounds every call with a timeout.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from typing import Iterator, List, Optional, Tuple

from openjarvis.connectors._stubs import BaseConnector, Document, SyncStatus
from openjarvis.core.registry import ConnectorRegistry

_FIELD_SEP = "\x1f"  # ASCII unit separator
_RECORD_SEP = "\x1e"  # ASCII record separator

_HEADER_CHUNK = 25  # messages per header call
_BODY_BATCH = 5  # bodies per call
_APPLESCRIPT_TIMEOUT = 50  # max seconds per call, enforced inside AppleScript
_SUBPROCESS_TIMEOUT = 58  # max seconds per call, enforced by subprocess
# The digest tool is allowed 150 s (see digest_collect), so stay well inside it.
_TIME_BUDGET = 140.0
_MIN_CALL_SECONDS = 8  # do not start a Mail call with less time than this left
_MIN_BODY_SECONDS = 20  # bodies are slow; skip them when less time than this
_MAX_BODY_CHARS = 4000  # read from Mail
_KEEP_BODY_CHARS = 1500  # kept after cleaning

# Mailbox / account names are interpolated into AppleScript string literals.
_SAFE_NAME = re.compile(r"^[^\"\\\x00-\x1f]+$")

# Subjects that look like one-time codes are skipped rather than stored.
_CODE_SUBJECT = re.compile(
    r"(verification|security|one[- ]time|login|sign[- ]in|passcode).{0,30}code",
    re.IGNORECASE,
)

# Automatic replies and calendar responses carry no information worth a briefing.
_NOISE_SUBJECT = re.compile(
    r"^\s*(\[external[^\]]*\]\s*)?("
    r"(automatic reply|auto[- ]?reply|out of office)\b"
    r"|(accepted|declined|tentative|canceled|cancelled)\s*:"
    r")",
    re.IGNORECASE,
)
_NOREPLY_SENDER = re.compile(
    r"no[-_.]?reply|do[-_.]?not[-_.]?reply|notifications?@|mailer-daemon",
    re.IGNORECASE,
)
_EXTERNAL_TAG = re.compile(r"\[\s*external[^\]]*\]\s*", re.IGNORECASE)

# Where quoted reply history starts; everything after it is dropped.
_QUOTE_MARKERS = re.compile(
    r"(^-{2,}\s*original message\s*-{2,}"
    r"|^on .{5,120} wrote:\s*$"
    r"|^from:\s.{3,}$"
    r"|^_{10,}\s*$)",
    re.IGNORECASE | re.MULTILINE,
)
# Banners that email gateways prepend; they say nothing about the message.
_BANNER_LINE = re.compile(
    r"(originated from outside|do not click links|\[external source\]"
    r"|you don't often get email from|learn why this is important)",
    re.IGNORECASE,
)

_HEADER_SCRIPT = """
set boxName to "{mailbox}"
set s to {start}
set e to {end}
set fs to (character id 31)
set rs to (character id 30)
set out to ""
with timeout of {timeout} seconds
    tell application "Mail"
        set mb to mailbox boxName of account "{account}"
        set total to count of messages of mb
        if total < e then set e to total
        if total < s then return ""
        set {{ids, dts, rds, snd, sbj}} to {{id, date received, read status, sender, subject}} of messages s thru e of mb
    end tell
end timeout
repeat with i from 1 to (count of ids)
    set out to out & (s + i - 1) & fs & (item i of ids) & fs & ((item i of dts) as «class isot» as string) & fs & (item i of rds) & fs & (item i of snd) & fs & (item i of sbj) & rs
end repeat
return out
"""  # noqa: E501

_BODY_SCRIPT = """
set boxName to "{mailbox}"
set wanted to {pairs}
set maxChars to {max_chars}
set fs to (character id 31)
set rs to (character id 30)
set out to ""
with timeout of {timeout} seconds
    tell application "Mail"
        set mb to mailbox boxName of account "{account}"
        repeat with p in wanted
            set pos to item 1 of p
            set wantID to item 2 of p
            try
                set m to message pos of mb
                if (id of m) is not wantID then set m to (first message of mb whose id is wantID)
                set c to content of m
                if (length of c) > maxChars then set c to (text 1 thru maxChars of c)
                set out to out & wantID & fs & c & rs
            on error
                set out to out & wantID & fs & "" & rs
            end try
        end repeat
    end tell
end timeout
return out
"""  # noqa: E501


_OWN_ADDRESS_SCRIPT = """
set fs to (character id 31)
set out to ""
with timeout of {timeout} seconds
    tell application "Mail"
        set acc to account "{account}"
        repeat with a in (email addresses of acc)
            set out to out & a & fs
        end repeat
        set out to out & "name=" & (full name of acc) & fs
    end tell
end timeout
return out
"""

_ANGLE_ADDR = re.compile(r"<([^<>]+)>")


def _sender_address(sender: str) -> str:
    """Return the lower-cased email address inside a ``Name <addr>`` sender."""
    m = _ANGLE_ADDR.search(sender)
    if m:
        return m.group(1).strip().lower()
    sender = sender.strip().lower()
    return sender if "@" in sender else ""


def _sender_name(sender: str) -> str:
    """Return the lower-cased display-name part of a sender string."""
    return _ANGLE_ADDR.sub("", sender).strip().strip('"').lower()


class AppleMailError(RuntimeError):
    """Raised when Mail.app cannot be queried."""


def _validate_name(label: str, value: str) -> str:
    if not value or not _SAFE_NAME.match(value):
        raise ValueError(f"Invalid {label}: {value!r}")
    return value


def _run_osascript(script: str, timeout: float = _SUBPROCESS_TIMEOUT) -> str:
    """Run an AppleScript and return stdout, raising :class:`AppleMailError`."""
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise AppleMailError(
            "Apple Mail did not respond in time. Mail may be syncing; "
            "wait a few minutes and try again."
        ) from exc
    except FileNotFoundError as exc:
        raise AppleMailError("osascript not found (macOS only)") from exc
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        if "-1743" in err or "not allowed" in err.lower():
            raise AppleMailError(
                "macOS blocked access to Mail. Allow it in System Settings → "
                "Privacy & Security → Automation."
            )
        raise AppleMailError(err or "osascript failed")
    return proc.stdout.rstrip("\n")


def _clean_subject(subject: str) -> str:
    """Drop gateway tags such as ``[EXTERNAL SOURCE]`` from a subject."""
    return _EXTERNAL_TAG.sub("", subject).strip() or "(no subject)"


def _clean_body(text: str, limit: int = _KEEP_BODY_CHARS) -> str:
    """Reduce an email body to its new content.

    Removes gateway banners, quoted reply history and ``>`` quote lines, then
    collapses whitespace and truncates at a word boundary.
    """
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [
        ln
        for ln in text.split("\n")
        if not ln.lstrip().startswith(">") and not _BANNER_LINE.search(ln)
    ]
    text = "\n".join(lines)
    match = _QUOTE_MARKERS.search(text)
    # A marker right at the top means there is no new text above it; keep all.
    if match and match.start() > 40:
        text = text[: match.start()]
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0] + "…"
    return text


def _parse_timestamp(raw: str) -> datetime:
    """Parse Mail's local ISO timestamp (no tz) into an aware datetime."""
    try:
        return datetime.fromisoformat(raw.strip()).astimezone()
    except ValueError:
        return datetime.now(tz=timezone.utc)


def _parse_headers(raw: str) -> List[dict]:
    rows: List[dict] = []
    for record in raw.split(_RECORD_SEP):
        record = record.strip("\n")
        if not record:
            continue
        parts = record.split(_FIELD_SEP)
        if len(parts) < 6:
            continue
        try:
            rows.append(
                {
                    "pos": int(parts[0]),
                    "id": int(parts[1]),
                    "received": _parse_timestamp(parts[2]),
                    "read": parts[3].strip().lower() == "true",
                    "sender": parts[4],
                    "subject": parts[5],
                }
            )
        except ValueError:
            continue
    return rows


def _parse_bodies(raw: str) -> dict:
    bodies: dict = {}
    for record in raw.split(_RECORD_SEP):
        record = record.strip("\n")
        if not record:
            continue
        msg_id, _, body = record.partition(_FIELD_SEP)
        try:
            bodies[int(msg_id)] = body
        except ValueError:
            continue
    return bodies


@ConnectorRegistry.register("apple_mail")
class AppleMailConnector(BaseConnector):
    """Read-only connector for a macOS Mail.app account (default: Exchange).

    Parameters
    ----------
    account:
        Mail.app account name (default ``"Exchange"``).
    mailbox:
        Mailbox to read (default ``"Inbox"``).
    max_messages:
        Maximum headers to fetch per sync (newest first).
    max_bodies:
        Maximum message bodies to read per sync; the rest are indexed by
        subject and sender only.  Bodies are the slow part.
    time_budget:
        Seconds a whole sync may take.  Mail is slow and the digest tool is
        killed after 60 s, so the connector stops fetching when the budget is
        used up and returns what it has.
    """

    connector_id = "apple_mail"
    display_name = "Apple Mail (Exchange)"
    auth_type = "local"

    def __init__(
        self,
        account: str = "Exchange",
        mailbox: str = "Inbox",
        *,
        max_messages: int = 40,
        max_bodies: int = 25,
        time_budget: float = _TIME_BUDGET,
        own_addresses: Optional[List[str]] = None,
    ) -> None:
        self._account = _validate_name("account", account)
        self._mailbox = _validate_name("mailbox", mailbox)
        self._max_messages = max(1, max_messages)
        self._max_bodies = max(0, max_bodies)
        self._time_budget = max(float(_MIN_CALL_SECONDS), float(time_budget))
        self._extra_own = {a.strip().lower() for a in (own_addresses or []) if a}
        self._items_synced = 0
        self._items_total = 0
        self._last_sync: Optional[datetime] = None
        self._cursor: Optional[str] = None
        self._error: Optional[str] = None

    # ------------------------------------------------------------------
    # BaseConnector interface
    # ------------------------------------------------------------------

    def is_connected(self) -> bool:
        """True on macOS (Mail access is verified at sync time)."""
        return sys.platform == "darwin"

    def disconnect(self) -> None:
        self._cursor = None

    def _own_identity(self, limit: float) -> Tuple[set, str]:
        """Return (own addresses, own full name) for the account.

        Never fatal: if Mail will not answer, only the manually configured
        addresses are used and the name check is skipped.
        """
        addresses = set(self._extra_own)
        name = ""
        try:
            script = _OWN_ADDRESS_SCRIPT.format(
                account=self._account,
                timeout=int(min(_APPLESCRIPT_TIMEOUT, max(limit, 1))),
            )
            raw = _run_osascript(script, timeout=max(limit, 1) + 4)
        except (AppleMailError, ValueError):
            return addresses, name
        for part in raw.split(_FIELD_SEP):
            part = part.strip()
            if part.startswith("name="):
                name = part[5:].strip().lower()
            elif "@" in part:
                addresses.add(part.lower())
        return addresses, name

    def _is_own(self, sender: str, addresses: set, name: str) -> bool:
        addr = _sender_address(sender)
        if addr:
            return addr in addresses
        return bool(name) and _sender_name(sender) == name

    def _fetch_headers(self, start: int, end: int, limit: float) -> List[dict]:
        script = _HEADER_SCRIPT.format(
            mailbox=self._mailbox,
            account=self._account,
            start=start,
            end=end,
            timeout=int(min(_APPLESCRIPT_TIMEOUT, limit)),
        )
        return _parse_headers(_run_osascript(script, timeout=limit + 4))

    def _fetch_bodies(self, pairs: List[Tuple[int, int]], limit: float) -> dict:
        literal = "{" + ", ".join(f"{{{p}, {i}}}" for p, i in pairs) + "}"
        script = _BODY_SCRIPT.format(
            mailbox=self._mailbox,
            account=self._account,
            pairs=literal,
            max_chars=_MAX_BODY_CHARS,
            timeout=int(min(_APPLESCRIPT_TIMEOUT, limit)),
        )
        return _parse_bodies(_run_osascript(script, timeout=limit + 4))

    def sync(
        self,
        *,
        since: Optional[datetime] = None,
        cursor: Optional[str] = None,
    ) -> Iterator[Document]:
        """Yield recent messages, newest first.

        Parameters
        ----------
        since:
            Stop once messages are older than this datetime.
        cursor:
            A previous message id; stop when it is reached (Mail ids increase).
        """
        self._error = None
        if not self.is_connected():
            return
        started = time.monotonic()

        def remaining() -> float:
            return self._time_budget - (time.monotonic() - started)

        since_utc = None
        if since is not None:
            since_utc = since if since.tzinfo else since.astimezone()
        last_seen_id = None
        if cursor:
            try:
                last_seen_id = int(cursor)
            except ValueError:
                last_seen_id = None

        own_addresses, own_name = self._own_identity(min(remaining(), 15.0))

        # 1) Headers, in small chunks, newest first.
        selected: List[dict] = []
        pos = 1
        done = False
        try:
            while not done and len(selected) < self._max_messages:
                if remaining() < _MIN_CALL_SECONDS:
                    break
                end = pos + _HEADER_CHUNK - 1
                chunk = self._fetch_headers(pos, end, remaining())
                if not chunk:
                    break
                for row in chunk:
                    if last_seen_id is not None and row["id"] <= last_seen_id:
                        done = True
                        break
                    if since_utc is not None and row["received"] < since_utc:
                        done = True
                        break
                    if _NOISE_SUBJECT.search(row["subject"]):
                        continue  # automatic replies, accept/decline notices
                    if self._is_own(row["sender"], own_addresses, own_name):
                        continue  # the owner's own mail, read or unread
                    selected.append(row)
                    if len(selected) >= self._max_messages:
                        done = True
                        break
                pos = end + 1

            # 2) Bodies for the newest few, in small batches.
            bodies: dict = {}
            # Bodies are slow, so spend them on mail most likely to matter:
            # unread first, then people over automated senders, then newest.
            ranked = sorted(
                enumerate(selected),
                key=lambda ir: (
                    ir[1]["read"],
                    bool(_NOREPLY_SENDER.search(ir[1]["sender"])),
                    ir[0],
                ),
            )
            body_rows = [
                (r["pos"], r["id"])
                for _, r in ranked
                if not _CODE_SUBJECT.search(r["subject"])
            ][: self._max_bodies]
            for i in range(0, len(body_rows), _BODY_BATCH):
                if remaining() < _MIN_BODY_SECONDS:
                    break  # out of time: the rest are indexed by subject only
                batch = body_rows[i : i + _BODY_BATCH]
                bodies.update(self._fetch_bodies(batch, remaining()))
        except AppleMailError as exc:
            self._error = str(exc)
            bodies = {}
            if not selected:
                # Nothing collected: raise so callers (e.g. the digest) report
                # the real reason instead of silently showing an empty inbox.
                raise
            # Otherwise still yield the headers collected before the failure.

        self._items_total = len(selected)
        synced = 0
        max_id = int(cursor) if cursor and cursor.isdigit() else 0
        for row in selected:
            if _CODE_SUBJECT.search(row["subject"]):
                continue
            title = _clean_subject(row["subject"])
            body = _clean_body(bodies.get(row["id"], ""))
            content = body or title
            max_id = max(max_id, row["id"])
            synced += 1
            yield Document(
                doc_id=f"apple_mail:{row['id']}",
                source="apple_mail",
                doc_type="email",
                content=content,
                title=title,
                author=row["sender"],
                timestamp=row["received"],
                metadata={
                    "account": self._account,
                    "mailbox": self._mailbox,
                    "read": row["read"],
                    "external": bool(_EXTERNAL_TAG.search(row["subject"])),
                },
            )

        self._items_synced = synced
        self._last_sync = datetime.now(tz=timezone.utc)
        if max_id:
            self._cursor = str(max_id)

    def sync_status(self) -> SyncStatus:
        return SyncStatus(
            state="error" if self._error else "idle",
            items_synced=self._items_synced,
            items_total=self._items_total,
            last_sync=self._last_sync,
            cursor=self._cursor,
            error=self._error,
        )
