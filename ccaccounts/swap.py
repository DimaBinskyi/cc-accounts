"""The swap: puts a parked login and its identity in place of the signed-in one, adopts a login the
owner made by hand, and checks that Claude Code still stores its login the way this tool expects.

Where things are:
    live login      keychain item (LIVE_SERVICE, Paths.user), key `claudeAiOauth`; the item's other
                    keys (`mcpOAuth`, ...) belong to Claude Code and are never changed
    parked login    keychain item (PARK_SERVICE, <accountUuid>) =
                    {"claudeAiOauth": ..., "oauthAccount": ..., "parkedAt": "YYYY-MM-DD HH:MM:SS"}
    identity        `oauthAccount` in Paths.claude_json, next to caches bound to the account
    backups         Paths.home/backups/claude.json.<epoch>, the newest BACKUPS_KEPT are kept

An identity (`oauthAccount`) belongs to a login (`claudeAiOauth`) only when both carry the same
`accountUuid`. Token values never reach a message: SwapError texts are fixed texts plus account
names, and errors from below are re-raised `from None`.

The caller holds `store.locked(p)` and saves settings and state afterwards. Every wait goes
through the injected `sleep`, counted in steps; every time comparison uses the `now` given.
"""
import contextlib
import itertools
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ccaccounts import readings, store
from ccaccounts.keychain import KeychainError
from ccaccounts.paths import LIVE_SERVICE, PARK_SERVICE, Paths
from ccaccounts.store import Account, Settings, State

ACCOUNT_BOUND_CACHES = (
    "cachedUsageUtilization",
    "modelAccessCache",
    "orgModelDefaultCache",
    "clientDataCache",
    "metricsStatusCache",
    "cachedExtraUsageDisabledReason",
)
REQUIRED_LOGIN_KEYS = ("accessToken", "refreshToken", "expiresAt", "accountUuid")
REFRESH_LOCK = ".oauth_refresh.lock"            # in Paths.claude_dir while Claude Code renews its login
REFRESH_WAIT_STEPS, REFRESH_WAIT_STEP = 40, 0.5           # at most 20 s, then give up (retry later)
CLAUDE_JSON_WAIT_STEPS, CLAUDE_JSON_WAIT_STEP = 30, 0.1   # at most 3 s, then write anyway
RENEWAL_MARGIN = 600        # seconds: a live access token closer than this to its end is due for renewal
SWAP_ROUNDS = 3             # tries when the live login changes while the swap is prepared
IDENTITY_WRITES = 3         # tries when a running session puts its own identity back
IDENTITY_SETTLE = 2         # seconds between writing the identity and checking that it stayed
BACKUPS_DIR = "backups"
BACKUPS_KEPT = 5
LABELS = {"max": "Max", "team": "Team", "pro": "Pro"}
DEFAULT_NAME = "account"

_BACKUP_NAME = re.compile(r"claude\.json\.(\d+)")
_NOT_NAME_CHARS = re.compile(r"[^a-z0-9_-]")
_ABSENT = object()          # "the file had no oauthAccount": a restore removes the key again
_UNTOUCHED = object()       # "the identity was not written": a restore leaves .claude.json alone


class SwapError(Exception):
    """The switch did not happen. `retry` is True when nothing was changed and the same switch can
    succeed later, False when it needs attention (the previous login was put back if it had to be)."""

    def __init__(self, message: str, retry: bool) -> None:
        super().__init__(message)
        self.retry = retry


class _IdentityFailed(Exception):
    """Step 10 did not succeed. `written`: .claude.json was changed at least once. `kept_out`: every
    write went through, but something put another identity back each time."""

    def __init__(self, written: bool, kept_out: bool) -> None:
        super().__init__("the identity was not written")
        self.written = written
        self.kept_out = kept_out


# --------------------------------------------------------------------------- small helpers

def _login_of(item: Any) -> Optional[dict]:
    login = item.get("claudeAiOauth") if isinstance(item, dict) else None
    return login if isinstance(login, dict) else None


def _matches(identity: Any, login: Any) -> bool:
    """Whether `identity` (an oauthAccount) belongs to `login` (a claudeAiOauth)."""
    return (isinstance(identity, dict) and isinstance(login, dict) and bool(login.get("accountUuid"))
            and identity.get("accountUuid") == login.get("accountUuid"))


def _parkable(login: Any) -> bool:
    return isinstance(login, dict) and bool(login.get("refreshToken")) and bool(login.get("accountUuid"))


def _whole(value: Any) -> Optional[int]:
    """A JSON number as an int; None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return int(value)
    except (ValueError, OverflowError):
        return None


def _owner(s: Settings, login: dict) -> Optional[Account]:
    uuid = login.get("accountUuid")
    return next((a for a in s.accounts if uuid and a.uuid == uuid), None)


def _parked_at() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------- .claude.json

def _read_claude_json(p: Paths) -> Dict[str, Any]:
    """The file as a dict. Raises OSError, or ValueError when it is not a JSON object."""
    try:
        with open(p.claude_json, encoding="utf-8") as f:
            data = json.load(f)
    except (ValueError, RecursionError):
        raise ValueError("not valid JSON") from None
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def _claude_json_or_refuse(p: Paths) -> Dict[str, Any]:
    try:
        return _read_claude_json(p)
    except (OSError, ValueError):
        raise SwapError(".claude.json cannot be read as a JSON object; nothing was changed", retry=False) from None


def _identity_for(data: Dict[str, Any], login: dict) -> Optional[dict]:
    """The `oauthAccount` in `data` when it belongs to `login`, else None."""
    identity = data.get("oauthAccount")
    return identity if _matches(identity, login) else None


def _identity_uuid(p: Paths) -> Any:
    try:
        identity = _read_claude_json(p).get("oauthAccount")
    except (OSError, ValueError):
        return None
    return identity.get("accountUuid") if isinstance(identity, dict) else None


def _wait_for_claude_json(p: Paths, sleep) -> None:
    """Give a writer that holds `.claude.json.lock` a moment, then carry on regardless."""
    lock = Path(str(p.claude_json) + ".lock")
    for _ in range(CLAUDE_JSON_WAIT_STEPS):
        if not lock.exists():
            return
        sleep(CLAUDE_JSON_WAIT_STEP)


def _backup_claude_json(p: Paths, stamp: int) -> None:
    """Copy .claude.json to backups/claude.json.<stamp> (0600, directory 0700); keep the newest few."""
    p.home.mkdir(mode=0o700, parents=True, exist_ok=True)
    backups = p.home / BACKUPS_DIR
    backups.mkdir(mode=0o700, exist_ok=True)
    os.chmod(backups, 0o700)
    backup = backups / ("claude.json.%d" % stamp)
    shutil.copy2(str(p.claude_json), str(backup))
    os.chmod(backup, 0o600)
    numbered = []
    for entry in backups.iterdir():
        match = _BACKUP_NAME.fullmatch(entry.name)
        if match:
            numbered.append((int(match.group(1)), entry))
    numbered.sort()
    for _, old in numbered[:-BACKUPS_KEPT]:
        with contextlib.suppress(OSError):
            old.unlink()


def _set_identity(p: Paths, identity: Any) -> None:
    """One write of `oauthAccount` (removed for _ABSENT), dropping the account-bound caches: read the
    file fresh, change it, write a temporary file with the same mode and rename it over."""
    data = _read_claude_json(p)
    if identity is _ABSENT:
        data.pop("oauthAccount", None)
    else:
        data["oauthAccount"] = identity
    for key in ACCOUNT_BOUND_CACHES:
        data.pop(key, None)
    mode = os.stat(p.claude_json).st_mode & 0o777
    tmp = Path(str(p.claude_json) + ".cc-accounts-tmp")
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            # ASCII escapes: a lone surrogate the file may hold is written back as it was read.
            json.dump(data, f, indent=2, ensure_ascii=True)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, p.claude_json)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _put_identity(p: Paths, identity: dict, stamp: int, sleep) -> None:
    """Step 10: back up .claude.json, write the identity, and write it again (at most IDENTITY_WRITES
    times in all) while a running session puts its own back. Raises _IdentityFailed."""
    written = False
    try:
        _wait_for_claude_json(p, sleep)
        _backup_claude_json(p, stamp)
        for attempt in range(IDENTITY_WRITES):
            if attempt:
                _wait_for_claude_json(p, sleep)
            _set_identity(p, identity)
            written = True
            sleep(IDENTITY_SETTLE)
            if _identity_uuid(p) == identity["accountUuid"]:
                return
    except Exception:
        raise _IdentityFailed(written, kept_out=False) from None
    raise _IdentityFailed(written=True, kept_out=True)


# --------------------------------------------------------------------------- the live item

def _read_live(p: Paths, kc) -> dict:
    """Step 2: the live item, refused unless it holds a login and no overflow sections."""
    try:
        live = kc.read(LIVE_SERVICE, p.user)
    except KeychainError:
        raise SwapError("Claude Code's keychain item could not be read; try again later", retry=True) from None
    if _login_of(live) is None:
        raise SwapError("Claude Code has no stored login; nothing was changed", retry=False)
    if "keychainOverflow" in live:
        raise SwapError("Claude Code's keychain item uses overflow sections, which this tool does not handle; "
                        "nothing was changed", retry=False)
    return live


def _park_quietly(kc, login: dict, identity: Any) -> bool:
    """Park `login` with `identity` when that belongs to it (else with the identity already parked).
    Returns False instead of raising when it could not be parked."""
    try:
        _write_parked(kc, login, identity if _matches(identity, login) else None)
    except Exception:
        return False
    return True


def _keep_renewed(kc, current: Any, previous_login: dict, written: dict, identity: Optional[dict]) -> bool:
    """Before the previous login goes back: when the live item now holds another login of the account
    this swap wrote (a session renewed it, which ends the one written), park it under that account.
    Returns False only when such a login was there and could not be parked."""
    login = _login_of(current)
    if (login is None or login == written or login == previous_login or not _parkable(login)
            or login.get("accountUuid") != written.get("accountUuid")):
        return True
    return _park_quietly(kc, login, identity)


def _newer_of_previous(current: Any, previous_login: dict) -> Optional[dict]:
    """The login in the live item when it is another login of `previous_login`'s account (one a session
    renewed, which ends the previous one, or, when that same account was written, the written one or a
    renewal of it); else None."""
    login = _login_of(current)
    if login is None or login == previous_login or not _parkable(login):
        return None
    return login if login["accountUuid"] == previous_login.get("accountUuid") else None


def _restore(p: Paths, kc, live: dict, previous_login: dict, identity_back: Any, sleep,
             written: dict, written_identity: Optional[dict]) -> Tuple[bool, bool, Optional[bool]]:
    """Step 11: put the previous login back into the live item and, unless `identity_back` is
    _UNTOUCHED, that identity into .claude.json (the rest of the file stays as other programs left
    it). A login of the new account renewed in the meantime is parked first (`_keep_renewed`).
    When the live item holds a newer login of the previous login's account (`_newer_of_previous`), the
    previous login may be dead: that newer login stays in the live item and is parked, once, as the
    account's copy instead (ruling R32 for a write of the same account).
    Returns (everything was put back, the new account's renewed login was kept or there was none,
    None when the previous login was written back, else whether the newer login left live was parked)."""
    restored = kept = True
    newer_parked = None  # type: Optional[bool]
    try:
        try:
            current = kc.read(LIVE_SERVICE, p.user)
        except KeychainError:
            current = None
        newer = _newer_of_previous(current, previous_login)
        if newer is not None:
            identity = written_identity if _matches(written_identity, newer) else identity_back
            newer_parked = _park_quietly(kc, newer, identity)
        else:
            kept = _keep_renewed(kc, current, previous_login, written, written_identity)
            item = dict(current if isinstance(current, dict) else live)
            item["claudeAiOauth"] = previous_login
            kc.write(LIVE_SERVICE, p.user, item)
    except Exception:
        restored = False
    if identity_back is not _UNTOUCHED:
        try:
            _wait_for_claude_json(p, sleep)
            _set_identity(p, identity_back)
        except Exception:
            restored = False
    return restored, kept, newer_parked


_RESTORE_FAILED = ("the switch failed and restoring the previous login also failed: Claude Code may be "
                   "signed in to the wrong account or to none")
_RENEWAL_LOST = ("; the login Claude Code renewed for the new account meanwhile could not be parked: "
                 "sign that account in again (acct login)")
_PREVIOUS_BACK = ("the previous login is back in place", "the previous login and identity are back in place")
_NEWER_KEPT = ("a newer login of the account signed in before is kept instead of the previous one",
               "a newer login of the account signed in before is kept instead of the previous one, and the "
               "previous identity is back")
_NEWER_UNPARKED = ("; the newer login kept in place could not be parked: the watcher parks it while that "
                   "account is in use")


def _restore_or_raise(p: Paths, kc, live: dict, previous_login: dict, identity_back: Any, sleep,
                      written: dict, written_identity: Optional[dict], failure: str,
                      identity_too: bool = False) -> SwapError:
    """Run `_restore`; raise SwapError when it failed, else return the SwapError to raise: `failure`,
    then what is in place now (with the identity when `identity_too`)."""
    restored, kept, newer_parked = _restore(p, kc, live, previous_login, identity_back, sleep, written,
                                            written_identity)
    suffix = ("" if kept else _RENEWAL_LOST) + (_NEWER_UNPARKED if newer_parked is False else "")
    if not restored:
        raise SwapError(_RESTORE_FAILED + suffix, retry=False) from None
    in_place = (_PREVIOUS_BACK if newer_parked is None else _NEWER_KEPT)[identity_too]
    return SwapError(failure + "; " + in_place + suffix, retry=False)


def write_live(p: Paths, kc, login: dict, identity: Optional[dict], sleep=time.sleep, *,
               live: Optional[dict] = None, now: Optional[int] = None) -> None:
    """Steps 9-11: put `login` into Claude Code's keychain item (only `claudeAiOauth` changes) and,
    unless `identity` is None, `identity` into .claude.json. On a failure the previous login (and
    identity) are put back and SwapError(retry=False) is raised.

    `live` is the live item as just read (switch_to passes the one it compared); None reads it here.
    `now` numbers the backup of .claude.json; None takes the clock."""
    if not _parkable(login):
        raise SwapError("the new login has no refresh token or account id; nothing was changed", retry=False)
    if identity is not None and not _matches(identity, login):
        raise SwapError("the new identity belongs to another account; nothing was changed", retry=False)
    if live is None:
        live = _read_live(p, kc)
    previous_login = live["claudeAiOauth"]
    previous_identity = _UNTOUCHED
    if identity is not None:
        previous_identity = _claude_json_or_refuse(p).get("oauthAccount", _ABSENT)
    stamp = int(time.time()) if now is None else now

    item = dict(live)
    item["claudeAiOauth"] = login
    try:
        kc.write(LIVE_SERVICE, p.user, item)                                       # step 9
    except Exception:
        raise _restore_or_raise(p, kc, live, previous_login, _UNTOUCHED, sleep, login, identity,
                                "Claude Code's keychain item could not be written") from None
    if identity is None:
        return
    try:
        _put_identity(p, identity, stamp, sleep)                                   # step 10
    except _IdentityFailed as failure:
        identity_back = previous_identity if failure.written else _UNTOUCHED
        if failure.kept_out:
            raise _restore_or_raise(p, kc, live, previous_login, identity_back, sleep, login, identity,
                                    "the new identity did not stay in .claude.json", identity_too=True) from None
        raise _restore_or_raise(p, kc, live, previous_login, identity_back, sleep, login, identity,
                                "the new identity could not be written to .claude.json") from None


# --------------------------------------------------------------------------- parking

def _free_name(s: Settings, email: str) -> str:
    """The email's part before "@", lower-cased and cut to fit the name rule; a number appended if taken."""
    base = _NOT_NAME_CHARS.sub("", email.split("@", 1)[0].lower()).lstrip("_-")[:12] or DEFAULT_NAME
    taken = {a.name for a in s.accounts}
    if base not in taken:
        return base
    for n in itertools.count(2):
        candidate = base[:12 - len(str(n))] + str(n)
        if candidate not in taken:
            return candidate


def _label_for(subscription: Any) -> str:
    text = subscription if isinstance(subscription, str) else ""
    return LABELS.get(text, text.capitalize())


def _write_parked(kc, login: dict, identity: Optional[dict]) -> None:
    """Park `login` under its account with `identity`, or, when None, the identity already parked
    (when it belongs to the login). Raises KeychainError."""
    uuid = login["accountUuid"]
    if identity is None:
        old = kc.read(PARK_SERVICE, uuid)
        old_identity = old.get("oauthAccount") if isinstance(old, dict) else None
        identity = old_identity if _matches(old_identity, login) else None
    kc.write(PARK_SERVICE, uuid, {"claudeAiOauth": login, "oauthAccount": identity, "parkedAt": _parked_at()})


def park(p: Paths, kc, s: Settings, login: dict, identity: Optional[dict],
         name: Optional[str] = None, label: Optional[str] = None) -> Account:
    """Add or refresh a parked login. `login` must be a login that was just read successfully.

    Known account: its parked item gets `login`, `identity` (or, when None, the identity already
    parked) and a new `parkedAt`; `name` and `label` are ignored; returns that Account.
    New account: needs `identity`; appended last as `name` (or one derived from the email) with
    `label` (or one from `subscriptionType`). Raises ValueError before any write when something
    is missing; KeychainError when the keychain fails."""
    if not _parkable(login):
        raise ValueError("a login without a refresh token or account id is never parked")
    if identity is not None and not _matches(identity, login):
        raise ValueError("the identity belongs to another account than the login")
    uuid = login["accountUuid"]
    known = _owner(s, login)
    if known is not None:
        _write_parked(kc, login, identity)
        return known
    if identity is None:
        raise ValueError("a new account needs its identity (oauthAccount)")
    email = identity.get("emailAddress")
    if not isinstance(email, str) or not email:
        raise ValueError("the identity has no email address")
    if name is None:
        name = _free_name(s, email)
    else:
        store.check_name(s, name)
    if label is None:
        label = _label_for(login.get("subscriptionType"))
    kc.write(PARK_SERVICE, uuid, {"claudeAiOauth": login, "oauthAccount": identity, "parkedAt": _parked_at()})
    account = Account(name=name, email=email, uuid=uuid, label=label)
    s.accounts.append(account)
    return account


def _park_live(p: Paths, kc, s: Settings, login: dict, identity: Optional[dict], name: str) -> None:
    try:
        park(p, kc, s, login, identity)
    except (KeychainError, ValueError):
        raise SwapError("could not park the signed-in login of %s; nothing was swapped" % name,
                        retry=False) from None


# --------------------------------------------------------------------------- switch_to

def usable_parked(item: Any, uuid: str) -> bool:
    """Whether a parked item holds what a switch to its account needs (step 1): a login with a refresh
    token and `uuid` as its account id, and the identity of that same account."""
    login = _login_of(item)
    return _parkable(login) and login["accountUuid"] == uuid and _matches(item.get("oauthAccount"), login)


def _parked_for_switch(kc, target: Account) -> Tuple[dict, dict]:
    """Step 1: the target's parked login and identity, refused unless both are usable."""
    try:
        item = kc.read(PARK_SERVICE, target.uuid)
    except KeychainError:
        raise SwapError("the parked login of %s could not be read; try again later" % target.name,
                        retry=True) from None
    login = _login_of(item)
    if not _parkable(login) or login["accountUuid"] != target.uuid:
        raise SwapError("%s has no usable parked login; sign in again (acct login %s)" % (target.name, target.name),
                        retry=False)
    identity = item.get("oauthAccount")
    if not _matches(identity, login):
        raise SwapError("the parked login of %s has no matching identity; sign in again (acct login %s)"
                        % (target.name, target.name), retry=False)
    return login, identity


_RENEWING = "Claude Code is renewing its login; try again later"


def _renewing(p: Paths) -> bool:
    return (p.claude_dir / REFRESH_LOCK).exists()


def _wait_for_renewal(p: Paths, sleep) -> bool:
    """Step 5: wait while Claude Code holds its renewal lock; still held after 20 s: retry later.
    Returns whether the lock was there at all."""
    steps = 0
    while _renewing(p):
        if steps >= REFRESH_WAIT_STEPS:
            raise SwapError(_RENEWING, retry=True)
        sleep(REFRESH_WAIT_STEP)
        steps += 1
    return steps > 0


def _due_for_renewal(login: dict, now: int, lock_seen: bool) -> bool:
    """Step 6: whether the live access token is about to be renewed, so parking it now would park a
    login that is replaced a moment later. An unknown end counts as due; a token that has already
    ended is due only while Claude Code was seen renewing it (an idle session renews only when used)."""
    expires_ms = _whole(login.get("expiresAt"))
    if expires_ms is None or expires_ms <= 0:
        return True
    if expires_ms <= now * 1000:
        return lock_seen
    return expires_ms - now * 1000 < RENEWAL_MARGIN * 1000


def _record(p: Paths, st: State, source: str, target: Account, reason: str, now: int) -> dict:
    """Step 12."""
    readings.mark_stale(p)
    st.active = target.name
    st.hold_back = reason == "manual"
    if reason != "manual":
        st.last_auto_switch_at = now
    st.notified.pop("all-out", None)
    limits = readings.read_limits(p, target.email, now)
    entry = {"at": now, "from": source, "to": target.name, "reason": reason,
             "target_before": {"p5": limits.p5, "p7": limits.p7}}
    st.last_switch = entry
    st.pending_cost = {"at": now, "to": target.name}
    store.append_switch(p, entry)
    return entry


def switch_to(p: Paths, kc, s: Settings, st: State, name: str, reason: str, now: int,
              at_wall: bool = False, sleep=time.sleep, clock=None) -> dict:
    """Make `name` the signed-in account. Returns the switch-log entry, or {"noop": True, "at", "to"}
    when it already is. Raises SwapError, and store.UnknownAccount for a name not in `s`.
    The switch is recorded at the time `clock()` gives once the swap is done (never before `now`);
    without a clock, at `now`. The wait before `continue`, pacing and the time "can spend paid
    credits" is not believed are counted from it."""
    target = store.account(s, name)
    target_login, target_identity = _parked_for_switch(kc, target)                # step 1
    for _ in range(SWAP_ROUNDS):
        live = _read_live(p, kc)                                                   # step 2
        live_login = live["claudeAiOauth"]
        live_identity = _identity_for(_claude_json_or_refuse(p), live_login)
        if live_login.get("accountUuid") == target.uuid:                           # step 3
            _park_live(p, kc, s, live_login, live_identity, name)
            st.active = name
            return {"noop": True, "at": now, "to": name}
        source = _owner(s, live_login)                                             # step 4
        if source is None:
            raise SwapError("the signed-in login belongs to an account this tool does not know; "
                            'try "acct use" again in a moment', retry=False)
        lock_seen = _wait_for_renewal(p, sleep)                                    # step 5
        if not at_wall and _due_for_renewal(live_login, now, lock_seen):          # step 6
            raise SwapError("the signed-in login of %s is due for renewal; try again once Claude Code has "
                            "renewed it" % source.name, retry=True)
        _park_live(p, kc, s, live_login, live_identity, source.name)               # step 7
        try:                                                                       # step 8
            again = kc.read(LIVE_SERVICE, p.user)
        except KeychainError:
            raise SwapError("Claude Code's keychain item could not be read; try again later", retry=True) from None
        if _login_of(again) != live_login or "keychainOverflow" in again:
            continue
        if _renewing(p):                    # a renewal began after step 5: nothing written but the park
            raise SwapError(_RENEWING, retry=True)
        write_live(p, kc, target_login, target_identity, sleep, live=again, now=now)   # steps 9-11
        done = now if clock is None else max(now, int(clock()))
        return _record(p, st, source.name, target, reason, done)                   # step 12
    raise SwapError("the signed-in login kept changing; nothing was swapped, try again later", retry=True)


# --------------------------------------------------------------------------- adoption and checks

def adopt_live(p: Paths, kc, s: Settings, st: State, now: int, live: Any = _UNTOUCHED) -> Optional[str]:
    """Make the state follow the signed-in login, e.g. after a /login by hand. Returns None (nothing to
    do, or an unknown login whose identity is not in .claude.json yet), "known:<name>" (state now
    names that account) or "added:<name>" (parked as a new last account, now active). Either way a
    hand login is the owner's choice, so the state holds back as after `acct use`. Never swaps.
    `live` is the live item as just read by the caller; left out, it is read here. A KeychainError
    is raised as is."""
    if live is _UNTOUCHED:
        live = kc.read(LIVE_SERVICE, p.user)
    login = _login_of(live)
    if not _parkable(login) or "keychainOverflow" in live:
        return None
    active = next((a for a in s.accounts if a.name == st.active), None)
    if active is not None and active.uuid == login["accountUuid"]:
        return None
    try:
        identity = _identity_for(_read_claude_json(p), login)
    except (OSError, ValueError):
        identity = None
    known = _owner(s, login)
    if known is not None:
        park(p, kc, s, login, identity)
        st.active = known.name
        st.hold_back = True
        return "known:" + known.name
    if identity is None or not isinstance(identity.get("emailAddress"), str) or not identity["emailAddress"]:
        return None
    added = park(p, kc, s, login, identity)
    st.active = added.name
    st.hold_back = True
    return "added:" + added.name


def record_hand_login(p: Paths, s: Settings, st: State, name: str, previous: Optional[str], now: int) -> dict:
    """The books after `adopt_live` took a login made by hand; the watcher and `acct use`/`acct lock`
    both keep them through this. Readings so far were made under the previous login (stale marks); the
    owner chose this account by hand, so it is looked at afresh, not through what was last known about
    it (its out-until and last-seen numbers go: if it really is at a limit, the next request stops and
    the wall rule takes over); and the hand login goes into the switch log. Returns the log entry."""
    readings.mark_stale(p)
    st.out_until.pop(name, None)
    account = next((a for a in s.accounts if a.name == name), None)
    if account is not None:
        readings.forget_limits(p, account.email)
    entry = {"at": now, "from": previous, "to": name, "reason": "hand-login"}
    st.last_switch = entry
    store.append_switch(p, entry)
    return entry


def storage_check(p: Paths, kc) -> List[str]:
    """Problems with how Claude Code stores its login, one short line each; [] when all is as expected.
    No line carries a value from the keychain item."""
    problems = []
    try:
        live = kc.read(LIVE_SERVICE, p.user)
    except KeychainError:
        problems.append("Claude Code's keychain item cannot be read")
    else:
        if isinstance(live, dict) and "keychainOverflow" in live:
            problems.append("Claude Code's keychain item uses overflow sections")
        login = _login_of(live)
        if login is None:
            problems.append("Claude Code's keychain item holds no claudeAiOauth login")
        else:
            for key in REQUIRED_LOGIN_KEYS:
                if login.get(key) in (None, ""):
                    problems.append("Claude Code's stored login has no %s" % key)
    try:
        data = _read_claude_json(p)
    except (OSError, ValueError):
        problems.append(".claude.json cannot be read as a JSON object")
    else:
        identity = data.get("oauthAccount")
        if not (isinstance(identity, dict) and identity.get("accountUuid")):
            problems.append(".claude.json has no oauthAccount.accountUuid")
    return problems


def read_parked(kc, s: Settings) -> Dict[str, Any]:
    """Each account's parked item by accountUuid (None when there is none); an item that cannot be
    read is left out."""
    items = {}
    for account in s.accounts:
        try:
            items[account.uuid] = kc.read(PARK_SERVICE, account.uuid)
        except KeychainError:
            continue
    return items


def login_ends(kc, s: Settings, items: Optional[Dict[str, Any]] = None) -> Dict[str, int]:
    """When each account's parked login ends (epoch seconds). An account with no parked item, no
    `refreshTokenExpiresAt`, or an item that cannot be read is left out. `items` are the parked items
    as `read_parked` gives them; left out, they are read here."""
    if items is None:
        items = read_parked(kc, s)
    ends = {}
    for account in s.accounts:
        login = _login_of(items.get(account.uuid))
        ms = _whole(login.get("refreshTokenExpiresAt")) if login is not None else None
        if ms is not None:
            ends[account.name] = ms // 1000
    return ends


def put_identity_back(p: Paths, account: Account, live: Any, parked_item: Any, sleep=time.sleep) -> bool:
    """After a switch: when `live` (the live item) holds a login of `account` but .claude.json names
    another account (a running session wrote its own identity back after the swap checked), write the
    identity parked with `account` (from `parked_item`) back with the swap's own writer. Returns
    whether it wrote. An unreadable .claude.json, or no usable parked identity, is nothing to do.
    Raises OSError or ValueError when the write fails."""
    login = _login_of(live)
    if login is None or login.get("accountUuid") != account.uuid:
        return False
    try:
        current = _read_claude_json(p).get("oauthAccount")
    except (OSError, ValueError):
        return False
    uuid = current.get("accountUuid") if isinstance(current, dict) else None
    identity = parked_item.get("oauthAccount") if isinstance(parked_item, dict) else None
    if not uuid or uuid == account.uuid or not _matches(identity, login):
        return False
    _wait_for_claude_json(p, sleep)
    _set_identity(p, identity)
    return True


def park_renewed(p: Paths, kc, s: Settings, account: Account, live: Any, parked_item: Any) -> bool:
    """Keep the parked copy of the account in use current. When Claude Code renews a login, both its
    tokens change and every older copy is dead; so when `live` (the live item) holds a login of
    `account` that differs from the one in `parked_item` (its parked item), park the live one with the
    identity already parked. Returns whether it parked. Raises ValueError (a login `park` refuses)
    and KeychainError."""
    login = _login_of(live)
    if login is None or "keychainOverflow" in live or login.get("accountUuid") != account.uuid:
        return False
    if _login_of(parked_item) == login:
        return False
    old_identity = parked_item.get("oauthAccount") if isinstance(parked_item, dict) else None
    park(p, kc, s, login, old_identity if _matches(old_identity, login) else None)
    return True
