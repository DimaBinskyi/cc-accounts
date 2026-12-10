"""`acct install` and `acct uninstall`: put the tool on this Mac and take it off again.

`install` does eight steps and prints one line for each, starting with its number (a step that has more to
tell adds indented lines below its own). It is safe to run twice: nothing changes the second time except that
the copy of the program is made again and the launch agent is loaded again.

    1  the home folder (0700)
    2  the spike's parked logins move into the tool's own Keychain items; then the signed-in login is adopted
    3  the absolute path of `claude` goes into the settings
    4  the program is copied to `<home>/app`: the installed tool runs from that copy, never from the working
       tree, so editing the repository changes nothing until `acct install` runs again (ruling R30); the copy
       is private (folders 0700, files 0600, the launcher `acct` 0700)
    5  the `acct` link to the copy's launcher
    6  the status bar from the copy and its test run (a failing test puts the earlier files back and stops the
       install); then a read-only look at the status line's `refreshInterval`
    7  the `acct` skill from the copy; the `usage` skill the tool brought before is taken away again
       (`/usage` is Claude Code's own command)
    8  the launch agent that runs the copy's `acct watch`

A step that fails prints why and the install goes on with the next one, then ends with exit code 1; a failed
copy and a failing status bar stop it, with one line naming the steps that were not run. Steps 2 and 3 hold
the store lock; running `launchctl` or the status bar test never does. No line carries a token: lines name
accounts and e-mail addresses only.

Every place the installer touches is a field of `Where`, read from the environment, and every process it
starts goes through the `run` it is given, so tests can point all of it at temporary folders.
"""
import contextlib
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from ccaccounts import store, swap
from ccaccounts.keychain import KeychainError
from ccaccounts.paths import PARK_SERVICE, Paths

REPO = Path(__file__).resolve().parent.parent
SPIKE_SERVICE = "cc-accounts-spike"
SPIKE_ORDER = ("kz", "pers")                       # migrated first, in this order
SPIKE_LABELS = {"kz": "Team", "pers": "Max"}
AGENT_LABEL = "com.dmytro.cc-accounts"
SKILLS = ("acct",)
# A skill the tool brought earlier and no longer does (the owner wants Claude Code's own `/usage` back):
# install and uninstall take its file away again, but only while it still holds exactly this text.
RETIRED_SKILLS = {"usage": """---
name: usage
description: Show the limits of every Claude account on this Mac and the last account switches. Use when the user types /usage or asks how much of their limits is left.
---

Run `acct usage` with the Bash tool and show its output unchanged in a code block. Add nothing.
"""}
APP = "app"                                        # the copy of the program under Paths.home
COPIED = ("ccaccounts", "acct", "statusline", "skills")     # what the copy holds (no __pycache__)
APP_DIR_MODE, APP_FILE_MODE = 0o700, 0o600         # inside the copy: private
LAUNCHER_MODE = 0o700                              # the copy's `acct`, run through the link
SKILL_DIR_MODE, SKILL_FILE_MODE = 0o755, 0o644     # the installed skills: the modes the repository's files have
AGENT_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"      # then the folders of `claude`
AGENT_UMASK = 0o077                                # launchd creates the agent's log file private
REFRESH_LIMIT = 120                                # seconds; a longer status line refresh forgets stalled panes
REFRESH_NOTE = ('note: add "refreshInterval": 60 to statusLine in settings.json, or stalled panes are '
                'forgotten after two hours')
LATER_STEPS = ((5, "link"), (6, "status bar"), (7, "skills"), (8, "launch agent"))
WATCHER_LOG = "watcher.stderr.log"                 # not watcher.log: the watcher writes and rotates that itself
BOOTSTRAP_TRIES, BOOTSTRAP_WAIT = 3, 2             # `bootstrap` can fail while the agent just booted out is leaving
HARNESS_TIMEOUT = 300                              # seconds
LAUNCHCTL_TIMEOUT = 120                            # `bootout` waits for a watcher that is in the middle of a swap
DETAIL_LINES = 3                                   # lines of a failing status bar test that are shown

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


# --------------------------------------------------------------------------- locations

def _location(variable: str, default: Path) -> Path:
    value = os.environ.get(variable)
    return Path(value).expanduser() if value else default


@dataclass(frozen=True)
class Where:
    """The places the installer writes to besides `Paths`. Each has an environment variable and a real default."""
    launch_agents: Path      # $CC_ACCOUNTS_LAUNCH_AGENTS or ~/Library/LaunchAgents
    bin_link: Path           # $CC_ACCOUNTS_BIN_LINK or /usr/local/bin/acct
    skills_dir: Path         # $CC_ACCOUNTS_SKILLS_DIR or ~/.claude/skills
    spike_index: Path        # $CC_ACCOUNTS_SPIKE_INDEX or ~/.cc-accounts-spike/index.json
    statusline: Path         # $CC_ACCOUNTS_STATUSLINE or ~/.claude/statusline.sh
    statusline_test: Path    # $CC_ACCOUNTS_STATUSLINE_TEST or ~/.claude/statusline-test.sh
    backups: Path            # $CC_ACCOUNTS_BACKUPS or ~/.claude/backups

    @staticmethod
    def from_env() -> "Where":
        user_home = Path(os.path.expanduser("~"))
        return Where(
            launch_agents=_location("CC_ACCOUNTS_LAUNCH_AGENTS", user_home / "Library" / "LaunchAgents"),
            bin_link=_location("CC_ACCOUNTS_BIN_LINK", Path("/usr/local/bin/acct")),
            skills_dir=_location("CC_ACCOUNTS_SKILLS_DIR", user_home / ".claude" / "skills"),
            spike_index=_location("CC_ACCOUNTS_SPIKE_INDEX", user_home / ".cc-accounts-spike" / "index.json"),
            statusline=_location("CC_ACCOUNTS_STATUSLINE", user_home / ".claude" / "statusline.sh"),
            statusline_test=_location("CC_ACCOUNTS_STATUSLINE_TEST", user_home / ".claude" / "statusline-test.sh"),
            backups=_location("CC_ACCOUNTS_BACKUPS", user_home / ".claude" / "backups"),
        )


# --------------------------------------------------------------------------- small helpers

def _clean(text: str) -> str:
    """One plain line: no colour codes, no control characters, runs of blanks squeezed."""
    return " ".join(_CONTROL.sub(" ", _ANSI.sub("", text)).split())


def _why(error: BaseException) -> str:
    return _clean(error.strerror if isinstance(error, OSError) and error.strerror else type(error).__name__)


def _plural(number: int, one: str, many: str) -> str:
    return "%d %s" % (number, one if number == 1 else many)


def _put(path: Path, data: bytes, mode: int) -> None:
    """Write `data` to `path` through a temporary file next to it, which gets `mode`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, str(path))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def app_dir(p: Paths) -> Path:
    """Where the installed copy of the program lives."""
    return p.home / APP


def _not_run(after: int, say) -> None:
    """The line under a step that stopped the install: which later steps were not run."""
    say("     steps not run: " + ", ".join("%d %s" % step for step in LATER_STEPS if step[0] > after))


def _launchctl(run: Callable, args: List[str]) -> Tuple[int, str]:
    """(exit code, first line of what launchctl said); (-1, a fixed text) when it could not run."""
    try:
        done = run(["launchctl"] + args, capture_output=True, text=True, timeout=LAUNCHCTL_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return -1, "launchctl could not run"
    text = ((done.stderr or "") + (done.stdout or "")).strip()
    return done.returncode, _clean(text.splitlines()[0]) if text else ""


# --------------------------------------------------------------------------- step 2: the spike

def _spike_names(index: Path) -> Tuple[List[str], int]:
    """The account names in the spike's index file in migration order (`kz`, `pers`, then the rest
    alphabetically), and how many entries were not account names. A missing or odd file is no names."""
    try:
        raw = json.loads(index.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], 0
    if not isinstance(raw, list):
        return [], 0
    names = {n for n in raw if isinstance(n, str) and store.NAME_PATTERN.fullmatch(n)}
    ordered = sorted(names, key=lambda n: (SPIKE_ORDER.index(n) if n in SPIKE_ORDER else len(SPIKE_ORDER), n))
    return ordered, len(raw) - len(names)


def _expires(login: dict) -> float:
    """`expiresAt` of a login (milliseconds); 0 when it is missing or not a number."""
    value = login.get("expiresAt")
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _parked_is_newer(kc, s: store.Settings, login: dict) -> bool:
    """Whether `login` belongs to an account that is already known and whose parked login (usable as a
    switch needs it: `swap.usable_parked`) does not end before it. Renewing a login changes both tokens and
    kills the old refresh token, so a spike copy that is not newer than the parked one is a dead login: it
    must not replace it. A parked item that is missing or not usable does not count. A keychain error is
    raised."""
    uuid = login.get("accountUuid")
    if not (isinstance(uuid, str) and uuid and login.get("refreshToken")
            and any(a.uuid == uuid for a in s.accounts)):
        return False
    item = kc.read(PARK_SERVICE, uuid)
    return swap.usable_parked(item, uuid) and _expires(item["claudeAiOauth"]) >= _expires(login)


def _delete_spike(kc, name: str) -> Optional[str]:
    """Delete the spike item; None when done, else why not."""
    try:
        kc.delete(SPIKE_SERVICE, name)
    except KeychainError as error:
        return _clean(str(error))
    return None


def _migrate_one(p: Paths, kc, s: store.Settings, name: str) -> Tuple[str, str]:
    """Move one spike login into the tool's own Keychain item. Returns the outcome ("done", "missing" = no
    such spike item, "skipped" = an item with nothing to move, "failed") and a line about it. The spike item
    is deleted only after the parked copy was read back and holds the same login (or after the parked login
    was found to be newer and was kept); it stays in every other case."""
    try:
        item = kc.read(SPIKE_SERVICE, name)
        if item is None:
            return "missing", "no spike item in the Keychain (already migrated?)"
        login = item.get("claudeAiOauth")
        identity = item.get("oauthAccount")
        if not isinstance(login, dict) or not isinstance(identity, dict):
            return "skipped", "skipped, the item has no login or no account details; it was left in place"
        if _parked_is_newer(kc, s, login):
            trouble = _delete_spike(kc, name)
            if trouble:
                return "failed", "the parked login is newer and was kept, but the spike item could not be " \
                                 "deleted: " + trouble
            return "done", "the parked login is newer, kept it; spike item deleted"
        account = swap.park(p, kc, s, login, identity, name=name, label=SPIKE_LABELS.get(name))
        back = kc.read(PARK_SERVICE, account.uuid)
        if not isinstance(back, dict) or back.get("claudeAiOauth") != login:
            return "failed", "not migrated, the parked copy did not read back identically; " \
                             "the spike item was left in place"
    except (KeychainError, ValueError) as error:
        return "failed", "not migrated, %s; the spike item was left in place" % _clean(str(error))
    try:
        store.save_settings(p, s)       # the settings name the account before its only other copy goes
    except OSError as error:
        return "failed", "parked as %s, but the settings could not be saved (%s); the spike item was left " \
                         "in place" % (account.email, _why(error))
    trouble = _delete_spike(kc, name)
    if trouble:
        return "failed", "parked as %s, but the spike item could not be deleted: %s" % (account.email, trouble)
    return "done", "parked as %s, spike item deleted" % account.email


def _migrate(p: Paths, kc, s: store.Settings, st: store.State, where: Where, now: int, say) -> bool:
    """Step 2. Returns whether it went without a problem."""
    ok = True
    names, ignored = _spike_names(where.spike_index)
    done, trouble, notes = [], 0, []
    for name in names:
        outcome, text = _migrate_one(p, kc, s, name)
        notes.append("%s: %s" % (name, text))
        if outcome == "done":
            done.append(name)
        elif outcome != "missing":
            trouble += 1
            if outcome == "failed":
                ok = False                  # a skipped item (no login to move) is told, but is no failure
    parts = []
    if done:
        parts.append("migrated " + ", ".join(done))
    if trouble:
        parts.append("attention needed for %s (see below)" % _plural(trouble, "spike item", "spike items"))
    if ignored:
        parts.append("%s ignored" % _plural(ignored, "spike index entry", "spike index entries"))
    held_back = st.hold_back
    try:
        adopted = swap.adopt_live(p, kc, s, st, now)
    except (KeychainError, ValueError) as error:
        adopted = None
        ok = False
        notes.append("the signed-in login could not be adopted: %s" % _clean(str(error)))
    st.hold_back = held_back            # adopting a login sets it; installing is not a login by hand
    if adopted is not None:
        kind, _, who = adopted.partition(":")
        parts.append("the signed-in login %s account %s" % ("was added as" if kind == "added" else "is", who))
    say("2. " + ("; ".join(parts) if parts else "nothing to migrate"))
    for note in notes:
        say("     " + note)
    return ok


# --------------------------------------------------------------------------- step 3: claude

def _version_key(name: str) -> Tuple[Tuple[int, ...], str]:
    return tuple(int(n) for n in re.findall(r"\d+", name)), name


def _find_claude() -> Optional[str]:
    """The absolute path of `claude`: the first on the PATH, else the newest `~/.nvm/versions/node/*/bin/claude`."""
    found = shutil.which("claude")
    if found:
        return os.path.abspath(found)
    nvm = Path(os.path.expanduser("~")) / ".nvm" / "versions" / "node"
    candidates = [c for c in nvm.glob("*/bin/claude") if c.is_file() and os.access(str(c), os.X_OK)]
    candidates.sort(key=lambda c: _version_key(c.parent.parent.name))
    return str(candidates[-1]) if candidates else None


def _claude(s: store.Settings, say) -> None:
    found = _find_claude()
    if found is None:
        say('3. claude was not found; the setting stays "%s"' % _clean(s.claude_bin))
        return
    s.claude_bin = found
    say("3. claude is at %s" % found)


# --------------------------------------------------------------------------- step 4: the copy

def _fill(folder: Path) -> None:
    """Copy the program (the parts in COPIED, without byte code) from the running repository into `folder`."""
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    for name in COPIED:
        source = REPO / name
        if source.is_dir():
            shutil.copytree(str(source), str(folder / name), ignore=ignore)
        else:
            shutil.copy2(str(source), str(folder / name))


def _make_private(folder: Path) -> None:
    """`folder` and every folder in it APP_DIR_MODE, every file APP_FILE_MODE, the launcher LAUNCHER_MODE."""
    os.chmod(str(folder), APP_DIR_MODE)
    for root, dirs, files in os.walk(str(folder)):
        for name in dirs:
            os.chmod(os.path.join(root, name), APP_DIR_MODE)
        for name in files:
            os.chmod(os.path.join(root, name), APP_FILE_MODE)
    os.chmod(str(folder / "acct"), LAUNCHER_MODE)


def _copy_program(p: Paths, say) -> bool:
    """Step 4. Copy the program into a temporary folder beside `<home>/app`, then put it in place of the
    previous copy as a whole (the previous copy is moved aside, the new one renamed in, the previous one
    removed). Whatever goes wrong (an interruption too) removes the temporary folder and leaves the previous
    copy where it was. Returns whether the new copy is in place."""
    app = app_dir(p)
    had_copy = app.is_dir()
    fresh = stranded = None
    try:
        fresh = Path(tempfile.mkdtemp(dir=str(p.home), prefix=APP + ".", suffix=".tmp"))
        _fill(fresh)
        _make_private(fresh)
        if had_copy:
            old = fresh.with_suffix(".old")
            os.rename(str(app), str(old))
            try:
                os.rename(str(fresh), str(app))
            except BaseException:
                try:
                    os.rename(str(old), str(app))             # the previous copy goes back
                except OSError:
                    stranded = old
                raise
            fresh = None
            shutil.rmtree(str(old), ignore_errors=True)
        else:
            os.rename(str(fresh), str(app))
            fresh = None
    except OSError as error:
        if stranded is not None:
            where_old = "the previous copy is in %s" % stranded
        else:
            where_old = "the previous copy stays" if had_copy else "there was no copy before"
        say("4. the program could not be copied to %s: %s; %s" % (app, _why(error), where_old))
        return False
    finally:
        if fresh is not None:
            shutil.rmtree(str(fresh), ignore_errors=True)
    say("4. program copied to %s" % app)
    return True


# --------------------------------------------------------------------------- step 5: the link

def _link(p: Paths, where: Where, say) -> bool:
    link, target = where.bin_link, app_dir(p) / "acct"
    try:
        if link.is_symlink():
            if os.readlink(str(link)) == str(target):
                say("5. %s already points to %s" % (link, target))
                return True
            link.unlink()
        elif os.path.lexists(str(link)):
            say("5. %s is a file, not a link; it was left alone (move it away and run acct install again)" % link)
            return False
        link.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(str(target), str(link))
    except OSError as error:
        say("5. could not link %s: %s" % (link, _why(error)))
        return False
    say("5. %s -> %s" % (link, target))
    return True


# --------------------------------------------------------------------------- step 6: the status bar

Snapshot = Optional[Tuple[bytes, int]]          # a file's content and mode; None when there is no file


def _snapshot(path: Path) -> Snapshot:
    try:
        return path.read_bytes(), stat.S_IMODE(os.stat(str(path)).st_mode)
    except FileNotFoundError:
        return None


def _restore(before: Dict[Path, Snapshot]) -> List[str]:
    """Put the earlier files back (remove the copies when there was no earlier file). Returns the names of
    the files that could not be put back."""
    failed = []
    for path, shot in before.items():
        try:
            if shot is None:
                with contextlib.suppress(FileNotFoundError):
                    path.unlink()
            else:
                _put(path, shot[0], shot[1])
        except OSError:
            failed.append(path.name)
    return failed


def _write_accounts_file(p: Paths, kc, now: int) -> None:
    with store.locked(p):
        s, st = store.load_settings(p), store.load_state(p)
        store.write_bar_conf(p, store.bar_conf(s, st, swap.login_ends(kc, s), now))


def _why_failed(done) -> List[str]:
    """What to show of a failing status bar test: its FAILED lines; without one, the first line of its
    errors, else the last line it printed (a missing `jq` says so only on stderr)."""
    shown = [_clean(l) for l in (done.stdout or "").splitlines() if "FAILED" in l]
    if shown:
        return shown[:DETAIL_LINES]
    for lines in ([l for l in (done.stderr or "").splitlines() if l.strip()][:1],
                  [l for l in (done.stdout or "").splitlines() if l.strip()][-1:]):
        if lines:
            return [_clean(lines[0])]
    return []


def _install_bar(before: Dict[Path, Snapshot], wanted, where: Where, run: Callable, now: int, say) -> bool:
    """Back up, copy and test the status bar; on a problem the earlier files are put back. True when the
    new bar is installed and passed its test."""
    stamp = time.strftime("%Y-%m-%d-%H%M", time.localtime(now))
    try:
        where.backups.mkdir(parents=True, exist_ok=True)
        for dst, shot in before.items():
            if shot is not None:
                shutil.copy2(str(dst), str(where.backups / ("%s.%s" % (dst.name, stamp))))
        for data, dst in wanted:
            _put(dst, data, 0o755)
    except OSError as error:
        failed = _restore(before)
        say("6. the status bar could not be installed: %s%s" % (_why(error), _not_restored(failed, where)))
        return False
    try:
        done = run(["/bin/bash", str(where.statusline_test), str(where.statusline)],
                   capture_output=True, text=True, timeout=HARNESS_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as error:
        failed = _restore(before)
        say("6. the status bar test could not run (%s); the earlier files are back%s"
            % (_why(error), _not_restored(failed, where)))
        return False
    if done.returncode != 0:
        failed = _restore(before)
        say("6. the status bar test failed (exit %d); the earlier files are back%s"
            % (done.returncode, _not_restored(failed, where)))
        for line in _why_failed(done):
            say("     " + line)
        return False
    say("6. status bar installed (earlier files, if any, are in %s)" % where.backups)
    return True


def _status_bar(p: Paths, kc, where: Where, run: Callable, now: int, say) -> Tuple[bool, bool]:
    """Step 6, from the copy. Returns (without a problem, carry on with the next steps). Any interruption
    (Ctrl-C, a signal) while the new files are in place puts the earlier ones back before it goes on, so an
    untested bar never stays installed."""
    try:
        wanted = [((app_dir(p) / "statusline" / name).read_bytes(), dst)
                  for name, dst in (("statusline.sh", where.statusline), ("statusline-test.sh", where.statusline_test))]
        before = {dst: _snapshot(dst) for _, dst in wanted}
    except OSError as error:
        say("6. the status bar files cannot be read: %s" % _why(error))
        _not_run(6, say)
        return False, False
    if all(before[dst] is not None and before[dst][0] == data for data, dst in wanted):
        say("6. status bar already up to date")
    else:
        try:
            installed = _install_bar(before, wanted, where, run, now, say)
        except BaseException:
            _restore(before)
            raise
        if not installed:
            _not_run(6, say)
            return False, False
    ok = True
    try:
        _write_accounts_file(p, kc, now)
    except OSError as error:
        say("     the accounts file of the status bar could not be written: %s" % _why(error))
        ok = False
    if _refresh_too_slow(p):
        say("     " + REFRESH_NOTE)
    return ok, True


def _refresh_too_slow(p: Paths) -> bool:
    """Whether Claude Code's settings.json says the status line is refreshed less often than every
    REFRESH_LIMIT seconds (or not on a timer at all). Only read, never written; a file that is missing or
    cannot be read says nothing."""
    try:
        data = json.loads((p.claude_dir / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    line = data.get("statusLine")
    interval = line.get("refreshInterval") if isinstance(line, dict) else None
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        return True
    return interval > REFRESH_LIMIT


def _not_restored(failed: List[str], where: Where) -> str:
    return "; could not put back %s (copies are in %s)" % (", ".join(failed), where.backups) if failed else ""


# --------------------------------------------------------------------------- step 7: the skills

def _copy_skill(source: Path, target: Path) -> None:
    """Copy the skill folder `source` over `target`. The skill's own folders and files get SKILL_DIR_MODE
    and SKILL_FILE_MODE, not the private modes of the copy they come from; other files in `target` stay
    as they are."""
    shutil.copytree(str(source), str(target), dirs_exist_ok=True)
    for path in [source] + sorted(source.rglob("*")):
        os.chmod(str(target / path.relative_to(source)), SKILL_DIR_MODE if path.is_dir() else SKILL_FILE_MODE)


def _retire_skill(folder: Path, text: str) -> Optional[str]:
    """Take away the SKILL.md of a skill the tool no longer brings, when it still holds exactly `text` (the
    tool's own file, not one the owner wrote or changed), and the folder when nothing else is in it. Returns
    the line to print, or None when nothing of the tool's was there. Raises OSError."""
    file = folder / "SKILL.md"
    if folder.is_symlink() or file.is_symlink() or not file.is_file():
        return None
    if file.read_bytes() != text.encode("utf-8"):
        return None
    file.unlink()
    if any(folder.iterdir()):
        return "removed the earlier %s skill of the tool from %s; the other files stay" % (folder.name, folder)
    folder.rmdir()
    return "removed the earlier %s skill of the tool (%s)" % (folder.name, folder)


def _retire_skills(where: Where, say, indent: str = "") -> bool:
    ok = True
    for name, text in RETIRED_SKILLS.items():
        folder = where.skills_dir / name
        try:
            line = _retire_skill(folder, text)
        except OSError as error:
            ok = False
            line = "could not remove the earlier %s skill of the tool (%s): %s" % (name, folder, _why(error))
        if line:
            say(indent + line)
    return ok


def _skills(p: Paths, where: Where, say) -> bool:
    try:
        where.skills_dir.mkdir(parents=True, exist_ok=True)
        for name in SKILLS:
            _copy_skill(app_dir(p) / "skills" / name, where.skills_dir / name)
    except OSError as error:
        say("7. the skills could not be copied to %s: %s" % (where.skills_dir, _why(error)))
        return False
    say("7. %s %s copied to %s" % ("skill" if len(SKILLS) == 1 else "skills", " and ".join(SKILLS),
                                   where.skills_dir))
    return _retire_skills(where, say, "     ")


# --------------------------------------------------------------------------- step 8: the launch agent

def _agent_path(claude_bin: str) -> str:
    """The agent's PATH: the system folders first, then the folder of `claude_bin` and the folder of the
    program that link points to, each once and only when `claude_bin` is an absolute path."""
    entries = AGENT_PATH.split(":")
    if os.path.isabs(claude_bin):
        for folder in (os.path.dirname(claude_bin), os.path.dirname(os.path.realpath(claude_bin))):
            if folder not in entries:
                entries.append(folder)
    return ":".join(entries)


def agent_plist(p: Paths, claude_bin: str) -> dict:
    """The launch agent: runs the copy's `acct watch`, restarts it when it ends, and gives it a PATH with
    the folders of `claude` (a native program behind a link in the node folder, so both the folder of the
    link and the folder of the program). Its own output goes to a file the watcher does not use for its
    log; the umask makes launchd create that file private."""
    log = str(p.home / WATCHER_LOG)
    return {
        "Label": AGENT_LABEL,
        "ProgramArguments": ["/usr/bin/python3", "-I", str(app_dir(p) / "acct"), "watch"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ExitTimeOut": 90,               # a tick in the middle of a swap must not be killed
        "ThrottleInterval": 10,
        "ProcessType": "Background",
        "Umask": AGENT_UMASK,
        "EnvironmentVariables": {"PATH": _agent_path(claude_bin)},
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }


def _agent(p: Paths, where: Where, claude_bin: str, run: Callable, sleep: Callable, say) -> bool:
    plist = where.launch_agents / (AGENT_LABEL + ".plist")
    try:
        _put(plist, plistlib.dumps(agent_plist(p, claude_bin)), 0o644)
    except OSError as error:
        say("8. the launch agent file %s could not be written: %s" % (plist, _why(error)))
        return False
    domain = "gui/%d" % os.getuid()
    _launchctl(run, ["bootout", "%s/%s" % (domain, AGENT_LABEL)])          # fails when it was not loaded: fine
    for attempt in range(BOOTSTRAP_TRIES):
        code, said = _launchctl(run, ["bootstrap", domain, str(plist)])
        if code == 0:
            say("8. launch agent %s loaded; it runs the watcher" % AGENT_LABEL)
            return True
        if attempt + 1 < BOOTSTRAP_TRIES:
            sleep(BOOTSTRAP_WAIT)
    say("8. launch agent could not be loaded: %s" % (said or "launchctl exit %d" % code))
    return False


# --------------------------------------------------------------------------- install and uninstall

def install(p: Paths, kc, where: Where, out, *, run: Callable = subprocess.run,
            now: Optional[Callable[[], float]] = None, sleep: Callable = time.sleep) -> int:
    """Run the eight steps and print one line for each on `out`. Returns 0, or 1 when a step had a problem.
    `run` starts every process (`launchctl`, the status bar test), `now` is the clock, `sleep` the wait
    between two tries of `launchctl bootstrap`."""
    def say(text: str) -> None:
        print(text, file=out)

    clock = int((time.time if now is None else now)())
    ok = True
    p.home.mkdir(parents=True, exist_ok=True)
    os.chmod(str(p.home), 0o700)
    say("1. home folder %s is ready" % p.home)

    with store.locked(p):                                                    # steps 2 and 3
        first = not (p.home / store.SETTINGS_FILE).exists()
        s, st = store.load_settings(p), store.load_state(p)
        if first:
            s.auto = False                  # the watcher starts with the agent; the owner turns switching on
        try:
            ok = _migrate(p, kc, s, st, where, clock, say) and ok
            _claude(s, say)
        finally:
            store.save_settings(p, s)
            store.save_state(p, st)
        claude_bin = s.claude_bin

    if _copy_program(p, say):
        ok = _link(p, where, say) and ok
        bar_ok, carry_on = _status_bar(p, kc, where, run, clock, say)
        ok = bar_ok and ok
        if carry_on:
            ok = _skills(p, where, say) and ok
            ok = _agent(p, where, claude_bin, run, sleep, say) and ok
    else:
        _not_run(4, say)
        ok = False
    if first:
        say('automatic switching is OFF: turn it on with "acct auto on"')
    return 0 if ok else 1


def _points_into(link: Path, folder: Path) -> bool:
    target = Path(os.path.normpath(os.path.join(os.path.dirname(str(link)), os.readlink(str(link)))))
    return target == folder or folder in target.parents


def _is_ours(p: Paths, link: Path) -> bool:
    """Whether `link` is a symlink into the installed copy, or into this repository (what installs before
    the copy made)."""
    return link.is_symlink() and (_points_into(link, app_dir(p)) or _points_into(link, REPO))


def _remove_skill(folder: Path, own: Path) -> str:
    """Remove from `folder` only the files the program's own skill folder `own` has, then the folders
    that are empty after that (the skill folder too). Returns the line to print. Raises OSError."""
    if folder.is_symlink():
        folder.unlink()
        return "removed %s" % folder
    files = sorted(f.relative_to(own) for f in own.rglob("*") if f.is_file()) if own.is_dir() else []
    for relative in files:
        target = folder / relative
        if target.is_symlink() or target.is_file():
            target.unlink()
    for relative in sorted({r.parent for r in files} - {Path(".")}, key=lambda r: len(r.parts), reverse=True):
        with contextlib.suppress(OSError):
            (folder / relative).rmdir()                          # only when empty
    if any(folder.iterdir()):
        return "removed the files of the tool from %s; the other files stay" % folder
    folder.rmdir()
    return "removed %s" % folder


def _accounts_only(p: Paths, say) -> bool:
    """Rewrite the status bar's accounts file with the account lines alone: once the watcher is gone no
    mark or note would ever be brought up to date. A missing file stays missing."""
    if not p.bar_conf.exists():
        return True
    try:
        with store.locked(p):
            store.write_bar_conf(p, store.bar_conf_plain(store.load_settings(p)))
    except store.StoreBusy:
        say("could not rewrite the status bar's accounts file: another acct command or the watcher is busy")
        return False
    except (OSError, ValueError) as error:
        say("could not rewrite the status bar's accounts file: %s" % _why(error))
        return False
    say("the status bar's accounts file now lists the accounts without marks")
    return True


def uninstall(p: Paths, where: Where, out, *, run: Callable = subprocess.run) -> int:
    """Boot the launch agent out and remove it, the `acct` link (only a link into the copy or this
    repository), the files of the tool's skill (and of one it brought earlier), and the copy of the program;
    then rewrite the status bar's accounts file without marks. A launch agent file that could not be removed
    keeps the copy too: launchd would otherwise restart a program that is gone every few seconds. Parked
    logins and settings stay: this takes no keychain. Returns 0, or 1 when something could not be removed."""
    def say(text: str) -> None:
        print(text, file=out)

    ok = True
    _launchctl(run, ["bootout", "gui/%d/%s" % (os.getuid(), AGENT_LABEL)])      # fails when it was not loaded: fine
    plist = where.launch_agents / (AGENT_LABEL + ".plist")
    agent_left = False
    try:
        if plist.exists():
            plist.unlink()
            say("launch agent removed")
    except OSError as error:
        ok = False
        agent_left = True
        say("could not remove %s: %s" % (plist, _why(error)))
    try:
        if _is_ours(p, where.bin_link):
            where.bin_link.unlink()
            say("removed %s" % where.bin_link)
        elif os.path.lexists(str(where.bin_link)):
            say("left %s alone: it is not a link to this tool" % where.bin_link)
    except OSError as error:
        ok = False
        say("could not remove %s: %s" % (where.bin_link, _why(error)))
    for name in SKILLS:
        folder = where.skills_dir / name
        if not (folder.is_symlink() or folder.exists()):
            continue
        try:
            say(_remove_skill(folder, REPO / "skills" / name))
        except OSError as error:
            ok = False
            say("could not remove %s: %s" % (folder, _why(error)))
    ok = _retire_skills(where, say) and ok
    app = app_dir(p)
    try:
        if app.is_dir() and not app.is_symlink():
            if agent_left:
                say("the program copy in %s was kept: the launch agent file is still there" % app)
            else:
                shutil.rmtree(str(app))
                say("removed %s" % app)
    except OSError as error:
        ok = False
        say("could not remove %s: %s" % (app, _why(error)))
    ok = _accounts_only(p, say) and ok
    say("the status bar was not restored: the new one works without the tool")
    say("parked logins and settings are kept in the Keychain (service %s) and %s" % (PARK_SERVICE, p.home))
    return 0 if ok else 1
