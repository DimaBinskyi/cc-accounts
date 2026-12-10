"""The `acct` command line: what the owner types to control which Claude account the machine uses.

`main` always returns an exit code and never raises: 0 on success, 1 with exactly one line on `err` when
something is wrong (no traceback). The commands are entries of the table `COMMANDS`; other modules add
their own (`COMMANDS["name"] = Command(...)`).

Commands that change settings or state run under the store lock, save both files and rewrite the status
bar's accounts file. `status` and `usage` only read and take no lock, so they answer while a swap runs.
`add` and `login` wait for a person at a browser: the lock is taken only after the sign-in is done.
`install` and `uninstall` (install.py) print their own lines; when a step had a problem they end with one
error line and exit code 1.

No line printed here carries a token: values from the keychain are never printed, and the error texts
come from fixed messages (see `swap.SwapError`, `keychain.KeychainError`, `signin.SignInError`).
"""
import contextlib
import os
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple

from ccaccounts import install, panes, readings, signin, store, swap, watcher
from ccaccounts.keychain import KeychainError, SecurityKeychain
from ccaccounts.paths import LIVE_SERVICE, PARK_SERVICE, Paths
from ccaccounts.signin import SignInError
from ccaccounts.store import Account, Settings, State

LOCK_TIMEOUT = 10.0          # seconds to wait for the store lock
SWITCHES_SHOWN = 5           # `usage` lists this many switches
SWITCH_LOG_READ = 60         # raw log entries read to find them and their cost entries
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
RELOGIN_NOTES = ("relogin", "login7", "login2")      # State.notified kinds: "<kind>:<name>:<login end>"
NAMED_NOTES = RELOGIN_NOTES + ("locked-limit", "paid-usage", "can-spend", "retry-since", "retry-told", "retry-said")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
ACCT_LAUNCHER = Path(__file__).resolve().parent.parent / "acct"      # what the split below a Claude pane runs


class CliError(Exception):
    """A refusal or a problem; the message is the one line printed."""


class UsageError(Exception):
    """Wrong arguments; `main` prints the command's usage line."""


@dataclass
class Ctx:
    """What a command works with. `main` builds it from its seams; tests pass fakes for all of them."""
    p: Paths
    kc: Any
    cmux: Any
    now: Callable[[], float]
    sign_in: Callable
    sleep: Callable
    out: Any
    run: Callable = subprocess.run                    # starts the processes `install` needs (launchctl, a test run)
    where: Optional[install.Where] = None             # the places `install` writes to; None = the real ones

    def say(self, text: str) -> None:
        print(text, file=self.out)


@dataclass
class Work:
    """Settings and state loaded under the lock, saved when the command ends well."""
    s: Settings
    st: State
    now: int


@dataclass(frozen=True)
class Command:
    run: Callable[[Ctx, List[str]], int]
    usage: str
    summary: str


# --------------------------------------------------------------------------- shared helpers

def _args(args: List[str], count: int) -> List[str]:
    if len(args) != count:
        raise UsageError()
    return args


def _save(ctx: Ctx, work: Work) -> None:
    store.save_settings(ctx.p, work.s)
    store.save_state(ctx.p, work.st)
    store.write_bar_conf(ctx.p, store.bar_conf(work.s, work.st, swap.login_ends(ctx.kc, work.s), work.now))


@contextlib.contextmanager
def _changing(ctx: Ctx) -> Iterator[Work]:
    """The store lock, with settings and state loaded; both are saved (and the status bar's accounts
    file rewritten) when the body ends. A swap or keychain failure leaves settings and state consistent
    by contract and may follow an earlier step that did happen (a parked hand login), so those save too."""
    with store.locked(ctx.p, timeout=LOCK_TIMEOUT):
        work = Work(store.load_settings(ctx.p), store.load_state(ctx.p), int(ctx.now()))
        try:
            yield work
        except (swap.SwapError, KeychainError):
            _save(ctx, work)
            raise
        _save(ctx, work)


def _signed_in_uuid(ctx: Ctx) -> Optional[str]:
    """The account id of the login in Claude Code's keychain item, None when there is none."""
    item = ctx.kc.read(LIVE_SERVICE, ctx.p.user)
    login = item.get("claudeAiOauth") if isinstance(item, dict) else None
    uuid = login.get("accountUuid") if isinstance(login, dict) else None
    return uuid if isinstance(uuid, str) and uuid else None


def _drop_notes(st: State, name: str, kinds: Tuple[str, ...]) -> None:
    """Forget the notices of the given kinds that carry this account's name."""
    for key in [k for k in st.notified if k.split(":")[0] in kinds and k.split(":")[1:2] == [name]]:
        del st.notified[key]


def _forget_relogin(st: State, name: str) -> None:
    st.relogin = [n for n in st.relogin if n != name]
    _drop_notes(st, name, RELOGIN_NOTES)


def _take_by_hand(ctx: Ctx, work: Work, account: Account, release_lock: bool) -> None:
    """`use` and `lock`: park a login made by hand (with the books the watcher keeps for one), switch to
    `account` (the owner's choice, so at a wall and holding back), then drop what the tool last knew
    about it and look at it afresh. A hand login of another account than the locked one ends the lock
    as soon as it is adopted, before the switch (ruling R26, as the watcher does): `_changing` saves
    that even when the switch then fails. Otherwise, with `release_lock` (`use`), a lock held on
    another account ends once the switch is done and that is said after the result line."""
    held = work.s.lock
    previous = work.st.active
    adopted = swap.adopt_live(ctx.p, ctx.kc, work.s, work.st, work.now)
    if adopted is not None:
        kind, name = adopted.split(":", 1)
        swap.record_hand_login(ctx.p, work.s, work.st, name, previous, work.now)
        if kind == "added":
            ctx.say("new account %s added last: it is the login signed in by hand" % name)
        if held and held != name:
            work.s.lock = None
            ctx.say("lock on %s released" % held)
            held = None                               # released and said: not again below
    done = swap.switch_to(ctx.p, ctx.kc, work.s, work.st, account.name, "manual", work.now,
                          at_wall=True, sleep=ctx.sleep, clock=ctx.now)
    if done.get("noop"):
        work.st.hold_back = True                      # switch_to sets it when it switches; this is the same choice
        readings.mark_stale(ctx.p)                    # as a switch does: what follows is read afresh
    ctx.say(("already on %s" if done.get("noop") else "now on %s") % account.name)
    work.st.out_until.pop(account.name, None)
    readings.forget_limits(ctx.p, account.email)
    if release_lock and held and held != account.name:
        work.s.lock = None
        ctx.say("lock on %s released" % held)


# --------------------------------------------------------------------------- status and usage

def _stamp(fmt: str, epoch: Any) -> str:
    """A local time as text; "?" for a value that is not a time."""
    try:
        return time.strftime(fmt, time.localtime(epoch))
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


def _until(seconds: int) -> str:
    """Time to a reset: `2h39`, or `45m` under an hour."""
    seconds = max(seconds, 0)
    if seconds < 3600:
        return "%dm" % (seconds // 60)
    return "%dh%02d" % (seconds // 3600, seconds % 3600 // 60)


def _weekday(epoch: int) -> str:
    try:
        return WEEKDAYS[time.localtime(epoch).tm_wday]
    except (ValueError, OverflowError, OSError):
        return "?"


def _segment(tag: str, percent: Optional[int], reset: str, last_seen: bool) -> str:
    """`5h  45% ↻2h39`; `~` before a number that was last seen, not live; `?` and no reset when unknown."""
    if percent is None:
        return "%s  ?" % tag
    text = "%s %s%d%%" % (tag, "~" if last_seen else " ", percent)
    return text + " ↻" + reset if reset else text


def _login_text(kc, account: Account, ends: Dict[str, int], now: int) -> str:
    end = ends.get(account.name)
    if end is not None:
        return "login %s %s" % ("ends" if end > now else "ended", _stamp("%Y-%m-%d", end))
    try:
        item = kc.read(PARK_SERVICE, account.uuid)
    except KeychainError:
        return "login unreadable"
    login = item.get("claudeAiOauth") if isinstance(item, dict) else None
    return "login end unknown" if isinstance(login, dict) and login.get("refreshToken") else "login missing"


def _marks(s: Settings, st: State, account: Account, now: int) -> List[str]:
    marks = []
    if account.paused:
        marks.append("paused (%s)" % account.paused)
    if account.name in st.relogin:
        marks.append("re-login needed")
    if s.lock == account.name:
        marks.append("locked")
    until = st.out_until.get(account.name)
    if isinstance(until, (int, float)) and until > now:
        # HH:MM alone says "today"; another (local) day carries its weekday, as the weekly reset does.
        day = "" if _stamp("%Y-%m-%d", until) == _stamp("%Y-%m-%d", now) else _weekday(int(until)) + " "
        marks.append("out until " + day + _stamp("%H:%M", until))
    return marks


def _summary(s: Settings, st: State, now: int) -> str:
    last = st.last_switch
    if isinstance(last, dict) and isinstance(last.get("at"), (int, float)):
        at = last["at"]
        # HH:MM alone says "today"; a switch from another (local) day carries its date.
        when = _stamp("%H:%M", at) if _stamp("%Y-%m-%d", at) == _stamp("%Y-%m-%d", now) \
            else _stamp("%Y-%m-%d %H:%M", at)
        text = "%s %s → %s (%s)" % (when, last.get("from") or "?", last.get("to") or "?", last.get("reason") or "?")
    else:
        text = "none"
    return "automatic: %s · lock: %s · last switch: %s" % ("on" if s.auto else "off", s.lock or "none", text)


def status_view(p: Paths, kc, s: Settings, st: State, now: int) -> Tuple[List[str], str]:
    """The `status` text: one line per account and the summary line. Columns are as wide as their
    longest cell, two spaces apart."""
    ends = swap.login_ends(kc, s)
    rows, marks = [], []
    for account in s.accounts:
        limits = readings.read_limits(p, account.email, now)
        last_seen = st.active != account.name
        rows.append([
            account.name,
            account.label,
            _segment("5h", limits.p5, _until(limits.t5 - now) if limits.t5 else "", last_seen),
            _segment("wk", limits.p7, _weekday(limits.t7) if limits.t7 else "", last_seen),
            _login_text(kc, account, ends, now),
        ])
        marks.append(_marks(s, st, account, now))
    widths = [max(len(row[i]) for row in rows) for i in range(5)] if rows else []
    index_width = len(str(len(rows)))
    lines = []
    for number, (account, row, extra) in enumerate(zip(s.accounts, rows, marks), 1):
        line = "%s %s %s" % ("▶" if st.active == account.name else " ", str(number).rjust(index_width),
                             "  ".join(cell.ljust(width) for cell, width in zip(row, widths)))
        lines.append((line + "".join("  " + mark for mark in extra)).rstrip())
    return lines, _summary(s, st, now)


def _load(ctx: Ctx) -> Tuple[Settings, State]:
    return store.load_settings(ctx.p), store.load_state(ctx.p)


def _print_status(ctx: Ctx, s: Settings, st: State, now: int) -> None:
    lines, summary = status_view(ctx.p, ctx.kc, s, st, now)
    if not lines:
        ctx.say("no accounts yet; add one with: acct add <name>")
    for line in lines:
        ctx.say(line)
    ctx.say(summary)


def _status(ctx: Ctx, args: List[str]) -> int:
    _args(args, 0)
    s, st = _load(ctx)
    _print_status(ctx, s, st, int(ctx.now()))
    return 0


def _pct(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _switch_row(entry: dict, cost: Optional[dict]) -> str:
    text = "%s  %s → %s  %s" % (_stamp("%Y-%m-%d %H:%M", entry["at"]), entry["from"] or "?",
                                entry["to"] or "?", entry["reason"])
    before = entry.get("target_before")
    after = cost.get("target_after") if cost else None
    before = _pct(before.get("p5")) if isinstance(before, dict) else None
    after = _pct(after.get("p5")) if isinstance(after, dict) else None
    if before is not None and after is not None:
        text += "  target 5h %d%% → %d%%" % (before, after)
    return text


def _is_switch(entry: dict) -> bool:
    return (all(key in entry for key in ("from", "to", "reason")) and isinstance(entry.get("at"), (int, float))
            and not isinstance(entry.get("at"), bool))


def _usage(ctx: Ctx, args: List[str]) -> int:
    _args(args, 0)
    s, st = _load(ctx)
    _print_status(ctx, s, st, int(ctx.now()))
    entries = store.last_switches(ctx.p, SWITCH_LOG_READ)
    costs = {e["cost_of"]: e for e in entries if isinstance(e.get("cost_of"), int)}
    switches = [e for e in entries if _is_switch(e)][:SWITCHES_SHOWN]
    if not switches:
        ctx.say("Last switches: none")
        return 0
    ctx.say("Last switches:")
    for entry in switches:
        ctx.say(_switch_row(entry, costs.get(entry["at"])))
    return 0


# --------------------------------------------------------------------------- switching and settings

def _use(ctx: Ctx, args: List[str]) -> int:
    (name,) = _args(args, 1)
    with _changing(ctx) as work:
        _take_by_hand(ctx, work, store.account(work.s, name), release_lock=True)
    return 0


def _lock(ctx: Ctx, args: List[str]) -> int:
    (name,) = _args(args, 1)
    with _changing(ctx) as work:
        account = store.account(work.s, name)
        _take_by_hand(ctx, work, account, release_lock=False)    # the lock moves here instead
        work.s.lock = name
    ctx.say("locked on %s" % name)
    return 0


def _unlock(ctx: Ctx, args: List[str]) -> int:
    _args(args, 0)
    with _changing(ctx) as work:
        work.s.lock = None
    ctx.say("unlocked")
    return 0


def _pause(ctx: Ctx, args: List[str]) -> int:
    (name,) = _args(args, 1)
    with _changing(ctx) as work:
        store.account(work.s, name).paused = "manual"
        in_use = work.st.active == name
    if in_use:
        ctx.say('%s is paused but still in use; "acct use <other>" leaves it' % name)
    else:
        ctx.say("paused %s" % name)
    return 0


def _resume(ctx: Ctx, args: List[str]) -> int:
    (name,) = _args(args, 1)
    with _changing(ctx) as work:
        store.account(work.s, name).paused = ""
        work.st.notified.pop("can-spend:" + name, None)
    ctx.say("resumed %s" % name)
    return 0


def _auto(ctx: Ctx, args: List[str]) -> int:
    (word,) = _args(args, 1)
    if word not in ("on", "off"):
        raise UsageError()
    if word == "on":
        # The watcher would turn it off again at its next check: refuse with the reason instead.
        problems = swap.storage_check(ctx.p, ctx.kc)
        if problems:
            raise CliError("automatic switching stays off: " + problems[0])
    with _changing(ctx) as work:
        work.s.auto = word == "on"
    ctx.say("automatic switching is %s" % word)
    return 0


def _order(ctx: Ctx, args: List[str]) -> int:
    if not args:
        raise UsageError()
    with _changing(ctx) as work:
        store.set_order(work.s, args)
    ctx.say("order: " + ", ".join(args))
    return 0


def _rename(ctx: Ctx, args: List[str]) -> int:
    old, new = _args(args, 2)
    with _changing(ctx) as work:
        store.rename(work.s, work.st, old, new)
    ctx.say("renamed %s to %s" % (old, new))
    return 0


def _label(ctx: Ctx, args: List[str]) -> int:
    if len(args) < 2:
        raise UsageError()
    name, text = args[0], " ".join(args[1:]).strip()
    if not text:
        raise UsageError()
    if _CONTROL.search(text):
        raise CliError("a label must be one line of plain text")
    with _changing(ctx) as work:
        store.account(work.s, name).label = text
    ctx.say("label of %s is now %s" % (name, text))
    return 0


# --------------------------------------------------------------------------- add, login, remove

def _parse_sign_in(args: List[str], email_allowed: bool) -> Tuple[str, Optional[str], bool]:
    """`<name> [--email ADDR] [--sso]` in any order (`--email` only when `email_allowed`)."""
    name, email, sso = None, None, False
    rest = iter(args)
    for arg in rest:
        if arg == "--sso":
            sso = True
        elif arg == "--email" and email_allowed:
            email = next(rest, None)
            if email is None or email.startswith("-"):
                raise UsageError()
        elif arg.startswith("-") or name is not None:
            raise UsageError()
        else:
            name = arg
    if name is None:
        raise UsageError()
    return name, email, sso


def _add(ctx: Ctx, args: List[str]) -> int:
    name, email, sso = _parse_sign_in(args, email_allowed=True)
    before = store.load_settings(ctx.p)
    store.check_name(before, name)                    # a bad name must not cost a browser sign-in
    new_login, identity = ctx.sign_in(ctx.p, ctx.kc, before.claude_bin, email, sso)     # no lock held
    with _changing(ctx) as work:
        uuid = new_login.get("accountUuid")
        known = next((a for a in work.s.accounts if a.uuid == uuid), None)
        if known is not None:
            raise CliError('that login is already account %s; run "acct login %s" to renew it'
                           % (known.name, known.name))
        account = swap.park(ctx.p, ctx.kc, work.s, new_login, identity, name=name)
        _forget_relogin(work.st, name)
    ctx.say("added %s (%s) as last" % (account.name, account.label))
    return 0


def _login(ctx: Ctx, args: List[str]) -> int:
    name, _, sso = _parse_sign_in(args, email_allowed=False)
    before = store.load_settings(ctx.p)
    account = store.account(before, name)
    new_login, identity = ctx.sign_in(ctx.p, ctx.kc, before.claude_bin, account.email, sso)   # no lock held
    with _changing(ctx) as work:
        account = store.account(work.s, name)
        if new_login.get("accountUuid") != account.uuid:
            who = identity.get("emailAddress") if isinstance(identity, dict) else None
            raise CliError("that sign-in was for %s, not %s (%s); nothing was changed"
                           % (who if isinstance(who, str) and who else "another account", name, account.email))
        # The live item first: when it fails nothing else has changed, and when the parking then fails
        # the next switch away from this account parks the live (new) login anyway.
        if _signed_in_uuid(ctx) == account.uuid:
            swap.write_live(ctx.p, ctx.kc, new_login, identity, ctx.sleep, now=work.now)
        swap.park(ctx.p, ctx.kc, work.s, new_login, identity)
        _forget_relogin(work.st, name)
        if account.paused == "failing":           # a switch to it failed; a fresh login is the cure
            account.paused = ""
    ctx.say("login of %s renewed" % name)
    return 0


def _remove(ctx: Ctx, args: List[str]) -> int:
    (name,) = _args(args, 1)
    with _changing(ctx) as work:
        account = store.account(work.s, name)
        if work.st.active == name or _signed_in_uuid(ctx) == account.uuid:
            raise CliError("%s is the account in use; switch to another one first" % name)
        if work.s.lock == name:
            raise CliError("%s is locked; unlock it first" % name)
        ctx.kc.delete(PARK_SERVICE, account.uuid)
        work.s.accounts = [a for a in work.s.accounts if a.name != name]
        work.st.out_until.pop(name, None)
        work.st.relogin = [n for n in work.st.relogin if n != name]
        _drop_notes(work.st, name, NAMED_NOTES)
    ctx.say("removed %s" % name)
    return 0


# --------------------------------------------------------------------------- the watcher

def _watch(ctx: Ctx, args: List[str]) -> int:
    _args(args, 0)
    watcher.run(ctx.p, keychain=ctx.kc, cmux=ctx.cmux, sleep=ctx.sleep, clock=ctx.now, out=ctx.out)
    return 0


def _tick(ctx: Ctx, args: List[str]) -> int:
    _args(args, 0)
    for line in watcher.tick(ctx.p, ctx.kc, ctx.cmux, int(ctx.now()), sleep=ctx.sleep, clock=ctx.now):
        ctx.say(line)
    return 0


# --------------------------------------------------------------------------- install and uninstall

def _install(ctx: Ctx, args: List[str]) -> int:
    _args(args, 0)
    where = install.Where.from_env() if ctx.where is None else ctx.where
    if install.install(ctx.p, ctx.kc, where, ctx.out, run=ctx.run, now=ctx.now, sleep=ctx.sleep):
        raise CliError("install finished with problems; see the lines above")
    return 0


def _uninstall(ctx: Ctx, args: List[str]) -> int:
    _args(args, 0)
    where = install.Where.from_env() if ctx.where is None else ctx.where
    if install.uninstall(ctx.p, where, ctx.out, run=ctx.run):
        raise CliError("uninstall finished with problems; see the lines above")
    return 0


# --------------------------------------------------------------------------- the table and main

def _help(ctx: Ctx, args: List[str]) -> int:
    _args(args, 0)
    ctx.say("acct - switch Claude Code between accounts; with no command it opens the account picker "
            "(the status when not on a terminal)")
    ctx.say("")
    width = max(len(command.usage) for command in COMMANDS.values())
    for command in COMMANDS.values():
        ctx.say("  %s  %s" % (command.usage.ljust(width), command.summary))
    return 0


COMMANDS: Dict[str, Command] = {
    "status": Command(_status, "status", "the accounts, their limits and which one is in use"),
    "use": Command(_use, "use <name>", "switch to <name> now"),
    "pause": Command(_pause, "pause <name>", "keep <name> out of automatic switching"),
    "resume": Command(_resume, "resume <name>", "let automatic switching use <name> again"),
    "lock": Command(_lock, "lock <name>", "switch to <name> and keep automatic switching away from it"),
    "unlock": Command(_unlock, "unlock", "end the lock"),
    "auto": Command(_auto, "auto on|off", "turn automatic switching on or off"),
    "order": Command(_order, "order <name>...", "set the priority order (every account once)"),
    "rename": Command(_rename, "rename <old> <new>", "give an account another short name"),
    "label": Command(_label, "label <name> <text>...", "change the label shown for an account"),
    "add": Command(_add, "add <name> [--email ADDR] [--sso]", "sign in to one more account (opens the browser)"),
    "login": Command(_login, "login <name> [--sso]", "sign in again to renew an account's login"),
    "remove": Command(_remove, "remove <name>", "forget an account and its parked login"),
    "usage": Command(_usage, "usage", "the status and the last five switches"),
    "watch": Command(_watch, "watch", "run the watcher (what the launch agent runs)"),
    "tick": Command(_tick, "tick", "run one round of the watcher and print what it did"),
    "install": Command(_install, "install", "copy the program to the home folder and set up the watcher, status "
                                            "bar, skills and acct link from that copy"),
    "uninstall": Command(_uninstall, "uninstall", "remove the watcher, skills, acct link and the copy (logins stay "
                                                  "parked)"),
    "help": Command(_help, "help", "this list"),
}


def _is_terminal(stream: Any) -> bool:
    """True when `stream` says it is a terminal; a closed, missing or odd stream is not one."""
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def _no_arguments(ctx: Ctx, isatty: Callable[[], bool], environ: Mapping[str, str]) -> int:
    """`acct` alone. On a terminal: the picker. Not on one but in a cmux pane (`! acct` inside Claude Code,
    whose output is a pipe): the picker in a split below that pane. Anywhere else: the status."""
    if isatty():
        from ccaccounts import picker                 # here: ordinary commands (the watcher) never load curses

        def runner(argv: List[str], out: Any, err: Any) -> int:
            return main(argv, out, err, paths=ctx.p, keychain=ctx.kc, cmux=ctx.cmux, now=ctx.now,
                        sign_in=ctx.sign_in, sleep=ctx.sleep)

        return picker.run(ctx.p, ctx.kc, runner=runner, now=ctx.now)
    surface = environ.get("CMUX_SURFACE_ID", "")
    if surface and ctx.cmux.split_below(surface, shlex.quote(str(ACCT_LAUNCHER)) + "; exit"):
        ctx.say("account picker opened in the split below")
        return 0
    return _status(ctx, [])


def _dispatch(ctx: Ctx, argv: List[str], isatty: Callable[[], bool], environ: Mapping[str, str]) -> int:
    if not argv:
        return _no_arguments(ctx, isatty, environ)
    name = "help" if argv[0] in ("-h", "--help") else argv[0]
    command = COMMANDS.get(name)
    if command is None:
        raise CliError('unknown command %s; "acct help" lists the commands' % name)
    try:
        return command.run(ctx, argv[1:])
    except UsageError:
        raise CliError("usage: acct " + command.usage) from None


def _unknown_account_text(error: store.UnknownAccount) -> str:
    text = str(error)
    prefix = "unknown account: "
    return "no account named " + text[len(prefix):] if text.startswith(prefix) else text


def _error_line(error: BaseException) -> str:
    """The one line for an error; never a traceback and never a value from the keychain."""
    if isinstance(error, CliError):
        return str(error)
    if isinstance(error, store.UnknownAccount):
        return _unknown_account_text(error)
    if isinstance(error, store.StoreBusy):
        return "another acct command or the watcher is busy; try again"
    if isinstance(error, swap.SwapError):
        text = str(error)
        return text + "; try again in a moment" if error.retry and "try again" not in text.lower() else text
    if isinstance(error, (KeychainError, SignInError, ValueError, OSError)):
        return str(error)
    if isinstance(error, KeyboardInterrupt):
        return "interrupted"
    return "unexpected error: " + type(error).__name__


def main(argv: List[str], out=None, err=None, *, paths: Optional[Paths] = None, keychain=None, cmux=None,
         now: Optional[Callable[[], float]] = None, sign_in: Optional[Callable] = None,
         sleep: Optional[Callable] = None, isatty: Optional[Callable[[], bool]] = None,
         environ: Optional[Mapping[str, str]] = None, run: Optional[Callable] = None,
         where: Optional[install.Where] = None) -> int:
    """Run one command. The keyword arguments are the seams: tests pass temporary `Paths`, a fake
    keychain, a stand-in for cmux, a fixed clock (a function returning epoch seconds), a stub sign-in
    `(p, kc, claude_bin, email, sso) -> (login, identity)` and a `sleep` that does not wait.
    Only `acct` with no arguments looks at `isatty() -> bool` (by default: stdin and `out` both are
    terminals) and `environ` (by default the process environment). Only `install` and `uninstall` use `run`
    (a `subprocess.run` stand-in; by default the real one) and `where` (an `install.Where`; by default
    the real places, from the environment): tests pass temporary folders for all of it."""
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    try:
        ctx = Ctx(
            p=Paths.from_env() if paths is None else paths,
            kc=SecurityKeychain() if keychain is None else keychain,
            cmux=panes.Cmux() if cmux is None else cmux,
            now=time.time if now is None else now,
            sign_in=signin.sign_in if sign_in is None else sign_in,
            sleep=time.sleep if sleep is None else sleep,
            out=out,
            run=subprocess.run if run is None else run,
            where=where,
        )
        return _dispatch(ctx, list(argv),
                         (lambda: _is_terminal(sys.stdin) and _is_terminal(out)) if isatty is None else isatty,
                         os.environ if environ is None else environ)
    except (Exception, KeyboardInterrupt) as error:
        print(" ".join(_CONTROL.sub(" ", _error_line(error)).split()), file=err)
        return 1
