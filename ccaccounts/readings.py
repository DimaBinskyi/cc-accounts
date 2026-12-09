"""Facts read from files that other programs write: the status bar script's store and Claude
Code's session transcripts. Nothing here writes outside `bar_dir/sess`, and nothing raises on
what a file contains: a file that is missing, unreadable or malformed reads as "unknown".

Files read (all under `Paths.bar_dir` unless noted):
    acct/<email>        one line `p5 t5 p7 t7`: 5-hour % and its reset time, week % and its reset time;
                        a field that is not all digits means unknown. The name is the e-mail address
                        as the status bar cleans it (`limits_file_name`)
    sess/<session_id>   line 1 `surface<TAB>cache_expires_at<TAB>seen_at<TAB>transcript_path`,
                        line 2 `r5_pct r5_reset r7_pct r7_reset`
    sess/<id>.stale     line 2 of the session file as it was when the login was swapped (see `mark_stale`)
    sess/.*             temp files of an atomic write (`.tmp.<pid>`): never a session, pruned when old
    transcript          a session's `.jsonl` log; only its last 256 KB is read
    Paths.claude_json   `cachedExtraUsageDisabledReason`, Claude Code's note on paid extra usage
"""
import calendar
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from ccaccounts.paths import Paths

TRANSCRIPT_TAIL_BYTES = 256 * 1024
MAX_NUMBER_DIGITS = 18       # a longer run of digits is not a plausible reading: treat it as garbage
STALE_SUFFIX = ".stale"
_TIMESTAMP = re.compile(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)")


@dataclass
class Limits:
    p5: Optional[int]   # 5-hour window, percent used; None = unknown
    t5: int             # its reset time (epoch seconds); 0 = unknown or already passed
    p7: Optional[int]   # week window
    t7: int


@dataclass
class Session:
    session_id: str
    surface: str            # cmux surface id; "" outside cmux
    transcript: str         # path of the session's transcript
    cache_expires_at: int
    seen_at: int


@dataclass
class Stall:
    session_id: str
    surface: str
    transcript: str
    at: int                 # when the limit error was written (epoch seconds, 0 if unknown)
    resets_at: int          # when the limit lifts; 0 if the error did not say
    limit_type: str         # e.g. "five_hour"; "" if the error did not say
    using_overage: bool


# --- small parsing helpers ---------------------------------------------------------------

def _is_number(text: str) -> bool:
    return text.isascii() and text.isdigit() and len(text) <= MAX_NUMBER_DIGITS


def _read_text(path: Path) -> Optional[str]:
    """The text of a file, or None when it cannot be read (missing, a directory, vanished)."""
    try:
        return path.read_text(errors="replace")
    except (OSError, ValueError):
        return None


def _window(percent_field: str, reset_field: str, now: int):
    percent = int(percent_field) if _is_number(percent_field) else None
    reset_known = _is_number(reset_field)
    reset_at = int(reset_field) if reset_known else 0
    if percent is not None and reset_known and reset_at <= now:
        return 0, 0     # the window has rolled over since this was written
    return percent, reset_at


def _as_epoch(value: Any) -> int:
    """Epoch seconds from a JSON value; anything else (or not positive) is 0."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        try:
            return max(int(value), 0)
        except (ValueError, OverflowError):
            return 0
    if isinstance(value, str) and _is_number(value):
        return int(value)
    return 0


def _timestamp_epoch(value: Any) -> int:
    """Epoch seconds of an ISO UTC timestamp such as 2026-12-09T15:24:38.799Z; 0 if unreadable."""
    match = _TIMESTAMP.match(value) if isinstance(value, str) else None
    if not match:
        return 0
    try:
        return max(calendar.timegm(tuple(int(part) for part in match.groups())), 0)
    except (ValueError, OverflowError):
        return 0


# --- limits ------------------------------------------------------------------------------

_NOT_FILE_NAME_CHARS = re.compile(r"[^A-Za-z0-9._@-]")


def limits_file_name(email: str) -> str:
    """The name of an account's file under `acct/`, made from its e-mail address exactly as the
    status bar's `clean()` makes it: every character other than A-Z a-z 0-9 . _ @ - becomes `_`."""
    return _NOT_FILE_NAME_CHARS.sub("_", email)


def read_limits(p: Paths, email: str, now: int) -> Limits:
    name = limits_file_name(email)
    text = _read_text(p.bar_dir / "acct" / name) if name and not name.startswith(".") else None
    first_line = text.split("\n", 1)[0] if text is not None else ""
    fields = first_line.split() + [""] * 4
    p5, t5 = _window(fields[0], fields[1], now)
    p7, t7 = _window(fields[2], fields[3], now)
    return Limits(p5, t5, p7, t7)


def forget_limits(p: Paths, email: str) -> None:
    """Forget the last-seen numbers of one account: remove its file under `acct/` (named by
    `limits_file_name`), the file `read_limits` reads. A missing file or directory is fine and
    nothing here raises. A name that is not a plain account file (empty, or starting with "." like
    a temp file) is left alone."""
    name = limits_file_name(email)
    if not name or name.startswith("."):
        return
    try:
        (p.bar_dir / "acct" / name).unlink()
    except (OSError, ValueError):
        pass


# --- sessions ----------------------------------------------------------------------------

def _sess_dir(p: Paths) -> Path:
    return p.bar_dir / "sess"


def _regular_files(p: Paths) -> List[Path]:
    """Every regular file in `sess/`, in name order."""
    try:
        return [e for e in sorted(_sess_dir(p).iterdir()) if e.is_file()]
    except OSError:
        return []


def _session_files(p: Paths) -> List[Path]:
    """Session files in name order. Not `.stale` marks, and not names starting with "." (the
    status bar script's `.tmp.<pid>` files and our own temp files are never sessions)."""
    return [e for e in _regular_files(p)
            if not e.name.startswith(".") and not e.name.endswith(STALE_SUFFIX)]


def _leftover_files(p: Paths) -> List[Path]:
    """Files in `sess/` whose names start with ".": temp files, and what a crashed run left."""
    return [e for e in _regular_files(p) if e.name.startswith(".")]


def _parse_session(path: Path) -> Optional[Session]:
    """The Session in a file, or None when the file is unreadable or malformed."""
    text = _read_text(path)
    if text is None:
        return None
    fields = text.split("\n", 1)[0].rstrip("\r").split("\t", 3)
    if len(fields) < 4 or not _is_number(fields[1]) or not _is_number(fields[2]):
        return None
    return Session(path.name, fields[0], fields[3], int(fields[1]), int(fields[2]))


def read_sessions(p: Paths, now: int, max_age: int = 7200) -> List[Session]:
    sessions = []
    for path in _session_files(p):
        session = _parse_session(path)
        if session is not None and session.seen_at >= now - max_age:
            sessions.append(session)
    return sessions


def _write_atomically(path: Path, text: str) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".stale-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def mark_stale(p: Paths) -> None:
    """After a swap, remember each session's current reading (line 2) as `<session_id>.stale`.
    The status bar script does not credit a reading equal to its mark to any account, because
    that reading was made under the login that has just been swapped out. A file that cannot
    be read or marked is skipped: the swap must not fail over a bar file."""
    for path in _session_files(p):
        text = _read_text(path)
        lines = text.split("\n") if text is not None else []
        if len(lines) < 2 or not lines[1].strip():
            continue
        try:
            _write_atomically(path.with_name(path.name + STALE_SUFFIX), lines[1].rstrip("\r") + "\n")
        except OSError:
            continue


def prune_sessions(p: Paths, now: int, max_age: int = 86400) -> None:
    """Delete session files (and their marks) not seen for `max_age` seconds. A file that is not
    a session record at all, and a temp file (name starting with ".") left by a crashed run, is
    judged by its modification time instead."""
    cutoff = now - max_age
    for path in _session_files(p):
        session = _parse_session(path)
        try:
            last_seen = session.seen_at if session is not None else os.stat(path).st_mtime
            if last_seen >= cutoff:
                continue
            for doomed in (path, path.with_name(path.name + STALE_SUFFIX)):
                try:
                    doomed.unlink()
                except FileNotFoundError:
                    pass
        except OSError:
            continue
    for path in _leftover_files(p):
        try:
            if os.stat(path).st_mtime < cutoff:
                path.unlink()
        except OSError:     # includes a file that vanished meanwhile
            continue


# --- transcripts -------------------------------------------------------------------------

def _tail_objects(transcript: str) -> List[Dict[str, Any]]:
    """The JSON objects among the last lines of a transcript, oldest first. The tail can start in
    the middle of a line; that line, like any other that is not a JSON object, is skipped."""
    if not transcript:
        return []
    try:
        with open(transcript, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(handle.tell() - TRANSCRIPT_TAIL_BYTES, 0))
            data = handle.read()
    except (OSError, ValueError):
        return []
    objects = []
    for line in data.decode("utf-8", errors="replace").split("\n"):
        try:
            parsed = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(parsed, dict):
            objects.append(parsed)
    return objects


def _last_assistant_line(transcript: str) -> Optional[Dict[str, Any]]:
    """The newest line written by the main conversation's assistant (side chains do not count)."""
    for line in reversed(_tail_objects(transcript)):
        if line.get("type") == "assistant" and line.get("isSidechain") is not True:
            return line
    return None


def _stall_of(session: Session) -> Optional[Stall]:
    line = _last_assistant_line(session.transcript)
    if line is None or line.get("isApiErrorMessage") is not True or line.get("error") != "rate_limit":
        return None
    quota = line.get("quotaLimits")
    if not isinstance(quota, dict):
        quota = {}
    limit_type = quota.get("rateLimitType")
    return Stall(
        session_id=session.session_id,
        surface=session.surface,
        transcript=session.transcript,
        at=_timestamp_epoch(line.get("timestamp")),
        resets_at=_as_epoch(quota.get("resetsAt")),
        limit_type=limit_type if isinstance(limit_type, str) else "",
        using_overage=quota.get("isUsingOverage") is True,
    )


def find_stalls(sessions: List[Session], now: int, *, include_passed: bool = False) -> List[Stall]:
    """Sessions whose last answer is a rate-limit error that has not lifted yet. With
    `include_passed`, also those whose reset time has passed: the session still waits."""
    stalls = []
    for session in sessions:
        stall = _stall_of(session)
        if stall is not None and (include_passed or stall.resets_at == 0 or stall.resets_at > now):
            stalls.append(stall)
    return stalls


def last_answer_ok(transcript: str) -> bool:
    """True when the session's newest assistant line is a normal answer, not an API error."""
    line = _last_assistant_line(transcript)
    return line is not None and line.get("isApiErrorMessage") is not True


# --- paid extra usage --------------------------------------------------------------------

def can_spend(p: Paths) -> Optional[bool]:
    """Can the signed-in account use paid extra usage? True when Claude Code records no reason
    against it, False when it records one, None when that is not known."""
    text = _read_text(p.claude_json)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or "cachedExtraUsageDisabledReason" not in data:
        return None
    reason = data["cachedExtraUsageDisabledReason"]
    if reason is None:
        return True
    if isinstance(reason, str):
        return False
    return None
