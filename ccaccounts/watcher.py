"""The watcher: the only thing that switches accounts by itself.

Every few seconds `tick` reads what the status bar saved (numbers per account, sessions and their
transcripts), asks `rules.decide` what to do, carries it out through `swap`, and types `continue`
into cmux panes that were stalled on a usage limit. `run` is the loop around it.

Whose stall is it (`stall_owner`)? A request made in the first seconds after a swap can still be
answered by the previous account, at its wall, so time alone would blame the new account. In order:
its reset time is the 5-hour or week reset on record of exactly one account; else the `out_until`
of exactly one account; else it happened at or after the last switch (or there was none): the
active account; else nobody (a pane still waiting from before the switch).

`continue` is typed only into a session that still has a current record, is still the one in its
pane (no other record on that surface seen as late or later), is still stopped at a limit (the
queued stop or a newer one, which the entry then follows with its tries), not within 35 s of a
switch, only while the account in use is not out and cannot spend paid credits, and only through
`panes.continue_pane`, which refuses a pane that is working, has text in its input line or keeps
the limit menu open. Each stall is queued at most once (the key `cont:<session_id>:<at>` in
`State.notified` records it) and each session has at most one queue entry.

Keys of `State.notified` (value: epoch seconds when set). "Once" always means one of these:
    version-check-at                    last time the Claude Code version was read
    version:<version>                   "login storage unchanged" told
    auto-off-version:<version>          "automatic switching is off" told for that version
    relogin:<name>:<ends>               "Re-login needed" told
    login7:<name>:<ends>, login2:...    "Login of <name> ends in ..." told (7 days, 2 days)
    locked-limit:<name>:<resets_at>     "Locked account <name> is at its limit" told
    paid-usage:<name>                   "... taken out of automatic use" told; dropped once the account
                                        is no longer paused for paid usage (acct resume)
    can-spend:<name>                    a locked / auto-off account can spend, told; dropped when it no
                                        longer can or is no longer active
    retry-since:<name>, retry-told:<name>   first retryable failure of the switch to <name>, and the
                                        "keeps failing" notice; dropped when no retry is pending
    retry-said:<name>:<message>         that retry was logged (once per episode and message)
    all-out                             "All accounts are out" told; dropped when one is back
    cont:<session_id>:<at>              that stall was queued for `continue` or reported; pruned after 24 h
    version-unreadable                  "Claude Code's version could not be read" told; dropped when it reads
    unsent:<key>                        the notice of <key> could not be sent and that was logged; pruned
                                        after 300 s, so a notice that keeps failing is logged that often

A once-only key is set only when its notification went out: a failed one is tried again on the next
tick. `State.failed_sends` counts the notifications that failed in a row and stops at three (so a
closed cmux does not rewrite the state file every tick); from three on, the status bar's note says
"cmux unreachable" until one goes out or a pane answers.

With automatic switching off (`Settings.auto`) nothing is queued and nothing is typed (Ruling R24);
adopting a hand login, parking a renewed login, the notifications and the status bar file go on.
"""
import contextlib
import copy
import fcntl
import math
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

from ccaccounts import panes, readings, rules, store, swap
from ccaccounts.keychain import KeychainError, SecurityKeychain
from ccaccounts.paths import LIVE_SERVICE, Paths
from ccaccounts.readings import Limits, Session, Stall
from ccaccounts.rules import AccountView, Snapshot
from ccaccounts.store import Account, Settings, State

TITLE = "Claude accounts"
DAY = 86400
VERSION_CHECK_EVERY = 1800
CONTINUE_DELAY = 35          # after a swap, before `continue` is typed
TYPED_RECHECK = 45           # after typing, look at the pane again
WORKING_RECHECK = 15
HELD_RECHECK = 15            # the account in use cannot take the request yet: look again
MAX_TRIES = 2
RESET_GRACE = 60             # after a reset Claude Code normally carries on by itself
UNKNOWN_RESET_OUT = 3600     # a limit stop that names no reset time: out for an hour
COST_DELAY = 600             # the target's numbers this long after a switch go to the switch log
RETRY_NOTICE_AFTER = 300
CONT_KEY_TTL = DAY
DAMAGED_NOTICE_EVERY = 3600
FAILING_NOTICE_EVERY = 3600  # "The account watcher is failing", while every tick raises
SPEND_SETTLE = 120           # after a switch, "can spend paid credits" is unknown this long (Ruling R25)
IDENTITY_RECHECK = 120       # after a switch, the identity in .claude.json is checked this long
STORAGE_CHECK_BEFORE_SWITCH = 60   # an automatic switch runs the version check when it is older than this
UNSENT_LOG_EVERY = 300       # a once-only notice that could not be sent is logged at most this often
LOGIN_NOTICE_DAYS = (7, 2)   # notice stages, least urgent first
LOCK_TIMEOUT = 10.0          # waiting for the store lock

LOG_FILE = "watcher.log"
RUN_LOCK_FILE = "watcher.lock"
LOG_LIMIT = 1024 * 1024

_PANE_PROBLEMS = {
    "skipped-input": "its input line is not empty",
    "menu": "the limit menu did not close",
    "gone": "the pane is gone or cmux failed",
}
# What a token or a keychain item written as hex looks like; never written to the log.
_SECRET_LIKE = re.compile(r"sk-ant-[A-Za-z0-9_-]+|[0-9a-fA-F]{64,}")

# When "Account files are damaged" was last told. The state file cannot be read then, so this lives
# in memory (per watcher process).
_damaged_notified_at = None  # type: Optional[int]
# When "The account watcher is failing" was last told; None after a tick that ran through.
_failing_notified_at = None  # type: Optional[int]


# --------------------------------------------------------------------------- whose stall

def _switched_at(st: State) -> int:
    """Time of the last switch (automatic, by hand or adopted); 0 when there was none."""
    at = st.last_switch.get("at") if isinstance(st.last_switch, dict) else None
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        return 0
    return int(at)


def _can_spend(p: Paths, st: State, now: int) -> Optional[bool]:
    """`readings.can_spend`, except that it is unknown (None) for SPEND_SETTLE seconds after a switch:
    the swap removes Claude Code's note, and a late answer to the previous account can write it back."""
    switched = _switched_at(st)
    if switched and now - switched < SPEND_SETTLE:
        return None
    return readings.can_spend(p)


def stall_owner(stall: Stall, s: Settings, st: State, limits: Dict[str, Limits]) -> Optional[str]:
    """The account whose wall `stall` is, or None for a pane still waiting from before the last
    switch. `limits` holds `read_limits` per account name. See the module docstring for the rules."""
    if stall.resets_at:
        names = [a.name for a in s.accounts
                 if a.name in limits and stall.resets_at in (limits[a.name].t5, limits[a.name].t7)]
        if len(names) == 1:
            return names[0]
        names = [a.name for a in s.accounts if st.out_until.get(a.name) == stall.resets_at]
        if len(names) == 1:
            return names[0]
    if stall.at >= _switched_at(st):
        return st.active
    return None


# --------------------------------------------------------------------------- snapshot

def _superseded(sessions: List[Session]) -> Set[str]:
    """Sessions that are no longer the one in their pane: another session record has the same
    surface and was seen at the same time or later (after /clear, /resume or a new claude there).
    A tie counts as superseded: the pane's session cannot be told, so nothing is typed."""
    return {a.session_id for a in sessions
            if a.surface and any(b is not a and b.surface == a.surface and b.seen_at >= a.seen_at
                                 for b in sessions)}


@dataclass
class _Seen:
    """What the files say at the start of a tick."""
    sessions: List[Session]
    waiting: List[Stall]        # every session whose last answer is still a limit stop
    current: List[Stall]        # those whose limit has not lifted yet: walls
    limits: Dict[str, Limits]   # by account name
    superseded: Set[str]        # session ids no longer in their pane: never queued


def _look(p: Paths, s: Settings, now: int) -> _Seen:
    sessions = readings.read_sessions(p, now)
    return _Seen(
        sessions=sessions,
        waiting=readings.find_stalls(sessions, now, include_passed=True),
        current=readings.find_stalls(sessions, now),
        limits={a.name: readings.read_limits(p, a.email, now) for a in s.accounts},
        superseded=_superseded(sessions),
    )


def _views(s: Settings, st: State, limits: Dict[str, Limits]) -> List[AccountView]:
    return [AccountView(name=a.name,
                        eligible=not a.paused and a.name not in st.relogin,
                        out_until=st.out_until.get(a.name, 0),
                        p5=limits[a.name].p5 or 0,
                        p7=limits[a.name].p7 or 0)
            for a in s.accounts]


def _snapshot(p: Paths, seen: _Seen, s: Settings, st: State, now: int) -> Tuple[Snapshot, List[Stall]]:
    mine = [x for x in seen.current
            if st.active is not None and stall_owner(x, s, st, seen.limits) == st.active]
    snap = Snapshot(
        now=now,
        accounts=_views(s, st, seen.limits),
        active=st.active or "",
        auto=s.auto,
        lock=s.lock,
        hold_back=st.hold_back,
        last_auto_switch_at=st.last_auto_switch_at,
        active_stalled=bool(mine),
        active_can_spend=_can_spend(p, st, now) is True,
        any_warm_cache=any(x.cache_expires_at > now for x in seen.sessions),
        th5=s.th5,
        th7=s.th7,
    )
    return snap, mine


def snapshot(p: Paths, kc, s: Settings, st: State, now: int) -> Tuple[Snapshot, List[Stall]]:
    """What the rules need, and the active account's current walls. Everything comes from files;
    `kc` is not read."""
    return _snapshot(p, _look(p, s, now), s, st, now)


# --------------------------------------------------------------------------- small helpers

def _send(cmux, body: str) -> bool:
    """One notification; False when it did not go out. Never raises."""
    try:
        return bool(cmux.notify(TITLE, body))
    except Exception:
        return False


def _clock_text(at: int, now: int) -> str:
    """Local HH:MM, with the weekday when it is a day or more away."""
    return time.strftime("%H:%M" if at - now < DAY else "%a %H:%M", time.localtime(at))


def _days_text(seconds: int) -> str:
    days = max(1, math.ceil(seconds / DAY))
    return "1 day" if days == 1 else "%d days" % days


def _is_entry(entry) -> bool:
    """A continue-queue entry with the fields and types this module writes."""
    if not isinstance(entry, dict):
        return False
    for key, kinds in (("surface", str), ("transcript", str), ("session_id", str),
                       ("at", int), ("due", (int, float)), ("tries", int)):
        if not isinstance(entry.get(key), kinds) or isinstance(entry.get(key), bool):
            return False
    return True


def _claude_version(claude_bin: str) -> str:
    """First word of `<claude_bin> --version`; "" when it cannot be run or says nothing."""
    try:
        done = subprocess.run([claude_bin, "--version"], capture_output=True, text=True, timeout=20,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    words = (done.stdout or "").split()
    return words[0] if done.returncode == 0 and words else ""


# --------------------------------------------------------------------------- tick

def tick(p: Paths, kc, cmux, now: int, claude_version: Optional[Callable[[], str]] = None, *,
         sleep=time.sleep, clock: Optional[Callable[[], float]] = None) -> List[str]:
    """One round of the watcher under the store lock. Returns one line per thing it did.
    `claude_version` returns Claude Code's version (default: `<claude_bin> --version`); `sleep` is
    used for every wait inside a swap or while typing; `clock` gives the time a swap ended (None:
    `now`), from which the wait before `continue` is counted."""
    global _damaged_notified_at
    try:
        with store.locked(p, timeout=LOCK_TIMEOUT):
            try:
                s = store.load_settings(p)
                st = store.load_state(p)
            except ValueError as error:
                return _damaged(cmux, str(error), now)
            _damaged_notified_at = None
            return _Tick(p, kc, cmux, now, s, st, claude_version, sleep, clock).run()
    except store.StoreBusy:
        return ["store busy, skipped"]


def _damaged(cmux, message: str, now: int) -> List[str]:
    """A settings or state file cannot be read: touch nothing, tell once per hour."""
    global _damaged_notified_at
    line = "Account files are damaged: %s" % message
    lines = [line]
    if _damaged_notified_at is None or now - _damaged_notified_at >= DAMAGED_NOTICE_EVERY:
        _damaged_notified_at = now
        if not _send(cmux, line):
            lines.append("notify failed: " + line)
    return lines


def _failing(cmux, now: int) -> List[str]:
    """A tick raised: tell once per hour while it keeps raising (the state may be what fails, so the
    time lives in memory, like the damaged-file notice)."""
    global _failing_notified_at
    if _failing_notified_at is not None and now - _failing_notified_at < FAILING_NOTICE_EVERY:
        return []
    _failing_notified_at = now
    body = "The account watcher is failing: see watcher.log"
    return [("notified: " if _send(cmux, body) else "notify failed: ") + body]


def _ticked() -> None:
    global _failing_notified_at
    _failing_notified_at = None


class _Tick:
    """The steps of one tick, in order (see `run`). Holds the loaded settings and state."""

    def __init__(self, p: Paths, kc, cmux, now: int, s: Settings, st: State,
                 claude_version: Optional[Callable[[], str]], sleep,
                 clock: Optional[Callable[[], float]] = None) -> None:
        self.p, self.kc, self.cmux, self.now = p, kc, cmux, now
        self.s, self.st = s, st
        self.claude_version = claude_version
        self.sleep = sleep
        self.clock = clock
        self.tried = set()  # type: Set[str]
        self.lines = []  # type: List[str]
        self.action = None  # type: Optional[rules.Action]
        self._saved = (copy.deepcopy(s), copy.deepcopy(st))

    def run(self) -> List[str]:
        self.check_version()                       # 1
        try:
            live = self.kc.read(LIVE_SERVICE, self.p.user)
            self.adopt(live)                       # 2
        except KeychainError as error:
            # We do not know who is signed in: nothing else is safe to do.
            self.say("keychain: %s; rest of the tick skipped" % error)
            self.save()
            return self.lines
        parked = swap.read_parked(self.kc, self.s)
        self.park_renewed(live, parked)            # 2
        self.check_identity(live, parked)          # 2
        ends = self.check_logins(parked)           # 3
        seen = _look(self.p, self.s, self.now)
        self.mark_walls(seen)                      # 4
        self.decide_and_act(seen)                  # 5
        self.note_returns(seen)                    # 6
        self.queue_after_reset(seen)               # 6
        self.queue_stragglers(seen)
        self.work_queue(seen)                      # 7
        self.log_cost()                            # 8
        self.finish(ends)                          # 9
        return self.lines

    # --- output and saving -------------------------------------------------------------

    def say(self, line: str) -> None:
        self.lines.append(line)

    def send(self, body: str) -> bool:
        """One notification. Counts the sends that failed in a row (the status bar says "cmux
        unreachable" from store.CMUX_UNREACHABLE_AFTER on); a success sets the count back."""
        sent = _send(self.cmux, body)
        self.cmux_reached(sent)
        return sent

    def cmux_reached(self, reached: bool) -> None:
        """The count stops rising at store.CMUX_UNREACHABLE_AFTER: while cmux stays closed the state
        stays as loaded, so it is not saved on every tick."""
        count = self.st.failed_sends
        count = count if isinstance(count, int) and not isinstance(count, bool) else 0
        if reached:
            self.st.failed_sends = 0
        elif count < store.CMUX_UNREACHABLE_AFTER:
            self.st.failed_sends = count + 1

    def notify(self, body: str) -> bool:
        sent = self.send(body)
        self.say(("notified: " if sent else "notify failed: ") + body)
        return sent

    def notify_once(self, key: str, body: str, also: Iterable[str] = ()) -> bool:
        """Tell `body` unless `key` is set. The key (and the keys in `also`) is set only once the
        notification went out: a failed one is tried again on the next tick, and logged at most once
        per UNSENT_LOG_EVERY seconds. Returns whether it is told by now."""
        if key in self.st.notified:
            return True
        if key in self.tried:                   # one try per tick
            return False
        self.tried.add(key)
        if self.send(body):
            for done in [key] + list(also):
                self.st.notified[done] = self.now
            self.st.notified.pop("unsent:" + key, None)
            self.say("notified: " + body)
            return True
        unsent = "unsent:" + key
        if self.now - self.st.notified.get(unsent, self.now - UNSENT_LOG_EVERY) >= UNSENT_LOG_EVERY:
            self.st.notified[unsent] = self.now
            self.say("notify failed: " + body)
        return False

    def save(self) -> None:
        """Write settings and state, each only when it changed since it was loaded or last saved."""
        saved_s, saved_st = self._saved
        if self.s != saved_s:
            store.save_settings(self.p, self.s)
        if self.st != saved_st:
            store.save_state(self.p, self.st)
        self._saved = (copy.deepcopy(self.s), copy.deepcopy(self.st))

    # --- helpers -----------------------------------------------------------------------

    def account(self, name: Optional[str]) -> Optional[Account]:
        return next((a for a in self.s.accounts if a.name == name), None)

    def owner(self, stall: Stall, seen: _Seen) -> Optional[str]:
        return stall_owner(stall, self.s, self.st, seen.limits)

    def view(self, name: str, seen: _Seen) -> Optional[AccountView]:
        return next((v for v in _views(self.s, self.st, seen.limits) if v.name == name), None)

    def typing_from(self) -> int:
        """Nothing is typed within CONTINUE_DELAY seconds of any switch."""
        return _switched_at(self.st) + CONTINUE_DELAY

    def queue(self, stalls: Iterable[Stall], due_of: Callable[[Stall], int], seen: _Seen) -> None:
        """Queue `continue` for every stall not queued before, at most one entry per session, never
        for a session that is no longer the one in its pane. A stall outside cmux gets one notice.
        With automatic switching off nothing is queued (Ruling R24): the tool types nothing."""
        queued = {e.get("session_id") for e in self.st.continue_queue if isinstance(e, dict)}
        outside = []
        for x in stalls:
            if x.session_id in queued or x.session_id in seen.superseded:
                continue
            key = "cont:%s:%d" % (x.session_id, x.at)
            if key in self.st.notified:
                continue
            if not x.surface:
                outside.append(key)
                continue
            if not self.s.auto:
                continue
            self.st.notified[key] = self.now
            due = max(due_of(x), self.typing_from())
            self.st.continue_queue.append({"surface": x.surface, "transcript": x.transcript,
                                           "session_id": x.session_id, "at": x.at, "due": due, "tries": 0})
            queued.add(x.session_id)
            self.say("continue queued for session %s in %d s" % (x.session_id, due - self.now))
        if outside:
            # The keys of these stalls are set once the notice went out; until then it is tried again.
            self.notify_once(outside[0], "A session outside cmux is waiting: type continue", also=outside[1:])

    # --- 1: Claude Code version ----------------------------------------------------------

    def check_version(self, force: bool = False) -> None:
        notified = self.st.notified
        if not force and 0 <= self.now - notified.get("version-check-at", 0) < VERSION_CHECK_EVERY:
            return
        notified["version-check-at"] = self.now
        try:
            if self.claude_version is not None:
                version = self.claude_version()
            else:
                version = _claude_version(self.s.claude_bin)
        except OSError:
            version = ""
        if not isinstance(version, str) or not version.strip():
            self.say("Claude Code version could not be read; next try in %d min" % (VERSION_CHECK_EVERY // 60))
            # Without the version the storage check never runs: the owner must know.
            self.notify_once("version-unreadable", 'Claude Code\'s version could not be read: run "acct install"')
            return
        notified.pop("version-unreadable", None)
        notified.pop("unsent:version-unreadable", None)
        version = version.strip()
        if version == self.st.verified_version:
            return
        # An item that cannot be read right now says nothing about how it is stored: check later.
        # (storage_check reports an unreadable item like a wrongly shaped one, so read it here first.)
        try:
            self.kc.read(LIVE_SERVICE, self.p.user)
        except KeychainError:
            self.say("Claude Code %s: its keychain item could not be read; storage checked again in %d min"
                     % (version, VERSION_CHECK_EVERY // 60))
            return
        problems = swap.storage_check(self.p, self.kc)
        if problems:
            self.s.auto = False
            self.say("automatic switching off: Claude Code %s stores its login differently (%s)" % (version, problems[0]))
            self.notify_once("auto-off-version:" + version,
                             "Claude Code updated: automatic switching is off (%s)" % problems[0])
            return
        # Verified once the owner was told; a notice that did not go out is tried at the next check.
        if self.notify_once("version:" + version, "Claude Code %s: login storage unchanged" % version):
            self.st.verified_version = version

    # --- 2: a login made by hand ---------------------------------------------------------

    def adopt(self, live) -> None:
        previous = self.st.active
        adopted = swap.adopt_live(self.p, self.kc, self.s, self.st, self.now, live=live)
        if adopted is None:
            return
        kind, name = adopted.split(":", 1)
        swap.record_hand_login(self.p, self.s, self.st, name, previous, self.now)    # shared with `acct use`
        self.say("adopted the hand login of %s (%s)" % (name, "new account" if kind == "added" else "known account"))
        if kind == "added":
            self.notify("New account %s added last" % name)
        held = self.s.lock
        if held and held != name:
            # Ruling R26: signing in to another account by hand is the owner's choice; a lock left on
            # the old one would say the opposite of what is in use.
            self.s.lock = None
            self.say("lock on %s released: %s was signed in by hand" % (held, name))
            self.notify("Lock on %s released: you signed in to %s" % (held, name))

    def park_renewed(self, live, parked: Dict[str, object]) -> None:
        """Claude Code renewed the login of the account in use: the parked copy is dead, park the new one."""
        account = self.account(self.st.active)
        if account is None:
            return
        try:
            renewed = swap.park_renewed(self.p, self.kc, self.s, account, live, parked.get(account.uuid))
        except (KeychainError, ValueError) as error:
            self.say("the renewed login of %s could not be parked: %s" % (account.name, error))
            return
        if renewed:
            before = parked.get(account.uuid)
            parked[account.uuid] = dict(before if isinstance(before, dict) else {},
                                        claudeAiOauth=live["claudeAiOauth"])   # what is parked now
            self.say("parked the renewed login of %s" % account.name)

    def check_identity(self, live, parked: Dict[str, object]) -> None:
        """For IDENTITY_RECHECK seconds after a switch: a session that wrote its own identity back
        into .claude.json after the swap's checks leaves the login of the account in use beside
        another account's identity. Put the parked identity back."""
        switched = _switched_at(self.st)
        account = self.account(self.st.active)
        if not switched or self.now - switched >= IDENTITY_RECHECK or account is None:
            return
        try:
            put_back = swap.put_identity_back(self.p, account, live, parked.get(account.uuid), self.sleep)
        except (OSError, ValueError) as error:
            self.say("the identity of %s could not be put back: %s" % (account.name, type(error).__name__))
            return
        if put_back:
            self.say("identity put back for %s" % account.name)

    # --- 3: when logins end --------------------------------------------------------------

    def check_logins(self, parked: Optional[Dict[str, object]] = None) -> Dict[str, int]:
        ends = swap.login_ends(self.kc, self.s, parked)
        st = self.st
        for a in self.s.accounts:
            end = ends.get(a.name)
            if end is None:
                continue
            if end <= self.now:
                if a.name not in st.relogin:
                    st.relogin.append(a.name)
                    self.say("the login of %s has ended" % a.name)
                self.notify_once("relogin:%s:%d" % (a.name, end), "Re-login needed: %s (acct login %s)" % (a.name, a.name))
                continue
            if a.name in st.relogin:
                st.relogin.remove(a.name)
                self.say("%s is signed in again" % a.name)
            stages = [days for days in LOGIN_NOTICE_DAYS if end - self.now <= days * DAY]
            if not stages:
                continue
            keys = ["login%d:%s:%d" % (days, a.name, end) for days in stages]
            # One notice for the most urgent stage reached, even when two stages are reached at once.
            self.notify_once(keys[-1], "Login of %s ends in %s (%s): acct login %s" % (
                a.name, _days_text(end - self.now), time.strftime("%Y-%m-%d %H:%M", time.localtime(end)), a.name),
                also=[k for k in keys[:-1] if k not in st.notified])
        return ends

    # --- 4: walls ------------------------------------------------------------------------

    def mark_walls(self, seen: _Seen) -> None:
        st, active = self.st, self.st.active
        mine = []
        for x in seen.current:
            owner = self.owner(x, seen)
            if owner is None:
                continue
            if owner == active:
                mine.append(x)
            old = st.out_until.get(owner, 0)
            if x.resets_at:
                until = x.resets_at
            elif owner != active:
                continue
            elif x.at:
                until = x.at + UNKNOWN_RESET_OUT          # fixed by the stop: never moves later
            else:
                # A stop with no time either: an hour from when it is first seen, not pushed on.
                until = self.now + UNKNOWN_RESET_OUT if old <= self.now else old
            if until <= self.now:
                continue
            if until > old:
                st.out_until[owner] = until
                if old <= self.now:
                    self.say("%s is at a limit until %s" % (owner, _clock_text(until, self.now)))
        if mine and self.s.lock is not None:
            # Locked: behave like plain Claude Code, which carries on by itself at the reset.
            for x in mine:
                self.notify_once("locked-limit:%s:%d" % (active, x.resets_at),
                                 "Locked account %s is at its limit" % active)

    # --- 5: the rules --------------------------------------------------------------------

    def decide_and_act(self, seen: _Seen) -> None:
        snap, _ = _snapshot(self.p, seen, self.s, self.st, self.now)
        action = rules.decide(snap)
        if (action.kind == "switch"
                and self.now - self.st.notified.get("version-check-at", 0) >= STORAGE_CHECK_BEFORE_SWITCH):
            # Claude Code may have been updated since the last check: check before swapping.
            self.check_version(force=True)
            if not self.s.auto:                 # the check failed: the switch is off with it
                snap.auto = False
                action = rules.decide(snap)
        self.action = action
        self.can_spend_notices(action, snap)
        self.forget_resumed_pauses()
        self.retell_pauses()
        if action.pause_active:
            self.pause_active(action.pause_active)
        retrying = None
        if action.kind == "switch":
            retrying = self.switch(action, snap, seen)
        elif action.kind == "wait":
            self.all_out(snap, seen)
        self.forget_retries(retrying)

    def can_spend_notices(self, action: rules.Action, snap: Snapshot) -> None:
        active = self.st.active
        for key in [k for k in self.st.notified if k.startswith("can-spend:")]:
            if key != "can-spend:%s" % active or not snap.active_can_spend:
                del self.st.notified[key]
        if action.reason == "locked-can-spend":
            self.notify_once("can-spend:" + active, "Locked account %s can spend paid credits" % active)
        elif action.reason == "auto-off-can-spend":
            self.notify_once("can-spend:" + active, "%s can spend paid credits (automatic switching is off)" % active)

    def forget_resumed_pauses(self) -> None:
        """An account no longer paused for paid usage (acct resume) is told again if it is paused again."""
        for key in [k for k in self.st.notified if k.startswith("paid-usage:")]:
            account = self.account(key[len("paid-usage:"):])
            if account is None or account.paused != "paid-usage":
                del self.st.notified[key]

    def retell_pauses(self) -> None:
        """A paid-usage pause whose notice could not be sent yet (the account may no longer be in use)."""
        for account in self.s.accounts:
            if account.paused == "paid-usage":
                self.tell_paused(account.name)

    def tell_paused(self, name: str) -> None:
        self.notify_once("paid-usage:" + name,
                         "%s can spend paid credits: taken out of automatic use (acct resume %s)" % (name, name))

    def pause_active(self, reason: str) -> None:
        name = self.st.active
        account = store.account(self.s, name)
        if account.paused != reason:
            account.paused = reason
            self.say("paused %s (%s)" % (name, reason))
        self.tell_paused(name)
        self.save()   # on disk before any swap is tried, so a failed swap cannot lose it

    def switch(self, action: rules.Action, snap: Snapshot, seen: _Seen) -> Optional[str]:
        """Carry out a switch. Returns the target when the swap failed in a way worth retrying."""
        target, previous = action.target, self.st.active
        had_all_out = "all-out" in self.st.notified
        try:
            # Paid usage is as urgent as a wall: every request may spend money.
            result = swap.switch_to(self.p, self.kc, self.s, self.st, target, action.reason, self.now,
                                    at_wall=(action.reason in ("wall", "paid-usage")), sleep=self.sleep,
                                    clock=self.clock)
        except swap.SwapError as error:
            if error.retry:
                self.retry_later(target, str(error))
                self.save()
                return target
            self.switch_failed(target, str(error))
            self.save()
            return None
        except store.UnknownAccount as error:
            self.switch_failed(target, str(error))
            self.save()
            return None
        self.save()   # the login is swapped: the state must say so even if a later step fails
        if result.get("noop"):
            self.say("already signed in to %s" % target)
            return None
        self.say("switched from %s to %s (%s)" % (previous, target, action.reason))
        target_view = next((v for v in snap.accounts if v.name == target), None)
        if had_all_out and target_view is not None and not rules._is_out(target_view, self.now):
            self.notify("%s is back" % target)
        if action.continue_panes:
            # Counted from the end of the swap (`typing_from`), not from the start of the tick.
            self.queue(seen.waiting, lambda x: self.typing_from(), seen)
        return None

    def retry_later(self, target: str, message: str) -> None:
        since = self.st.notified.setdefault("retry-since:" + target, self.now)
        said = "retry-said:%s:%s" % (target, message)
        if said not in self.st.notified:            # once per episode and reason, not every tick
            self.st.notified[said] = self.now
            self.say("switch to %s not done, trying again: %s" % (target, message))
        if self.now - since >= RETRY_NOTICE_AFTER:
            self.notify_once("retry-told:" + target, "Switching to %s keeps failing: %s" % (target, message))

    def forget_retries(self, keep: Optional[str]) -> None:
        """Retry keys live only while the switch to that same target keeps failing with retry."""
        for key in list(self.st.notified):
            for prefix in ("retry-since:", "retry-told:", "retry-said:"):
                if key.startswith(prefix) and key[len(prefix):].split(":", 1)[0] != keep:
                    del self.st.notified[key]

    def switch_failed(self, target: str, message: str) -> None:
        account = self.account(target)
        if account is not None:
            account.paused = "failing"
        self.say("switch to %s failed: %s" % (target, message))
        self.notify("Switch to %s failed" % target)

    def all_out(self, snap: Snapshot, seen: _Seen) -> None:
        if "all-out" in self.st.notified:
            return
        first = None  # type: Optional[Tuple[int, str]]
        for v in snap.accounts:
            if not v.eligible:
                continue
            limits = seen.limits[v.name]
            times = [v.out_until] if v.out_until > self.now else []
            if v.p5 >= rules.OUT_PERCENT:
                times.append(limits.t5)
            if v.p7 >= rules.OUT_PERCENT:
                times.append(limits.t7)
            if not times or 0 in times:          # not out at all, or back at an unknown time
                continue
            if first is None or max(times) < first[0]:
                first = (max(times), v.name)
        if first is None:
            body = "All accounts are out. First back: unknown"
        else:
            body = "All accounts are out. First back: %s at %s" % (first[1], _clock_text(first[0], self.now))
        self.notify_once("all-out", body)

    # --- 6: back after a wall ------------------------------------------------------------

    def note_returns(self, seen: _Seen) -> None:
        st = self.st
        expired = [name for name, until in st.out_until.items() if until <= self.now]
        for name in expired:
            del st.out_until[name]
        if expired:
            self.say("back from a limit: %s" % ", ".join(expired))
        if "all-out" not in st.notified:
            return
        back = next((a.name for a in self.s.accounts
                     if a.name in expired and self.view(a.name, seen).eligible
                     and not rules._is_out(self.view(a.name, seen), self.now)), None)
        if (back is None and self.action is not None and self.action.kind != "wait" and self.active_is_known()
                and not rules._is_out(self.view(st.active, seen), self.now)):
            back = st.active        # back without an out_until ending, e.g. its window rolled over
        if back is not None:
            del st.notified["all-out"]
            self.notify("%s is back" % back)

    def active_is_known(self) -> bool:
        return self.account(self.st.active) is not None

    def queue_after_reset(self, seen: _Seen) -> None:
        """The active account's own panes still stopped RESET_GRACE seconds after their reset."""
        if not self.active_is_known():
            return
        passed = [x for x in seen.waiting
                  if x.resets_at and self.now - x.resets_at >= RESET_GRACE
                  and self.owner(x, seen) == self.st.active]
        self.queue(passed, lambda x: self.now + CONTINUE_DELAY, seen)

    def queue_stragglers(self, seen: _Seen) -> None:
        """Panes stopped at another account's limit (or before the last switch) while the active
        account has room: a pane that stalled on the old account just after a switch, or panes left
        stalled by a switch made by hand."""
        if not self.active_is_known():
            return
        active = self.st.active
        if rules._is_out(self.view(active, seen), self.now):
            return
        if any(self.owner(x, seen) == active for x in seen.current):
            return
        others = [x for x in seen.waiting if self.owner(x, seen) != active]
        self.queue(others, lambda x: max(self.now, x.at + CONTINUE_DELAY), seen)

    # --- 7: typing `continue` ------------------------------------------------------------

    def work_queue(self, seen: _Seen) -> None:
        fresh = None  # type: Optional[List[Session]]
        kept = []
        for entry in self.st.continue_queue:
            if not _is_entry(entry):
                self.say("dropped a damaged continue entry")
                continue
            if not self.s.auto:
                # Ruling R24: with automatic switching off nothing is typed. Its key goes too, so the
                # stall is queued again once automatic switching is back on.
                self.st.notified.pop("cont:%s:%d" % (entry["session_id"], entry["at"]), None)
                self.say("continue for session %s dropped: automatic switching is off" % entry["session_id"])
                continue
            if entry["due"] > self.now:
                kept.append(entry)
                continue
            if self.now < self.typing_from():
                entry["due"] = self.typing_from()
                kept.append(entry)
                continue
            if fresh is None:          # read again: the files may have changed during a swap
                fresh = readings.read_sessions(self.p, self.now)
            if self.continue_one(entry, fresh, seen):
                kept.append(entry)
        self.st.continue_queue = kept

    def held_because(self, seen: _Seen) -> Optional[str]:
        """Why the account in use cannot take a `continue` now (None: it can). On an account that is
        out it would only stop again; on one that can spend paid credits it would spend them."""
        active = self.st.active
        if not self.active_is_known():
            return "the account in use is not known"
        if rules._is_out(self.view(active, seen), self.now):
            return "%s is out" % active
        if _can_spend(self.p, self.st, self.now) is True:
            return "%s can spend paid credits" % active
        return None

    def continue_one(self, entry: dict, fresh: List[Session], seen: _Seen) -> bool:
        """Look at one due entry and maybe type. Returns whether it stays in the queue."""
        sid = entry["session_id"]
        session = next((x for x in fresh if x.session_id == sid), None)
        if session is None:
            self.say("session %s has no current record; nothing typed" % sid)
            return False
        if sid in _superseded(fresh):
            self.say("another session is in the pane of session %s now; nothing typed" % sid)
            return False
        if readings.last_answer_ok(entry["transcript"]):
            self.say("session %s answered again; nothing typed" % sid)
            return False
        # The gate: the session must still be stopped at a limit, the queued stop or a newer one.
        stalls = readings.find_stalls([session], self.now, include_passed=True)
        if not stalls or stalls[0].at < entry["at"]:
            self.say("session %s is no longer stopped at that limit; nothing typed" % sid)
            return False
        if stalls[0].at != entry["at"]:
            # The `continue` was answered by a new stop: the same entry follows it, tries and all.
            entry["at"] = stalls[0].at
            self.st.notified.setdefault("cont:%s:%d" % (sid, entry["at"]), self.now)
            self.say("session %s stopped at a limit again" % sid)
        if entry["tries"] >= MAX_TRIES:
            self.say("session %s did not continue after %d tries" % (sid, MAX_TRIES))
            self.notify("A pane did not continue after two tries")
            return False
        held = self.held_because(seen)
        if held is not None:
            entry["due"] = self.now + HELD_RECHECK
            self.say("continue for session %s held: %s" % (sid, held))
            return True
        surface = session.surface           # where the session is now
        result = panes.continue_pane(self.cmux, surface, sleep=self.sleep) if surface else "gone"
        if result != "gone":
            self.cmux_reached(True)         # cmux answered: whatever notices failed, it is reachable
        if result == "typed":
            entry["tries"] += 1
            entry["due"] = self.now + TYPED_RECHECK
            entry["surface"] = surface
            self.say("typed continue into session %s (try %d)" % (sid, entry["tries"]))
            return True
        if result == "working":
            entry["due"] = self.now + WORKING_RECHECK
            self.say("session %s is working; looking again in %d s" % (sid, WORKING_RECHECK))
            return True
        self.say("could not continue session %s: %s" % (sid, result))
        self.notify("Could not continue a pane: %s" % _PANE_PROBLEMS.get(result, result))
        return False

    # --- 8: the cost of a switch ---------------------------------------------------------

    def log_cost(self) -> None:
        pending = self.st.pending_cost
        if pending is None:
            return
        at = pending.get("at") if isinstance(pending, dict) else None
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            self.st.pending_cost = None
            return
        if self.now - at < COST_DELAY:
            return
        name = pending.get("to")
        account = self.account(name)
        limits = readings.read_limits(self.p, account.email, self.now) if account else Limits(None, 0, None, 0)
        store.append_switch(self.p, {"at": self.now, "cost_of": at, "to": name,
                                     "target_after": {"p5": limits.p5, "p7": limits.p7}})
        self.st.pending_cost = None
        self.say("logged the numbers of %s ten minutes after the switch" % name)

    # --- 9: files ------------------------------------------------------------------------

    def finish(self, ends: Dict[str, int]) -> None:
        if store.write_bar_conf(self.p, store.bar_conf(self.s, self.st, ends, self.now)):
            self.say("status bar accounts file updated")
        readings.prune_sessions(self.p, self.now)
        for key in [k for k, at in self.st.notified.items() if k.startswith("cont:") and self.now - at > CONT_KEY_TTL]:
            del self.st.notified[key]
        for key in [k for k, at in self.st.notified.items()
                    if k.startswith("unsent:") and self.now - at >= UNSENT_LOG_EVERY]:
            del self.st.notified[key]
        self.save()


# --------------------------------------------------------------------------- run

def _scrub(line: str) -> str:
    """One log line: no line breaks, nothing that looks like a token or a hex-encoded item."""
    return _SECRET_LIKE.sub("[hidden]", line.replace("\r", " ").replace("\n", " "))[:2000]


def _write_log(p: Paths, now: int, lines: List[str]) -> None:
    """Append lines with a local timestamp to home/watcher.log (0600), rotating it past LOG_LIMIT."""
    if not lines:
        return
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
    text = "".join("%s %s\n" % (stamp, _scrub(line)) for line in lines)
    path = p.home / LOG_FILE
    try:
        with contextlib.suppress(FileNotFoundError):
            if path.stat().st_size > LOG_LIMIT:
                os.replace(str(path), str(path) + ".1")
        fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, text.encode("utf-8", "replace"))
        finally:
            os.close(fd)
    except OSError as error:
        print("the watcher log could not be written: %s" % error, file=sys.stderr)


def run(p: Paths, interval: float = 5.0, *, sleep=time.sleep, clock=time.time, max_ticks: Optional[int] = None,
        keychain=None, cmux=None, claude_version: Optional[Callable[[], str]] = None, out=None) -> None:
    """The loop: one `tick` every `interval` seconds, its lines appended to home/watcher.log. One
    instance only (flock on home/watcher.lock): a second one prints one line and returns. SIGTERM and
    SIGINT end the loop after the current tick. `keychain` and `cmux` default to the real ones;
    `sleep`, `clock`, `max_ticks` and `claude_version` let a test drive it."""
    out = sys.stdout if out is None else out
    p.home.mkdir(parents=True, exist_ok=True)
    os.chmod(p.home, 0o700)
    fd = os.open(str(p.home / RUN_LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another watcher is already running; this one exits", file=out)
            return
        kc = SecurityKeychain() if keychain is None else keychain
        cm = panes.Cmux() if cmux is None else cmux
        _loop(p, kc, cm, interval, sleep, clock, max_ticks, claude_version)
    finally:
        os.close(fd)


def _loop(p: Paths, kc, cmux, interval: float, sleep, clock, max_ticks: Optional[int],
          claude_version: Optional[Callable[[], str]]) -> None:
    stop = []

    def ask_to_stop(signum, frame) -> None:
        stop.append(signum)

    previous = {}
    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            previous[signum] = signal.signal(signum, ask_to_stop)
        except ValueError:      # not the main thread: no handlers, the loop still runs
            pass
    try:
        _write_log(p, int(clock()), ["watcher started (pid %d)" % os.getpid()])
        ticks = 0
        while True:
            now = int(clock())
            try:
                lines = tick(p, kc, cmux, now, claude_version, sleep=sleep, clock=clock)
            except Exception as error:
                # Type and message only: never a traceback or a chained exception.
                lines = ["tick failed: %s: %s" % (type(error).__name__, error)] + _failing(cmux, now)
            else:
                _ticked()
            _write_log(p, now, lines)
            ticks += 1
            if stop or (max_ticks is not None and ticks >= max_ticks):
                break
            sleep(interval)
            if stop:
                break
        _write_log(p, int(clock()), ["watcher stopped"])
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, signal.SIG_DFL if handler is None else handler)
