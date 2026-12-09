"""Settings, state, the store lock, the switch log and the status-bar accounts file.

Everything here is plain files under `Paths.home` (directory 0700, files 0600) plus the
accounts file the status bar reads. Nothing here touches the keychain.

Files under `Paths.home`:
    settings.json   what the user chose: accounts in priority order, automatic on/off, lock, thresholds
    state.json      what the watcher and swap routine remember between runs
    switches.jsonl  one JSON object per line, appended; the newest entries are read back
    lock            flock target taken by every command that changes anything
"""
import contextlib
import dataclasses
import fcntl
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from ccaccounts.paths import Paths

SETTINGS_FILE = "settings.json"
STATE_FILE = "state.json"
SWITCH_LOG_FILE = "switches.jsonl"
LOCK_FILE = "lock"

NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,11}")
LOGIN_MARK_DAYS = 10     # show "🔑 Nd" when the login ends in under this many days
SWITCH_NOTE_SECONDS = 24 * 3600   # show "⇄ HH:MM" for a switch younger than this
CMUX_UNREACHABLE_AFTER = 3        # show "cmux unreachable" after this many failed notifications in a row


class StoreBusy(Exception):
    """The store lock is held by another process and did not come free in time."""


class UnknownAccount(Exception):
    """No account has the given short name."""


@dataclass
class Account:
    name: str
    email: str
    uuid: str
    label: str
    paused: str = ""   # "" | "manual" | "paid-usage" | "failing"
    extra: Dict[str, Any] = field(default_factory=dict, repr=False)   # unknown keys, kept on save


@dataclass
class Settings:
    accounts: List[Account]          # priority order
    auto: bool = True
    lock: Optional[str] = None       # account name
    th5: int = 95
    th7: int = 98
    claude_bin: str = "claude"
    extra: Dict[str, Any] = field(default_factory=dict, repr=False)   # unknown keys, kept on save


@dataclass
class State:
    active: Optional[str] = None
    hold_back: bool = False
    last_auto_switch_at: int = 0
    out_until: Dict[str, int] = field(default_factory=dict)      # name -> epoch
    relogin: List[str] = field(default_factory=list)
    notified: Dict[str, int] = field(default_factory=dict)       # key -> epoch
    verified_version: str = ""
    last_switch: Optional[dict] = None
    pending_cost: Optional[dict] = None
    continue_queue: List[dict] = field(default_factory=list)
    failed_sends: int = 0                                         # notifications that failed in a row
    extra: Dict[str, Any] = field(default_factory=dict, repr=False)   # unknown keys, kept on save


# --------------------------------------------------------------------------- files

def _ensure_home(p: Paths) -> None:
    p.home.mkdir(parents=True, exist_ok=True)
    os.chmod(p.home, 0o700)


def _write_atomic(path: Path, text: str) -> None:
    """Write `text` to `path` through a temporary file in the same directory (mode 0600)."""
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        raise ValueError("%s is damaged (not valid JSON)" % path) from None
    if not isinstance(data, dict):
        raise ValueError("%s is damaged (not a JSON object)" % path)
    return data


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    _write_atomic(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _split_known(cls: type, data: Dict[str, Any], skip: Tuple[str, ...]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Split `data` into the keys that are fields of `cls` and the rest."""
    known = {f.name for f in dataclasses.fields(cls)} - {"extra"} - set(skip)
    return ({k: v for k, v in data.items() if k in known},
            {k: v for k, v in data.items() if k not in known and k not in skip})


def _account_from(raw: Dict[str, Any]) -> Account:
    known, extra = _split_known(Account, raw, ())
    return Account(
        name=known["name"], email=known["email"], uuid=known["uuid"],
        label=known.get("label", ""), paused=known.get("paused", ""), extra=extra,
    )


def _account_to(a: Account) -> Dict[str, Any]:
    out = {"name": a.name, "email": a.email, "uuid": a.uuid, "label": a.label, "paused": a.paused}
    for key, value in a.extra.items():
        out.setdefault(key, value)
    return out


def _fields_of(obj: Any, skip: Tuple[str, ...]) -> Dict[str, Any]:
    """The dataclass fields of `obj` as a dict, unknown keys merged in last (known keys win)."""
    out = {f.name: getattr(obj, f.name) for f in dataclasses.fields(obj) if f.name != "extra" and f.name not in skip}
    for key, value in obj.extra.items():
        out.setdefault(key, value)
    return out


def load_settings(p: Paths) -> Settings:
    path = p.home / SETTINGS_FILE
    data = _read_json(path)
    kwargs, extra = _split_known(Settings, data, ("accounts",))
    try:
        accounts = [_account_from(raw) for raw in data.get("accounts", [])]
    except (KeyError, TypeError, AttributeError):
        raise ValueError("%s is damaged (bad account entry)" % path) from None
    return Settings(accounts=accounts, extra=extra, **kwargs)


def save_settings(p: Paths, s: Settings) -> None:
    _ensure_home(p)
    data = {"accounts": [_account_to(a) for a in s.accounts]}
    data.update(_fields_of(s, ("accounts",)))
    _write_json(p.home / SETTINGS_FILE, data)


def load_state(p: Paths) -> State:
    kwargs, extra = _split_known(State, _read_json(p.home / STATE_FILE), ())
    return State(extra=extra, **kwargs)


def save_state(p: Paths, st: State) -> None:
    _ensure_home(p)
    _write_json(p.home / STATE_FILE, _fields_of(st, ()))


# --------------------------------------------------------------------------- lock

@contextlib.contextmanager
def locked(p: Paths, timeout: float = 10.0) -> Iterator[None]:
    """Hold the store lock (flock on home/"lock"); raises StoreBusy if not free within `timeout` seconds."""
    _ensure_home(p)
    fd = os.open(str(p.home / LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise StoreBusy(
                        "another acct command or the watcher is changing the accounts; try again in a moment"
                    ) from None
                time.sleep(min(0.05, remaining))
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# --------------------------------------------------------------------------- accounts

def account(s: Settings, name: str) -> Account:
    for a in s.accounts:
        if a.name == name:
            return a
    raise UnknownAccount("unknown account: %s" % name)


def check_name(s: Settings, name: str) -> None:
    """Raise ValueError unless `name` is a valid short name that no account has yet."""
    if not NAME_PATTERN.fullmatch(name):
        raise ValueError("bad account name %r: use 1-12 characters from a-z 0-9 _ - and start with a letter or digit" % name)
    if any(a.name == name for a in s.accounts):
        raise ValueError("account name %r is already taken" % name)


def set_order(s: Settings, names: List[str]) -> None:
    """Put the accounts in the given order; `names` must name every account exactly once."""
    current = [a.name for a in s.accounts]
    missing = [n for n in current if n not in names]
    unknown = [n for n in dict.fromkeys(names) if n not in current]
    repeated = [n for n in dict.fromkeys(names) if names.count(n) > 1]
    if missing or unknown or repeated:
        problems = []
        for label, found in (("missing", missing), ("unknown", unknown), ("repeated", repeated)):
            if found:
                problems.append("%s: %s" % (label, ", ".join(found)))
        raise ValueError("order must name every account exactly once (%s)" % "; ".join(problems))
    by_name = {a.name: a for a in s.accounts}
    s.accounts = [by_name[n] for n in names]


def rename(s: Settings, st: State, old: str, new: str) -> None:
    """Rename an account and every reference to it in settings and state."""
    target = account(s, old)
    if new == old:
        return
    check_name(s, new)
    target.name = new
    if s.lock == old:
        s.lock = new
    if st.active == old:
        st.active = new
    if old in st.out_until:
        st.out_until[new] = st.out_until.pop(old)
    st.relogin = [new if n == old else n for n in st.relogin]
    if st.pending_cost and st.pending_cost.get("to") == old:
        st.pending_cost["to"] = new


# --------------------------------------------------------------------------- switch log

def append_switch(p: Paths, entry: dict) -> None:
    """Append one entry to the switch log as a single JSON line."""
    _ensure_home(p)
    line = json.dumps(entry, separators=(",", ":")) + "\n"
    fd = os.open(str(p.home / SWITCH_LOG_FILE), os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            line = "\n" + line   # a torn last line from a crash: do not glue the new entry onto it
        os.write(fd, line.encode("ascii"))
    finally:
        os.close(fd)


def last_switches(p: Paths, n: int = 5) -> List[dict]:
    """The newest `n` log entries, newest first. Damaged lines are skipped."""
    try:
        text = (p.home / SWITCH_LOG_FILE).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    found: List[dict] = []
    for line in reversed(text.splitlines()):
        if len(found) >= n:
            break
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            found.append(entry)
    return found


# --------------------------------------------------------------------------- status-bar accounts file

def _field(text: str) -> str:
    """One field of an accounts-file line: no separator or line break may survive."""
    return re.sub(r"[|\r\n]", " ", text)


def _marks(s: Settings, st: State, a: Account, login_ends: Dict[str, int], now: int) -> List[str]:
    marks = []
    if a.name in st.relogin:
        marks.append("🔑 re-login")
    if a.paused:
        marks.append({"paid-usage": "⏸ paid", "failing": "⏸ failing"}.get(a.paused, "⏸"))
    if s.lock == a.name:
        marks.append("🔒")
    ends = login_ends.get(a.name)
    if ends is not None and ends > now and (ends - now) // 86400 < LOGIN_MARK_DAYS:
        marks.append("🔑 %dd" % ((ends - now) // 86400))
    return marks


def _note(s: Settings, st: State, now: int) -> str:
    parts = []
    failed = st.failed_sends
    if isinstance(failed, int) and not isinstance(failed, bool) and failed >= CMUX_UNREACHABLE_AFTER:
        parts.append("cmux unreachable")
    if not s.auto:
        parts.append("auto off")
    at = (st.last_switch or {}).get("at")
    if isinstance(at, (int, float)) and now - at < SWITCH_NOTE_SECONDS:
        parts.append("⇄ " + time.strftime("%H:%M", time.localtime(at)))
    return " · ".join(parts)


def bar_conf(s: Settings, st: State, login_ends: Dict[str, int], now: int) -> str:
    """Text of the accounts file the status bar reads: `email|name|label|marks` per account, then `@|note`."""
    lines = [
        "%s|%s|%s|%s" % (_field(a.email), a.name, _field(a.label), " ".join(_marks(s, st, a, login_ends, now)))
        for a in s.accounts
    ]
    note = _note(s, st, now)
    if note:
        lines.append("@|" + note)
    return "".join(line + "\n" for line in lines)


def bar_conf_plain(s: Settings) -> str:
    """The accounts file without the tool: `email|name|label|` per account, no marks and no note line
    (what `uninstall` leaves, since nothing keeps marks up to date any more)."""
    return "".join("%s|%s|%s|\n" % (_field(a.email), a.name, _field(a.label)) for a in s.accounts)


def write_bar_conf(p: Paths, text: str) -> bool:
    """Write the accounts file atomically, only when its content differs. Returns whether it changed."""
    try:
        if p.bar_conf.read_text(encoding="utf-8") == text:
            return False
    except (FileNotFoundError, UnicodeDecodeError):
        pass
    p.bar_conf.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(p.bar_conf, text)
    return True
