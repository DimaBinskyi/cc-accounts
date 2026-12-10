import calendar
import copy
import io
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest import mock

from ccaccounts import cli, install, store
from ccaccounts.keychain import FakeKeychain, KeychainError
from ccaccounts.paths import LIVE_SERVICE, PARK_SERVICE, Paths
from ccaccounts.store import Account, Settings


def ts(year, month, day, hour=0, minute=0):
    """Epoch seconds of a UTC time (the tests run in UTC, see InstallTestCase.setUp)."""
    return calendar.timegm((year, month, day, hour, minute, 0))


NOW = ts(2026, 12, 9, 20, 0)
STAMP = "2026-12-09-2000"
USER = "tester"
SECRET = "tok-secret-"                   # every token value below contains this; it must never be printed
SPIKE = "cc-accounts-spike"
KZ, PERS, NEW, ABC = "uuid-kz-0001", "uuid-pers-0002", "uuid-new-0003", "uuid-abc-0004"
LIVE = (LIVE_SERVICE, USER)
ENDS = ts(2027, 1, 7, 12)
OFF_LINE = 'automatic switching is OFF: turn it on with "acct auto on"'
OLD_SCRIPT, OLD_HARNESS = b"#!/bin/bash\necho old bar\n", b"#!/bin/bash\necho old harness\n"
REPO_BAR = install.REPO / "statusline"
NOT_RUN_7_8 = "     steps not run: 7 skills, 8 launch agent"
NOT_RUN_5_8 = "     steps not run: 5 link, 6 status bar, 7 skills, 8 launch agent"
REFRESH_NOTE = ('     note: add "refreshInterval": 60 to statusLine in settings.json, or stalled panes are '
                'forgotten after two hours')


def login(uuid, tag, sub="team"):
    return {
        "accessToken": SECRET + "access-" + tag,
        "refreshToken": SECRET + "refresh-" + tag,
        "expiresAt": (NOW + 8 * 3600) * 1000,
        "refreshTokenExpiresAt": ENDS * 1000,
        "accountUuid": uuid,
        "subscriptionType": sub,
        "scopes": ["user:inference", "user:profile"],
    }


def identity(uuid, email, org):
    return {"accountUuid": uuid, "emailAddress": email, "organizationName": org}


KZ_ID = identity(KZ, "kz@example.com", "Example Team")
PERS_ID = identity(PERS, "pers@example.com", "Personal")
NEW_ID = identity(NEW, "new@example.com", "New")
ABC_ID = identity(ABC, "abc@example.com", "Abc")


def mode_of(path):
    return stat.S_IMODE(os.stat(path).st_mode)


class Keychain(FakeKeychain):
    """FakeKeychain that logs what the installer asks of it (not the read-back inside a write).
    `on_write(service, account)` runs before each write; `tamper` makes reads of parked items differ."""

    def __init__(self):
        super().__init__()
        self.ops = []
        self.on_write = None
        self.fail_delete = False
        self.tamper = False
        self._writing = False

    def read(self, service, account):
        item = super().read(service, account)
        if not self._writing:
            self.ops.append(("read", service, account))
            if self.tamper and service == PARK_SERVICE and item:
                item["claudeAiOauth"]["accessToken"] += "-other"
        return item

    def write(self, service, account, obj):
        self.ops.append(("write", service, account))
        if self.on_write:
            self.on_write(service, account)
        self._writing = True
        try:
            super().write(service, account, obj)
        finally:
            self._writing = False

    def delete(self, service, account):
        self.ops.append(("delete", service, account))
        if self.fail_delete:
            raise KeychainError("deleting keychain service %r failed (simulated)" % service)
        super().delete(service, account)


class FakeRun:
    """Stands in for subprocess.run. It answers `launchctl` and the status bar harness, records every call
    and what the world looked like at that moment, and fails on anything else."""

    def __init__(self, test):
        self.test = test
        self.calls = []
        self.lock_free = []                           # for each call: was the store lock free?
        self.harness_saw = []                         # the installed script and harness when the harness ran
        self.harness = (0, "all cases printed a bar and exited 0\n")
        self.harness_err = ""                         # what the harness writes on stderr
        self.bootout = (3, "Boot-out failed: 3: No such process\n")
        self.bootstrap = [(0, "")]                    # answers in turn; the last one repeats

    def __call__(self, argv, **kwargs):
        argv = list(argv)
        self.calls.append(argv)
        self.lock_free.append(self.test.lock_is_free())
        if argv[0] == "/bin/bash":
            where = self.test.where
            self.harness_saw.append((where.statusline.read_bytes(), where.statusline_test.read_bytes()))
            code, text = self.harness
        elif argv[:2] == ["launchctl", "bootout"]:
            code, text = self.bootout
        elif argv[:2] == ["launchctl", "bootstrap"]:
            code, text = self.bootstrap[0]
            if len(self.bootstrap) > 1:
                self.bootstrap.pop(0)
        else:
            raise AssertionError("an unexpected process was started: %r" % (argv,))
        return CompletedProcess(argv, code, stdout=text if argv[0] == "/bin/bash" else "",
                                stderr=self.harness_err if argv[0] == "/bin/bash" else text)

    def launchctl(self):
        return [c for c in self.calls if c[0] == "launchctl"]


class InstallTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cbin = self.tmp / "cbin"
        env = {
            "HOME": str(self.tmp / "h"),            # stays empty: nothing may land in a default location
            "USER": USER,
            "TZ": "UTC",
            "PATH": str(self.cbin),
            "CC_ACCOUNTS_HOME": str(self.tmp / "home"),
            "STATUSLINE_STATE_DIR": str(self.tmp / "bar"),
            "STATUSLINE_ACCOUNTS_CONF": str(self.tmp / "bar" / "accounts.conf"),
            "CC_ACCOUNTS_CLAUDE_JSON": str(self.tmp / "cj" / "claude.json"),
            "CC_ACCOUNTS_CLAUDE_DIR": str(self.tmp / "claude"),
            "CC_ACCOUNTS_LAUNCH_AGENTS": str(self.tmp / "agents"),
            "CC_ACCOUNTS_BIN_LINK": str(self.tmp / "usrbin" / "acct"),
            "CC_ACCOUNTS_SKILLS_DIR": str(self.tmp / "skills"),
            "CC_ACCOUNTS_SPIKE_INDEX": str(self.tmp / "spike" / "index.json"),
            "CC_ACCOUNTS_STATUSLINE": str(self.tmp / "sl" / "statusline.sh"),
            "CC_ACCOUNTS_STATUSLINE_TEST": str(self.tmp / "sl" / "statusline-test.sh"),
            "CC_ACCOUNTS_BACKUPS": str(self.tmp / "backups"),
        }
        self.addCleanup(time.tzset)               # runs after the environment is restored
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        time.tzset()
        guard = mock.patch.object(subprocess, "run", side_effect=AssertionError("a real process was started"))
        guard.start()
        self.addCleanup(guard.stop)

        self.p = Paths.from_env()
        self.where = install.Where.from_env()
        self.app = self.p.home / "app"
        self.p.claude_dir.mkdir(parents=True)
        self.p.claude_json.parent.mkdir(parents=True)
        self.cbin.mkdir()
        self.claude = self.cbin / "claude"
        self.claude.write_text("#!/bin/sh\n")
        self.claude.chmod(0o755)

        self.kc = Keychain()
        self.run = FakeRun(self)
        self.sleeps = []
        self.park_spike("kz", login(KZ, "kz-1"), KZ_ID)
        self.park_spike("pers", login(PERS, "pers-1", sub="max"), PERS_ID)
        self.write_index(["pers", "kz"])
        self.kc.items[LIVE] = {"claudeAiOauth": login(KZ, "kz-1"), "mcpOAuth": {"a": {"accessToken": SECRET + "mcp"}}}
        self.p.claude_json.write_text(json.dumps({"oauthAccount": KZ_ID}), encoding="utf-8")

    # --- the world ---------------------------------------------------------------------

    def park_spike(self, name, the_login, the_identity):
        self.kc.items[(SPIKE, name)] = {"claudeAiOauth": the_login, "oauthAccount": the_identity,
                                        "parkedAt": "2026-12-01 10:00:00"}

    def write_index(self, names):
        self.where.spike_index.parent.mkdir(parents=True, exist_ok=True)
        self.where.spike_index.write_text(json.dumps(names), encoding="utf-8")

    def write_old_bar(self):
        self.where.statusline.parent.mkdir(parents=True, exist_ok=True)
        self.where.statusline.write_bytes(OLD_SCRIPT)
        self.where.statusline_test.write_bytes(OLD_HARNESS)
        self.where.statusline.chmod(0o755)
        self.where.statusline_test.chmod(0o644)

    def settings(self):
        return store.load_settings(self.p)

    def state(self):
        return store.load_state(self.p)

    def edit_settings(self, change):
        s = self.settings()
        change(s)
        store.save_settings(self.p, s)

    def edit_state(self, change):
        st = self.state()
        change(st)
        store.save_state(self.p, st)

    def parked(self, uuid):
        return self.kc.items.get((PARK_SERVICE, uuid))

    def names(self):
        return [a.name for a in self.settings().accounts]

    def lock_is_free(self):
        try:
            with store.locked(self.p, timeout=0.05):
                return True
        except store.StoreBusy:
            return False

    def tree(self):
        """Every file, link and folder under the temporary folder: what a second run must leave unchanged."""
        found = {}
        for path in sorted(self.tmp.rglob("*")):
            key = str(path.relative_to(self.tmp))
            if path.is_symlink():
                found[key] = ("link", os.readlink(str(path)))
            elif path.is_file():
                found[key] = ("file", path.read_bytes(), mode_of(path))
            else:
                found[key] = ("folder",)
        return found

    # --- driving -----------------------------------------------------------------------

    def sleep(self, seconds):
        self.sleeps.append(seconds)

    def go(self, **kwargs):
        """One `install`: (exit code, the printed lines). Every call also checks that no token was printed."""
        out = io.StringIO()
        seams = dict(run=self.run, now=lambda: NOW, sleep=self.sleep)
        seams.update(kwargs)
        code = install.install(self.p, self.kc, self.where, out, **seams)
        self.assertNotIn(SECRET, out.getvalue(), "a token value reached the output")
        return code, out.getvalue().splitlines()

    def ok(self):
        code, lines = self.go()
        self.assertEqual(code, 0, "install failed:\n" + "\n".join(lines))
        return lines

    def step(self, lines, number):
        """The one line of a step."""
        found = [l for l in lines if l.startswith("%d. " % number)]
        self.assertEqual(len(found), 1, "step %d printed %d lines:\n%s" % (number, len(found), "\n".join(lines)))
        return found[0]

    def take_down(self, **kwargs):
        out = io.StringIO()
        code = install.uninstall(self.p, self.where, out, **dict(dict(run=self.run), **kwargs))
        self.assertNotIn(SECRET, out.getvalue())
        return code, out.getvalue().splitlines()

    def acct(self, *argv, **seams):
        out, err = io.StringIO(), io.StringIO()
        kwargs = dict(paths=self.p, keychain=self.kc, now=lambda: NOW, sleep=self.sleep, run=self.run,
                      where=self.where, cmux=object())
        kwargs.update(seams)
        code = cli.main(list(argv), out=out, err=err, **kwargs)
        self.assertNotIn(SECRET, out.getvalue() + err.getvalue())
        return code, out.getvalue(), err.getvalue()


# ------------------------------------------------------------------------------- locations

class WhereTests(InstallTestCase):
    def test_every_location_is_read_from_its_environment_variable(self):
        want = {
            "launch_agents": "CC_ACCOUNTS_LAUNCH_AGENTS", "bin_link": "CC_ACCOUNTS_BIN_LINK",
            "skills_dir": "CC_ACCOUNTS_SKILLS_DIR", "spike_index": "CC_ACCOUNTS_SPIKE_INDEX",
            "statusline": "CC_ACCOUNTS_STATUSLINE", "statusline_test": "CC_ACCOUNTS_STATUSLINE_TEST",
            "backups": "CC_ACCOUNTS_BACKUPS",
        }
        for field, variable in want.items():
            with self.subTest(field):
                other = self.tmp / ("elsewhere-" + field)
                with mock.patch.dict(os.environ, {variable: str(other)}):
                    self.assertEqual(getattr(install.Where.from_env(), field), other)

    def test_the_defaults_are_the_real_places(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp / "h")}):
            for variable in [v for v in os.environ if v.startswith("CC_ACCOUNTS_")]:
                del os.environ[variable]
            where = install.Where.from_env()
        home = self.tmp / "h"
        self.assertEqual(where.launch_agents, home / "Library" / "LaunchAgents")
        self.assertEqual(where.bin_link, Path("/usr/local/bin/acct"))
        self.assertEqual(where.skills_dir, home / ".claude" / "skills")
        self.assertEqual(where.spike_index, home / ".cc-accounts-spike" / "index.json")
        self.assertEqual(where.statusline, home / ".claude" / "statusline.sh")
        self.assertEqual(where.statusline_test, home / ".claude" / "statusline-test.sh")
        self.assertEqual(where.backups, home / ".claude" / "backups")

    def test_nothing_is_written_outside_the_redirected_locations(self):
        self.ok()
        self.assertFalse((self.tmp / "h").exists(), "something landed in the default home")
        for place in (self.p.home, self.where.launch_agents, self.where.bin_link.parent, self.where.skills_dir,
                      self.where.statusline.parent, self.p.bar_conf.parent):
            self.assertTrue(place.exists(), place)


# ------------------------------------------------------------------------------- the lines

class OutputTests(InstallTestCase):
    def test_each_step_prints_one_numbered_line_in_order(self):
        lines = self.ok()
        numbered = [l for l in lines if re.match(r"\d\. ", l)]
        self.assertEqual([l[0] for l in numbered], list("12345678"), "\n".join(lines))
        self.assertEqual(lines[-1], OFF_LINE)

    def test_step_lines_name_what_was_done(self):
        lines = self.ok()
        self.assertEqual(self.step(lines, 1), "1. home folder %s is ready" % self.p.home)
        self.assertEqual(self.step(lines, 2), "2. migrated kz, pers; the signed-in login is account kz")
        self.assertEqual(self.step(lines, 3), "3. claude is at %s" % self.claude)
        self.assertEqual(self.step(lines, 4), "4. program copied to %s" % self.app)
        self.assertEqual(self.step(lines, 5), "5. %s -> %s" % (self.where.bin_link, self.app / "acct"))
        self.assertEqual(self.step(lines, 6), "6. status bar installed (earlier files, if any, are in %s)"
                         % self.where.backups)
        self.assertEqual(self.step(lines, 7), "7. skill acct copied to %s" % self.where.skills_dir)
        self.assertEqual(self.step(lines, 8), "8. launch agent com.dmytro.cc-accounts loaded; it runs the watcher")

    def test_home_is_private(self):
        self.ok()
        self.assertEqual(mode_of(self.p.home), 0o700)


# ------------------------------------------------------------------------------- step 2: migration

class MigrationTests(InstallTestCase):
    def test_migrates_spike_logins_and_deletes_them_after_read_back(self):
        self.ok()
        self.assertEqual(self.names(), ["kz", "pers"])                  # kz first although the index says pers
        accounts = {a.name: a for a in self.settings().accounts}
        self.assertEqual((accounts["kz"].label, accounts["pers"].label), ("Team", "Max"))
        self.assertEqual((accounts["kz"].email, accounts["pers"].email), ("kz@example.com", "pers@example.com"))
        self.assertEqual(self.parked(KZ)["claudeAiOauth"], login(KZ, "kz-1"))
        self.assertEqual(self.parked(PERS)["claudeAiOauth"], login(PERS, "pers-1", sub="max"))
        self.assertEqual(self.parked(PERS)["oauthAccount"], PERS_ID)
        self.assertNotIn((SPIKE, "kz"), self.kc.items)
        self.assertNotIn((SPIKE, "pers"), self.kc.items)
        for uuid, name in ((KZ, "kz"), (PERS, "pers")):
            ops = self.kc.ops
            written = ops.index(("write", PARK_SERVICE, uuid))
            read_back = ops.index(("read", PARK_SERVICE, uuid), written)
            deleted = ops.index(("delete", SPIKE, name))
            self.assertLess(written, read_back)
            self.assertLess(read_back, deleted)
        self.assertEqual([op for op in self.kc.ops if op[0] == "delete"],
                         [("delete", SPIKE, "kz"), ("delete", SPIKE, "pers")])

    def test_migration_keeps_spike_item_when_park_fails(self):
        del self.kc.items[LIVE]                       # nobody signed in, so adopting adds nothing
        self.kc.fail_next_write = True                # the first write is the parking of kz
        code, lines = self.go()
        self.assertEqual(code, 1)
        self.assertIn((SPIKE, "kz"), self.kc.items)
        self.assertEqual(self.kc.items[(SPIKE, "kz")]["claudeAiOauth"], login(KZ, "kz-1"))
        self.assertNotIn((PARK_SERVICE, KZ), self.kc.items)
        self.assertEqual(self.names(), ["pers"])                       # the next name was still done
        self.assertNotIn((SPIKE, "pers"), self.kc.items)
        text = "\n".join(lines)
        self.assertIn("kz: not migrated", text)
        self.assertIn("the spike item was left in place", text)
        self.assertEqual(self.step(lines, 2), "2. migrated pers; attention needed for 1 spike item (see below)")
        self.assertTrue(any(l.startswith("8. ") for l in lines), "the other steps still ran")

    def test_a_parked_copy_that_does_not_read_back_identically_keeps_the_spike_item(self):
        del self.kc.items[LIVE]
        self.kc.tamper = True
        code, lines = self.go()
        self.assertEqual(code, 1)
        self.assertIn((SPIKE, "kz"), self.kc.items)
        self.assertIn((SPIKE, "pers"), self.kc.items)
        self.assertIn("did not read back identically", "\n".join(lines))

    def test_a_failed_delete_is_reported_and_leaves_the_login_parked(self):
        del self.kc.items[LIVE]
        self.kc.fail_delete = True
        code, lines = self.go()
        self.assertEqual(code, 1)
        self.assertIn((SPIKE, "kz"), self.kc.items)
        self.assertEqual(self.parked(KZ)["claudeAiOauth"], login(KZ, "kz-1"))
        self.assertIn("could not be deleted", "\n".join(lines))

    def test_a_spike_item_without_account_details_is_skipped_and_kept(self):
        del self.kc.items[LIVE]
        del self.kc.items[(SPIKE, "kz")]["oauthAccount"]
        code, lines = self.go()
        self.assertEqual(code, 0)
        self.assertIn((SPIKE, "kz"), self.kc.items)
        self.assertEqual(self.names(), ["pers"])
        self.assertIn("kz: skipped, the item has no login or no account details", "\n".join(lines))
        self.assertEqual(self.step(lines, 2), "2. migrated pers; attention needed for 1 spike item (see below)")

    def test_a_spike_item_without_a_login_is_skipped_and_kept(self):
        del self.kc.items[LIVE]
        del self.kc.items[(SPIKE, "pers")]["claudeAiOauth"]
        code, lines = self.go()
        self.assertEqual(code, 0)
        self.assertIn((SPIKE, "pers"), self.kc.items)
        self.assertEqual(self.names(), ["kz"])

    def test_missing_index_is_nothing_to_migrate(self):
        self.where.spike_index.unlink()
        del self.kc.items[LIVE]
        lines = self.ok()
        self.assertEqual(self.step(lines, 2), "2. nothing to migrate")
        self.assertEqual(self.names(), [])
        self.assertIn((SPIKE, "kz"), self.kc.items)                    # left for whoever owns it

    def test_an_unreadable_or_odd_index_is_nothing_to_migrate(self):
        del self.kc.items[LIVE]
        for text in ("{not json", '{"kz": 1}', "5", ""):
            with self.subTest(text):
                self.where.spike_index.write_text(text, encoding="utf-8")
                lines = self.ok()
                self.assertEqual(self.step(lines, 2), "2. nothing to migrate")
        self.assertEqual(self.names(), [])

    def test_index_entries_that_are_not_account_names_are_ignored(self):
        del self.kc.items[LIVE]
        self.write_index(["kz", 7, "Bad Name", None])
        code, lines = self.go()
        self.assertEqual(code, 0)
        self.assertEqual(self.names(), ["kz"])
        self.assertEqual(self.step(lines, 2), "2. migrated kz; 3 spike index entries ignored")

    def test_a_missing_item_is_reported_and_is_not_a_problem(self):
        del self.kc.items[LIVE]
        del self.kc.items[(SPIKE, "pers")]
        code, lines = self.go()
        self.assertEqual(code, 0)
        self.assertEqual(self.names(), ["kz"])
        self.assertIn("pers: no spike item in the Keychain", "\n".join(lines))
        self.assertEqual(self.step(lines, 2), "2. migrated kz")

    def test_other_names_follow_kz_and_pers_in_alphabetical_order(self):
        del self.kc.items[LIVE]
        self.park_spike("zed", login(NEW, "new-1", sub="pro"), NEW_ID)
        self.park_spike("abc", login(ABC, "abc-1", sub="max"), ABC_ID)
        self.write_index(["zed", "pers", "abc", "kz"])
        self.ok()
        accounts = self.settings().accounts
        self.assertEqual([a.name for a in accounts], ["kz", "pers", "abc", "zed"])
        self.assertEqual([a.label for a in accounts], ["Team", "Max", "Max", "Pro"])    # the default label applies

    # --- a spike item for an account that is already known: only a newer login replaces the parked one ---

    NEWER_NOTE = "kz: the parked login is newer, kept it; spike item deleted"

    def known_kz(self, parked_expires, spike_expires, parked_tag="kz-parked"):
        """kz is in the settings with a parked login; its spike item still exists. The two logins differ in
        their tokens and in `expiresAt` (milliseconds; None = the key is left out). Nobody is signed in."""
        self.kc.items.pop(LIVE, None)
        store.save_settings(self.p, Settings(accounts=[Account("kz", "kz@example.com", KZ, "Team")]))
        parked = login(KZ, parked_tag)
        spike = login(KZ, "kz-spike")
        for the_login, expires in ((parked, parked_expires), (spike, spike_expires)):
            if expires is None:
                del the_login["expiresAt"]
            else:
                the_login["expiresAt"] = expires
        self.kc.items[(PARK_SERVICE, KZ)] = {"claudeAiOauth": parked, "oauthAccount": KZ_ID,
                                             "parkedAt": "2026-11-01 10:00:00"}
        self.park_spike("kz", spike, KZ_ID)
        return copy.deepcopy(self.kc.items[(PARK_SERVICE, KZ)])

    def assert_parked_kept(self, before, lines):
        self.assertEqual(self.parked(KZ), before)                               # byte for byte, parkedAt included
        self.assertNotIn(("write", PARK_SERVICE, KZ), self.kc.ops)
        self.assertNotIn((SPIKE, "kz"), self.kc.items)
        self.assertIn("     " + self.NEWER_NOTE, lines)
        self.assertEqual(self.step(lines, 2), "2. migrated kz, pers")

    def test_a_parked_login_that_is_newer_than_the_spike_copy_is_kept(self):
        before = self.known_kz(parked_expires=2000, spike_expires=1000)
        code, lines = self.go()
        self.assertEqual(code, 0, lines)
        self.assert_parked_kept(before, lines)

    def test_a_parked_login_with_the_same_end_as_the_spike_copy_is_kept(self):
        before = self.known_kz(parked_expires=1000, spike_expires=1000)
        code, lines = self.go()
        self.assertEqual(code, 0, lines)
        self.assert_parked_kept(before, lines)

    def test_a_known_account_is_refreshed_when_the_spike_login_is_newer(self):
        self.known_kz(parked_expires=1000, spike_expires=2000)
        code, lines = self.go()
        self.assertEqual(code, 0, lines)
        self.assertEqual(self.parked(KZ)["claudeAiOauth"]["accessToken"], SECRET + "access-kz-spike")
        self.assertEqual(self.parked(KZ)["claudeAiOauth"]["expiresAt"], 2000)
        self.assertNotIn((SPIKE, "kz"), self.kc.items)
        self.assertIn("     kz: parked as kz@example.com, spike item deleted", lines)
        self.assertEqual(self.names(), ["kz", "pers"])

    def test_a_known_account_without_a_parked_item_is_parked_from_the_spike(self):
        self.known_kz(parked_expires=2000, spike_expires=1000)
        del self.kc.items[(PARK_SERVICE, KZ)]
        self.ok()
        self.assertEqual(self.parked(KZ)["claudeAiOauth"]["accessToken"], SECRET + "access-kz-spike")
        self.assertNotIn((SPIKE, "kz"), self.kc.items)

    def test_a_parked_item_that_holds_no_usable_login_is_replaced_from_the_spike(self):
        later = dict(login(KZ, "kz-parked"), expiresAt=2000)          # ends after the spike copy, but is no login
        no_refresh = {k: v for k, v in later.items() if k != "refreshToken"}
        for label, broken in (("no login", {"oauthAccount": KZ_ID}),
                              ("no refresh token", {"claudeAiOauth": no_refresh}),
                              ("empty refresh token", {"claudeAiOauth": dict(later, refreshToken="")}),
                              ("login is text", {"claudeAiOauth": "text"})):
            with self.subTest(label):           # the label, not the item: a failure message must hold no token
                self.known_kz(parked_expires=2000, spike_expires=1000)
                self.kc.items[(PARK_SERVICE, KZ)] = dict(broken)
                self.ok()
                self.assertEqual(self.parked(KZ)["claudeAiOauth"]["accessToken"], SECRET + "access-kz-spike")

    def test_a_parked_item_a_switch_could_not_use_is_replaced_from_the_spike(self):
        later = dict(login(KZ, "kz-parked"), expiresAt=2000)          # ends after the spike copy
        no_account = {k: v for k, v in later.items() if k != "accountUuid"}
        for label, broken in (("no account id", {"claudeAiOauth": no_account, "oauthAccount": KZ_ID}),
                              ("another account id", {"claudeAiOauth": dict(later, accountUuid=PERS),
                                                      "oauthAccount": KZ_ID}),
                              ("no identity", {"claudeAiOauth": later}),
                              ("identity of another account", {"claudeAiOauth": later, "oauthAccount": PERS_ID})):
            with self.subTest(label):
                self.known_kz(parked_expires=2000, spike_expires=1000)
                self.kc.items[(PARK_SERVICE, KZ)] = dict(broken)
                code, lines = self.go()
                self.assertEqual(code, 0, label)
                self.assertEqual(self.parked(KZ)["claudeAiOauth"]["accessToken"], SECRET + "access-kz-spike")
                self.assertEqual(self.parked(KZ)["oauthAccount"], KZ_ID)
                self.assertNotIn("     " + self.NEWER_NOTE, lines)

    def test_the_settings_name_a_migrated_account_before_its_spike_item_is_deleted(self):
        del self.kc.items[LIVE]
        on_disk = {}
        original_delete = self.kc.delete

        def delete_then_hard_stop(service, account):
            on_disk[account] = self.names()
            if account == "pers":
                raise RuntimeError("hard stop")   # nothing in the installer catches this
            original_delete(service, account)
        self.kc.delete = delete_then_hard_stop
        with self.assertRaises(RuntimeError):
            self.go()
        self.assertEqual(on_disk, {"kz": ["kz"], "pers": ["kz", "pers"]})
        self.assertEqual(self.names(), ["kz", "pers"])

    def test_a_missing_or_odd_end_counts_as_zero(self):
        before = self.known_kz(parked_expires=500, spike_expires=None)           # the spike has no end: 0 < 500
        self.assertEqual(self.go()[0], 0)
        self.assertEqual(self.parked(KZ), before)
        self.known_kz(parked_expires=None, spike_expires=500)                    # the parked one has none: 500 > 0
        self.assertEqual(self.go()[0], 0)
        self.assertEqual(self.parked(KZ)["claudeAiOauth"]["expiresAt"], 500)
        before = self.known_kz(parked_expires="soon", spike_expires=True)        # neither is a number: 0 and 0
        self.assertEqual(self.go()[0], 0)
        self.assertEqual(self.parked(KZ), before)

    def test_a_spike_login_that_cannot_be_parked_is_never_deleted_in_favour_of_a_parked_one(self):
        self.known_kz(parked_expires=2000, spike_expires=1000)
        del self.kc.items[(SPIKE, "kz")]["claudeAiOauth"]["refreshToken"]
        code, lines = self.go()
        self.assertEqual(code, 1)
        self.assertIn((SPIKE, "kz"), self.kc.items)
        self.assertNotIn(self.NEWER_NOTE, "\n".join(lines))

    def test_a_failed_delete_of_a_leftover_spike_item_keeps_the_newer_parked_login_and_the_item(self):
        before = self.known_kz(parked_expires=2000, spike_expires=1000)
        self.kc.fail_delete = True
        code, lines = self.go()
        self.assertEqual(code, 1)
        self.assertEqual(self.parked(KZ), before)
        self.assertIn((SPIKE, "kz"), self.kc.items)
        text = "\n".join(lines)
        self.assertIn("kz: the parked login is newer and was kept, but the spike item could not be deleted", text)
        self.assertNotIn("parked as", text.split("pers:")[0])                   # no claim that a park happened

    def test_a_parked_item_that_cannot_be_read_keeps_the_spike_item_and_changes_nothing(self):
        before = self.known_kz(parked_expires=1000, spike_expires=2000)
        original_read = self.kc.read

        def read(service, account):
            if (service, account) == (PARK_SERVICE, KZ):
                raise KeychainError("reading keychain service %r failed (simulated)" % service)
            return original_read(service, account)

        self.kc.read = read
        code, lines = self.go()
        self.assertEqual(code, 1)
        self.assertEqual(self.kc.items[(PARK_SERVICE, KZ)], before)
        self.assertIn((SPIKE, "kz"), self.kc.items)
        self.assertIn("kz: not migrated", "\n".join(lines))

    def test_a_name_that_is_taken_by_another_account_is_a_problem_and_keeps_the_item(self):
        del self.kc.items[LIVE]
        store.save_settings(self.p, Settings(accounts=[Account("kz", "other@example.com", NEW, "Max")]))
        code, lines = self.go()
        self.assertEqual(code, 1)
        self.assertIn((SPIKE, "kz"), self.kc.items)
        self.assertIn("already taken", "\n".join(lines))

    def test_the_signed_in_login_is_adopted_after_the_migration(self):
        self.kc.items[LIVE]["claudeAiOauth"] = login(KZ, "kz-newer")
        self.ok()
        self.assertEqual(self.parked(KZ)["claudeAiOauth"], login(KZ, "kz-newer"))
        self.assertEqual(self.state().active, "kz")

    def test_an_unknown_signed_in_login_becomes_a_new_last_account(self):
        self.kc.items[LIVE]["claudeAiOauth"] = login(NEW, "new-1", sub="pro")
        self.p.claude_json.write_text(json.dumps({"oauthAccount": NEW_ID}), encoding="utf-8")
        lines = self.ok()
        self.assertEqual(self.names(), ["kz", "pers", "new"])
        self.assertEqual(self.state().active, "new")
        self.assertEqual(self.step(lines, 2), "2. migrated kz, pers; the signed-in login was added as account new")

    def test_installing_does_not_hold_the_watcher_back(self):
        self.ok()
        self.assertFalse(self.state().hold_back)             # adopting a login sets it; installing is no hand login

    def test_a_second_run_keeps_a_hold_back_the_owner_chose(self):
        self.ok()
        self.edit_state(lambda st: setattr(st, "hold_back", True))
        self.ok()
        self.assertTrue(self.state().hold_back)

    def test_settings_and_state_change_only_under_the_store_lock(self):
        seen = []
        self.kc.on_write = lambda service, account: seen.append(self.lock_is_free())
        self.ok()
        self.assertTrue(seen)
        self.assertEqual(set(seen), {False})
        self.assertTrue(self.lock_is_free())


# ------------------------------------------------------------------------------- first install

class SettingsTests(InstallTestCase):
    def test_first_install_turns_automatic_switching_off(self):
        self.assertFalse((self.p.home / "settings.json").exists())
        lines = self.ok()
        self.assertFalse(self.settings().auto)
        self.assertEqual(lines[-1], OFF_LINE)

    def test_a_second_run_leaves_automatic_switching_alone(self):
        self.ok()
        self.edit_settings(lambda s: setattr(s, "auto", True))
        lines = self.ok()
        self.assertTrue(self.settings().auto)
        self.assertNotIn(OFF_LINE, lines)

    def test_existing_settings_are_not_switched_off(self):
        store.save_settings(self.p, Settings(accounts=[], auto=True))
        lines = self.ok()
        self.assertTrue(self.settings().auto)
        self.assertNotIn(OFF_LINE, lines)

    def test_the_accounts_file_for_the_status_bar_is_written(self):
        self.ok()
        lines = self.p.bar_conf.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], "kz@example.com|kz|Team|")
        self.assertEqual(lines[1], "pers@example.com|pers|Max|")
        self.assertEqual(lines[2], "@|auto off")


# ------------------------------------------------------------------------------- step 3: claude

class ClaudeTests(InstallTestCase):
    def test_claude_on_the_path_is_stored_as_an_absolute_path(self):
        self.ok()
        self.assertEqual(self.settings().claude_bin, str(self.claude))

    def test_without_a_path_entry_the_newest_nvm_install_is_used(self):
        self.claude.unlink()
        nvm_home = self.tmp / "nvm-home"
        for version in ("v9.0.0", "v20.10.1", "v20.9.0", "v18.2.0"):
            binary = nvm_home / ".nvm" / "versions" / "node" / version / "bin" / "claude"
            binary.parent.mkdir(parents=True)
            binary.write_text("#!/bin/sh\n")
            binary.chmod(0o755)
        with mock.patch.dict(os.environ, {"HOME": str(nvm_home)}):
            self.ok()
        self.assertEqual(self.settings().claude_bin,
                         str(nvm_home / ".nvm" / "versions" / "node" / "v20.10.1" / "bin" / "claude"))

    def test_claude_not_found_leaves_the_setting_and_is_not_an_error(self):
        self.claude.unlink()
        code, lines = self.go()
        self.assertEqual(code, 0)
        self.assertEqual(self.settings().claude_bin, "claude")
        self.assertEqual(self.step(lines, 3), '3. claude was not found; the setting stays "claude"')

    def test_not_found_keeps_a_path_found_earlier(self):
        self.ok()
        self.claude.unlink()
        self.ok()
        self.assertEqual(self.settings().claude_bin, str(self.claude))


# ------------------------------------------------------------------------------- step 4: the copy

COPIED_PARTS = ("ccaccounts", "acct", "statusline", "skills")


def files_under(root):
    """Every file under `root`, as paths relative to it."""
    return sorted(str(f.relative_to(root)) for f in root.rglob("*") if f.is_file())


class CopyTests(InstallTestCase):
    """Ruling R30: the installed tool runs from a copy in <home>/app, not from the working tree."""

    def fake_repo(self):
        """A repository like the real one, with byte-code folders and files that are not the program."""
        repo = self.tmp / "repo"
        for part in ("ccaccounts", "statusline", "skills"):
            shutil.copytree(str(install.REPO / part), str(repo / part), ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy2(str(install.REPO / "acct"), str(repo / "acct"))
        for folder in (repo / "ccaccounts" / "__pycache__", repo / "statusline" / "__pycache__"):
            folder.mkdir()
            (folder / "cli.cpython-39.pyc").write_bytes(b"\0compiled")
        (repo / "tests").mkdir()
        (repo / "tests" / "test_x.py").write_text("# a test\n")
        (repo / "README.md").write_text("# readme\n")
        patcher = mock.patch.object(install, "REPO", repo)
        patcher.start()
        self.addCleanup(patcher.stop)
        return repo

    def test_the_copy_holds_the_four_parts_and_no_byte_code(self):
        repo = self.fake_repo()
        self.ok()
        self.assertEqual(sorted(e.name for e in self.app.iterdir()), sorted(COPIED_PARTS))
        expected = [f for f in files_under(repo) if f.split("/")[0] in COPIED_PARTS and "__pycache__" not in f]
        self.assertEqual(files_under(self.app), expected)
        for name in expected:
            self.assertEqual((self.app / name).read_bytes(), (repo / name).read_bytes(), name)
        self.assertTrue(os.access(str(self.app / "acct"), os.X_OK))
        self.assertEqual([e for e in self.app.rglob("__pycache__")], [])

    def test_the_link_the_launch_agent_the_bar_and_the_skills_use_the_copy(self):
        real_copy = install._copy_program

        def copy_then_mark(p, say):
            done = real_copy(p, say)
            (self.app / "statusline" / "statusline.sh").write_bytes(b"#!/bin/bash\necho from the copy\n")
            (self.app / "skills" / "acct" / "SKILL.md").write_text("from the copy\n")
            return done

        with mock.patch.object(install, "_copy_program", side_effect=copy_then_mark):
            self.ok()
        self.assertEqual(os.readlink(str(self.where.bin_link)), str(self.app / "acct"))
        plist = plistlib.loads((self.where.launch_agents / "com.dmytro.cc-accounts.plist").read_bytes())
        self.assertEqual(plist["ProgramArguments"], ["/usr/bin/python3", "-I", str(self.app / "acct"), "watch"])
        self.assertEqual(self.where.statusline.read_bytes(), b"#!/bin/bash\necho from the copy\n")
        self.assertEqual((self.where.skills_dir / "acct" / "SKILL.md").read_text(), "from the copy\n")

    def test_a_second_run_replaces_the_copy_as_a_whole(self):
        repo = self.fake_repo()
        self.ok()
        (self.app / "ccaccounts" / "left-over.py").write_text("# not in the repository\n")
        (repo / "ccaccounts" / "paths.py").write_text("# changed\n")
        lines = self.ok()
        self.assertEqual(self.step(lines, 4), "4. program copied to %s" % self.app)
        self.assertFalse((self.app / "ccaccounts" / "left-over.py").exists())
        self.assertEqual((self.app / "ccaccounts" / "paths.py").read_text(), "# changed\n")
        self.assertEqual(sorted(e.name for e in self.p.home.iterdir() if e.name.startswith("app")), ["app"])

    def test_a_failed_copy_keeps_the_previous_one_and_stops_the_install(self):
        self.ok()
        before = {name: (self.app / name).read_bytes() for name in files_under(self.app)}
        calls_before = len(self.run.calls)
        with mock.patch.object(install.shutil, "copytree", side_effect=OSError(28, "No space left on device")):
            code, lines = self.go()
        self.assertEqual(code, 1)
        self.assertEqual(self.step(lines, 4), "4. the program could not be copied to %s: No space left on device; "
                                              "the previous copy stays" % self.app)
        self.assertIn(NOT_RUN_5_8, lines)
        for number in (5, 6, 7, 8):
            self.assertFalse([l for l in lines if l.startswith("%d. " % number)], lines)
        self.assertEqual({name: (self.app / name).read_bytes() for name in files_under(self.app)}, before)
        self.assertEqual(sorted(e.name for e in self.p.home.iterdir() if e.name.startswith("app")), ["app"])
        self.assertEqual(self.run.calls[calls_before:], [])

    def test_a_failed_first_copy_leaves_nothing_behind(self):
        with mock.patch.object(install.shutil, "copytree", side_effect=OSError(13, "Permission denied")):
            code, lines = self.go()
        self.assertEqual(code, 1)
        self.assertEqual(self.step(lines, 4), "4. the program could not be copied to %s: Permission denied; "
                                              "there was no copy before" % self.app)
        self.assertEqual(sorted(e.name for e in self.p.home.iterdir() if e.name.startswith("app")), [])
        self.assertFalse(os.path.lexists(str(self.where.bin_link)))

    def test_an_interrupted_copy_leaves_the_previous_one_and_no_temporary_folder(self):
        self.ok()
        with mock.patch.object(install.shutil, "copytree", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                self.go()
        self.assertTrue((self.app / "acct").is_file())
        self.assertEqual(sorted(e.name for e in self.p.home.iterdir() if e.name.startswith("app")), ["app"])

    def test_the_copy_is_private_and_the_bar_and_the_skills_keep_their_modes(self):
        (self.where.skills_dir / "acct").mkdir(parents=True)
        (self.where.skills_dir / "acct" / "notes.md").write_text("the owner's notes\n")
        (self.where.skills_dir / "acct" / "notes.md").chmod(0o600)
        self.ok()
        wrong = {}
        for path in [self.app] + sorted(self.app.rglob("*")):
            expected = 0o700 if path.is_dir() or path == self.app / "acct" else 0o600
            if mode_of(path) != expected:
                wrong[str(path.relative_to(self.p.home))] = oct(mode_of(path))
        self.assertEqual(wrong, {}, "modes inside <home>/app")
        self.assertEqual(mode_of(self.where.statusline), 0o755)
        self.assertEqual(mode_of(self.where.statusline_test), 0o755)
        for name in install.SKILLS:
            own = install.REPO / "skills" / name
            for relative in [Path(".")] + sorted(f.relative_to(own) for f in own.rglob("*")):
                path = self.where.skills_dir / name / relative
                self.assertEqual(mode_of(path), 0o755 if path.is_dir() else 0o644, str(path))
        self.assertEqual(mode_of(self.where.skills_dir / "acct" / "notes.md"), 0o600)     # not the tool's file
        self.assertEqual(os.path.realpath(str(self.where.bin_link)), os.path.realpath(str(self.app / "acct")))
        self.assertTrue(os.access(str(self.where.bin_link), os.X_OK))

    def test_nothing_is_written_into_the_repository(self):
        repo = self.fake_repo()
        before = files_under(repo)
        self.ok()
        self.ok()
        self.assertEqual(files_under(repo), before)
        self.assertEqual(sorted(e.name for e in repo.iterdir()),
                         ["README.md", "acct", "ccaccounts", "skills", "statusline", "tests"])


# ------------------------------------------------------------------------------- step 5: the link

class LinkTests(InstallTestCase):
    def test_the_link_points_to_the_launcher_of_the_copy(self):
        self.ok()
        self.assertTrue(self.where.bin_link.is_symlink())
        self.assertEqual(os.readlink(str(self.where.bin_link)), str(self.app / "acct"))
        self.assertTrue((self.app / "acct").is_file())

    def test_an_existing_link_is_replaced(self):
        self.where.bin_link.parent.mkdir(parents=True)
        os.symlink(str(self.tmp / "somewhere-else"), str(self.where.bin_link))
        self.ok()
        self.assertEqual(os.readlink(str(self.where.bin_link)), str(self.app / "acct"))

    def test_a_regular_file_at_the_link_path_is_not_replaced(self):
        self.where.bin_link.parent.mkdir(parents=True)
        self.where.bin_link.write_text("my own acct\n")
        code, lines = self.go()
        self.assertEqual(code, 1)
        self.assertFalse(self.where.bin_link.is_symlink())
        self.assertEqual(self.where.bin_link.read_text(), "my own acct\n")
        self.assertIn("is a file, not a link", self.step(lines, 5))
        self.assertTrue(any(l.startswith("8. ") for l in lines), "the other steps still ran")

    def test_a_link_that_cannot_be_made_is_one_line_and_exit_1(self):
        self.where.bin_link.parent.mkdir(parents=True)
        self.where.bin_link.parent.chmod(0o500)
        self.addCleanup(self.where.bin_link.parent.chmod, 0o700)
        code, lines = self.go()
        self.assertEqual(code, 1)
        self.assertTrue(self.step(lines, 5).startswith("5. could not link %s: " % self.where.bin_link))


# ------------------------------------------------------------------------------- step 6: status bar

class StatusBarTests(InstallTestCase):
    def test_the_repository_files_are_copied_over_executable(self):
        self.write_old_bar()
        self.ok()
        self.assertEqual(self.where.statusline.read_bytes(), (REPO_BAR / "statusline.sh").read_bytes())
        self.assertEqual(self.where.statusline_test.read_bytes(), (REPO_BAR / "statusline-test.sh").read_bytes())
        self.assertEqual(mode_of(self.where.statusline), 0o755)
        self.assertEqual(mode_of(self.where.statusline_test), 0o755)

    def test_the_earlier_files_are_backed_up_with_a_time_stamp(self):
        self.write_old_bar()
        self.ok()
        self.assertEqual((self.where.backups / ("statusline.sh." + STAMP)).read_bytes(), OLD_SCRIPT)
        self.assertEqual((self.where.backups / ("statusline-test.sh." + STAMP)).read_bytes(), OLD_HARNESS)

    def test_the_harness_runs_on_the_installed_files_with_the_lock_free(self):
        self.write_old_bar()
        self.ok()
        harness = [c for c in self.run.calls if c[0] == "/bin/bash"]
        self.assertEqual(harness, [["/bin/bash", str(self.where.statusline_test), str(self.where.statusline)]])
        self.assertEqual(self.run.harness_saw,
                         [((REPO_BAR / "statusline.sh").read_bytes(), (REPO_BAR / "statusline-test.sh").read_bytes())])
        for call, free in zip(self.run.calls, self.run.lock_free):
            self.assertTrue(free, "the store lock was held during %r" % (call,))

    def test_statusline_restore_on_failing_harness(self):
        self.write_old_bar()
        self.run.harness = (1, "ok      one\n\x1b[31mFAILED  the second case\x1b[0m\n1 case(s) FAILED\n")
        code, lines = self.go()
        self.assertEqual(code, 1)
        self.assertEqual(self.where.statusline.read_bytes(), OLD_SCRIPT)
        self.assertEqual(self.where.statusline_test.read_bytes(), OLD_HARNESS)
        self.assertEqual(mode_of(self.where.statusline), 0o755)
        self.assertEqual(mode_of(self.where.statusline_test), 0o644)
        self.assertEqual(self.step(lines, 6), "6. the status bar test failed (exit 1); the earlier files are back")
        self.assertIn("     FAILED the second case", lines)
        self.assertIn(NOT_RUN_7_8, lines)
        self.assertNotIn("\x1b", "\n".join(lines))
        for number in (7, 8):                                          # the install stopped here
            self.assertFalse([l for l in lines if l.startswith("%d. " % number)], lines)
        self.assertFalse(self.where.skills_dir.exists())
        self.assertFalse((self.where.launch_agents / "com.dmytro.cc-accounts.plist").exists())
        self.assertEqual(self.run.launchctl(), [])

    def test_a_failing_harness_removes_the_copies_when_there_was_nothing_before(self):
        self.run.harness = (2, "")
        code, lines = self.go()
        self.assertEqual(code, 1)
        self.assertFalse(self.where.statusline.exists())
        self.assertFalse(self.where.statusline_test.exists())
        self.assertEqual(self.step(lines, 6), "6. the status bar test failed (exit 2); the earlier files are back")

    def test_a_harness_that_cannot_run_restores_too(self):
        self.write_old_bar()

        def broken(argv, **kwargs):
            raise OSError("no such file")

        code, lines = self.go(run=broken)
        self.assertEqual(code, 1)
        self.assertEqual(self.where.statusline.read_bytes(), OLD_SCRIPT)
        self.assertTrue(self.step(lines, 6).startswith("6. the status bar test could not run"))

    def test_the_accounts_file_is_not_written_after_a_failed_status_bar(self):
        self.run.harness = (1, "")
        self.go()
        self.assertFalse(self.p.bar_conf.exists())

    def test_status_bar_already_up_to_date_skips_backup_and_harness(self):
        self.ok()
        calls_before = len(self.run.calls)
        backups_before = sorted(self.where.backups.iterdir()) if self.where.backups.exists() else []
        lines = self.ok()
        self.assertEqual(self.step(lines, 6), "6. status bar already up to date")
        self.assertEqual([c for c in self.run.calls[calls_before:] if c[0] == "/bin/bash"], [])
        self.assertEqual(sorted(self.where.backups.iterdir()) if self.where.backups.exists() else [], backups_before)

    def test_a_backup_that_cannot_be_made_stops_before_anything_is_overwritten(self):
        self.write_old_bar()
        self.where.backups.parent.mkdir(parents=True, exist_ok=True)
        self.where.backups.write_text("a file where the folder should be")
        code, lines = self.go()
        self.assertEqual(code, 1)
        self.assertEqual(self.where.statusline.read_bytes(), OLD_SCRIPT)
        self.assertEqual(self.where.statusline_test.read_bytes(), OLD_HARNESS)
        self.assertEqual(self.run.calls, [])
        self.assertTrue(self.step(lines, 6).startswith("6. the status bar could not be installed: "))

    # --- M12.3: any interruption puts the earlier files back

    def test_an_interruption_during_the_status_bar_test_puts_the_earlier_files_back(self):
        self.write_old_bar()

        def interrupted(argv, **kwargs):
            if argv[0] == "/bin/bash":
                raise KeyboardInterrupt()
            return self.run(argv, **kwargs)

        with self.assertRaises(KeyboardInterrupt):
            self.go(run=interrupted)
        self.assertEqual(self.where.statusline.read_bytes(), OLD_SCRIPT)
        self.assertEqual(self.where.statusline_test.read_bytes(), OLD_HARNESS)
        self.assertEqual(mode_of(self.where.statusline_test), 0o644)
        self.assertEqual(self.step(self.go()[1], 6),               # the next run tests the new bar again
                         "6. status bar installed (earlier files, if any, are in %s)" % self.where.backups)

    def test_an_interruption_while_writing_the_bar_puts_the_earlier_files_back(self):
        self.write_old_bar()
        real_put = install._put

        def put_then_stop(path, data, mode):
            real_put(path, data, mode)
            if path == self.where.statusline:
                raise KeyboardInterrupt()

        with mock.patch.object(install, "_put", side_effect=put_then_stop):
            with self.assertRaises(KeyboardInterrupt):
                self.go()
        self.assertEqual(self.where.statusline.read_bytes(), OLD_SCRIPT)

    # --- M12.4: a failing test always says why, and what was not run

    def test_a_failing_test_without_a_failed_line_shows_its_first_error_line(self):
        self.run.harness = (127, "starting\n")
        self.run.harness_err = "\nstatusline.sh: line 3: jq: command not found\nsecond line\n"
        code, lines = self.go()
        self.assertEqual(code, 1)
        at = lines.index(self.step(lines, 6))
        self.assertEqual(lines[at + 1:at + 3], ["     statusline.sh: line 3: jq: command not found", NOT_RUN_7_8])

    def test_a_failing_test_without_a_failed_line_or_errors_shows_its_last_output_line(self):
        self.run.harness = (1, "ok      one\nthe bar printed nothing\n\n")
        code, lines = self.go()
        at = lines.index(self.step(lines, 6))
        self.assertEqual(lines[at + 1:at + 3], ["     the bar printed nothing", NOT_RUN_7_8])

    def test_a_failing_test_that_says_nothing_still_names_the_steps_not_run(self):
        self.run.harness = (2, "")
        code, lines = self.go()
        at = lines.index(self.step(lines, 6))
        self.assertEqual(lines[at + 1], NOT_RUN_7_8)

    def test_a_status_bar_that_cannot_be_installed_names_the_steps_not_run(self):
        self.where.backups.parent.mkdir(parents=True, exist_ok=True)
        self.where.backups.write_text("a file where the folder should be")
        self.write_old_bar()
        code, lines = self.go()
        self.assertIn(NOT_RUN_7_8, lines)

    # --- item 27: the refresh interval of the status line is checked, never written

    def write_claude_settings(self, text):
        path = self.p.claude_dir / "settings.json"
        path.write_text(text, encoding="utf-8")
        return path

    def note_after_step_6(self, lines):
        at = lines.index(self.step(lines, 6))
        return lines[at + 1] == REFRESH_NOTE

    def test_a_missing_or_long_refresh_interval_gets_a_note_under_the_status_bar_line(self):
        for label, settings in (
                ("no statusLine", {"model": "x"}),
                ("no refreshInterval", {"statusLine": {"type": "command", "command": "~/.claude/statusline.sh"}}),
                ("over 120", {"statusLine": {"type": "command", "refreshInterval": 121}}),
                ("not a number", {"statusLine": {"refreshInterval": "60"}})):
            with self.subTest(label):
                path = self.write_claude_settings(json.dumps(settings))
                before = (path.read_bytes(), path.stat().st_mtime_ns)
                code, lines = self.go()
                self.assertEqual(code, 0)
                self.assertTrue(self.note_after_step_6(lines), "\n".join(lines))
                self.assertEqual(lines.count(REFRESH_NOTE), 1)
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)    # never written

    def test_a_short_refresh_interval_gets_no_note(self):
        for value in (60, 120, 1):
            with self.subTest(value):
                self.write_claude_settings(json.dumps({"statusLine": {"type": "command", "refreshInterval": value}}))
                self.assertNotIn(REFRESH_NOTE, self.ok())

    def test_a_missing_or_unreadable_settings_file_gets_no_note(self):
        self.assertNotIn(REFRESH_NOTE, self.ok())
        self.write_claude_settings("{ not json")
        self.assertNotIn(REFRESH_NOTE, self.ok())
        self.write_claude_settings("[1, 2]")
        self.assertNotIn(REFRESH_NOTE, self.ok())
        self.assertEqual((self.p.claude_dir / "settings.json").read_text(), "[1, 2]")


# ------------------------------------------------------------------------------- step 7: skills

SKILL_USAGE = """---
name: usage
description: Show the limits of every Claude account on this Mac and the last account switches. Use when the user types /usage or asks how much of their limits is left.
---

Run `acct usage` with the Bash tool and show its output unchanged in a code block. Add nothing.
"""
SKILL_ACCT = """---
name: acct
description: Run the Claude account switcher (acct) with the user's arguments, for example /acct use pers, /acct pause kz, /acct status. Use only when the user types /acct.
---

Run `acct <the user's arguments>` with the Bash tool and show the output unchanged. With no arguments run `acct` (it opens the account picker in a split below). Never choose an account yourself.
"""


class SkillTests(InstallTestCase):
    def put_usage_skill(self, text=SKILL_USAGE):
        (self.where.skills_dir / "usage").mkdir(parents=True)
        (self.where.skills_dir / "usage" / "SKILL.md").write_text(text, encoding="utf-8")

    def test_the_skill_file_of_the_repository_is_the_agreed_one(self):
        self.assertEqual(install.SKILLS, ("acct",))
        self.assertEqual(sorted(e.name for e in (install.REPO / "skills").iterdir()), ["acct"])
        self.assertEqual((install.REPO / "skills" / "acct" / "SKILL.md").read_text(encoding="utf-8"), SKILL_ACCT)

    def test_only_the_acct_skill_is_copied_and_no_usage_skill(self):
        # `/usage` stays Claude Code's own command: the tool brings no skill of that name
        self.ok()
        self.assertEqual((self.where.skills_dir / "acct" / "SKILL.md").read_text(encoding="utf-8"), SKILL_ACCT)
        self.assertFalse((self.where.skills_dir / "usage").exists())
        self.assertFalse((self.app / "skills" / "usage").exists())

    def test_an_existing_skill_is_copied_over_and_others_are_left(self):
        (self.where.skills_dir / "acct").mkdir(parents=True)
        (self.where.skills_dir / "acct" / "SKILL.md").write_text("old\n")
        (self.where.skills_dir / "mine").mkdir()
        (self.where.skills_dir / "mine" / "SKILL.md").write_text("mine\n")
        self.ok()
        self.assertEqual((self.where.skills_dir / "acct" / "SKILL.md").read_text(encoding="utf-8"), SKILL_ACCT)
        self.assertEqual((self.where.skills_dir / "mine" / "SKILL.md").read_text(), "mine\n")

    def test_the_usage_skill_an_earlier_install_brought_is_taken_away(self):
        self.assertEqual(install.RETIRED_SKILLS, {"usage": SKILL_USAGE})
        self.put_usage_skill()
        lines = self.ok()
        self.assertFalse((self.where.skills_dir / "usage").exists())
        self.assertIn("     removed the earlier usage skill of the tool (%s)" % (self.where.skills_dir / "usage"), lines)
        self.assertEqual(self.step(lines, 7), "7. skill acct copied to %s" % self.where.skills_dir)
        self.assertFalse([l for l in self.ok() if "earlier usage skill" in l])            # nothing the second time

    def test_a_usage_skill_that_is_not_the_tools_text_is_left_alone(self):
        self.put_usage_skill(SKILL_USAGE + "my own line\n")
        lines = self.ok()
        self.assertEqual((self.where.skills_dir / "usage" / "SKILL.md").read_text(encoding="utf-8"),
                         SKILL_USAGE + "my own line\n")
        self.assertFalse([l for l in lines if "earlier usage skill" in l], lines)

    def test_the_owners_other_files_in_the_usage_folder_stay(self):
        self.put_usage_skill()
        (self.where.skills_dir / "usage" / "notes.md").write_text("the owner's notes\n")
        lines = self.ok()
        self.assertFalse((self.where.skills_dir / "usage" / "SKILL.md").exists())
        self.assertEqual((self.where.skills_dir / "usage" / "notes.md").read_text(), "the owner's notes\n")
        self.assertIn("     removed the earlier usage skill of the tool from %s; the other files stay"
                      % (self.where.skills_dir / "usage"), lines)

    def test_a_usage_skill_that_cannot_be_removed_is_said_and_the_install_goes_on(self):
        self.put_usage_skill()
        (self.where.skills_dir / "usage").chmod(0o500)
        self.addCleanup((self.where.skills_dir / "usage").chmod, 0o700)
        code, lines = self.go()
        self.assertEqual(code, 1, lines)
        self.assertTrue(any(l.startswith("     could not remove the earlier usage skill of the tool (%s): "
                                         % (self.where.skills_dir / "usage")) for l in lines), lines)
        self.assertTrue(self.step(lines, 8).startswith("8. launch agent"), lines)

    def test_a_linked_usage_folder_is_left_alone(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "SKILL.md").write_text(SKILL_USAGE, encoding="utf-8")
        self.where.skills_dir.mkdir(parents=True, exist_ok=True)
        (self.where.skills_dir / "usage").symlink_to(elsewhere)
        self.ok()
        self.assertTrue((elsewhere / "SKILL.md").is_file())
        self.assertTrue((self.where.skills_dir / "usage").is_symlink())


# ------------------------------------------------------------------------------- step 8: launch agent

BASE_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def path_with(claude):
    """The agent's PATH entries for a `claude` at `claude`: the system folders, then its folder and the
    folder of the program it points to (once each)."""
    entries = BASE_PATH.split(":")
    for folder in (os.path.dirname(str(claude)), os.path.dirname(os.path.realpath(str(claude)))):
        if folder not in entries:
            entries.append(folder)
    return entries


class AgentTests(InstallTestCase):
    def plist_path(self):
        return self.where.launch_agents / "com.dmytro.cc-accounts.plist"

    def plist(self):
        return plistlib.loads(self.plist_path().read_bytes())

    def test_plist_content(self):
        self.ok()
        log = str(self.p.home / "watcher.stderr.log")
        self.assertEqual(self.plist(), {
            "Label": "com.dmytro.cc-accounts",
            "ProgramArguments": ["/usr/bin/python3", "-I", str(self.app / "acct"), "watch"],
            "RunAtLoad": True,
            "KeepAlive": True,
            "ExitTimeOut": 90,
            "ThrottleInterval": 10,
            "ProcessType": "Background",
            "Umask": 0o077,
            "EnvironmentVariables": {"PATH": ":".join(path_with(self.claude))},
            "StandardOutPath": log,
            "StandardErrorPath": log,
        })
        self.assertNotEqual(log, str(self.p.home / "watcher.log"))     # the watcher writes and rotates that one
        self.assertEqual(mode_of(self.plist_path()), 0o644)

    def test_the_path_has_no_claude_folder_when_claude_is_unknown(self):
        self.claude.unlink()
        self.ok()
        self.assertEqual(self.plist()["EnvironmentVariables"], {"PATH": BASE_PATH})

    def test_the_path_has_the_system_folders_first_then_the_link_and_the_program_behind_it(self):
        native = self.tmp / "node" / "lib" / "claude-code" / "bin"
        native.mkdir(parents=True)
        (native / "claude.exe").write_text("native\n")
        (native / "claude.exe").chmod(0o755)
        self.claude.unlink()
        os.symlink(str(native / "claude.exe"), str(self.claude))
        self.ok()
        entries = self.plist()["EnvironmentVariables"]["PATH"].split(":")
        self.assertEqual(entries[:5], BASE_PATH.split(":"))
        self.assertEqual(entries[5:], [str(self.cbin), os.path.dirname(os.path.realpath(str(native / "claude.exe")))])

    def test_a_claude_folder_that_is_a_system_folder_is_not_listed_twice(self):
        plist = install.agent_plist(self.p, "/usr/local/bin/claude-that-is-not-there")
        self.assertEqual(plist["EnvironmentVariables"]["PATH"], BASE_PATH)

    def test_the_watcher_log_launchd_creates_is_private(self):
        self.ok()
        self.assertEqual(self.plist()["Umask"], 0o077)
        self.assertEqual(self.plist()["Umask"], 63)

    def test_launchctl_boots_the_old_agent_out_then_bootstraps_the_new_one(self):
        self.ok()
        uid = os.getuid()
        self.assertEqual(self.run.launchctl(), [
            ["launchctl", "bootout", "gui/%d/com.dmytro.cc-accounts" % uid],
            ["launchctl", "bootstrap", "gui/%d" % uid, str(self.plist_path())],
        ])

    def test_the_result_of_bootout_is_ignored(self):
        for answer in ((0, ""), (3, "No such process"), (113, "Could not find service")):
            with self.subTest(answer):
                self.run.bootout = answer
                self.assertEqual(self.go()[0], 0)

    def test_a_bootout_that_cannot_run_is_ignored_too(self):
        def only_bootstrap_runs(argv, **kwargs):
            if argv[:2] == ["launchctl", "bootout"]:
                raise OSError("no launchctl")
            return self.run(argv, **kwargs)

        self.assertEqual(self.go(run=only_bootstrap_runs)[0], 0)

    def test_a_failing_bootstrap_is_one_line_and_exit_1(self):
        self.run.bootstrap = [(5, "Bootstrap failed: 5: Input/output error\n")]
        code, lines = self.go()
        self.assertEqual(code, 1)
        self.assertEqual(self.step(lines, 8), "8. launch agent could not be loaded: Bootstrap failed: 5: "
                                              "Input/output error")
        self.assertTrue(self.plist_path().exists(), "the plist stays written")

    def test_bootstrap_is_tried_again_while_the_old_agent_is_still_going_away(self):
        self.run.bootstrap = [(5, "Bootstrap failed: 5: Input/output error\n"), (0, "")]
        code, lines = self.go()
        self.assertEqual(code, 0)
        self.assertEqual(len([c for c in self.run.calls if c[:2] == ["launchctl", "bootstrap"]]), 2)
        self.assertEqual(self.sleeps, [install.BOOTSTRAP_WAIT])
        self.assertTrue(self.step(lines, 8).startswith("8. launch agent com.dmytro.cc-accounts loaded"))

    def test_bootstrap_gives_up_after_a_few_tries(self):
        self.run.bootstrap = [(5, "Bootstrap failed: 5: Input/output error\n")]
        self.assertEqual(self.go()[0], 1)
        self.assertEqual(len([c for c in self.run.calls if c[:2] == ["launchctl", "bootstrap"]]),
                         install.BOOTSTRAP_TRIES)

    def test_launchctl_runs_without_the_store_lock(self):
        self.ok()
        flags = [free for call, free in zip(self.run.calls, self.run.lock_free) if call[0] == "launchctl"]
        self.assertEqual(flags, [True, True])


# ------------------------------------------------------------------------------- twice

class TwiceTests(InstallTestCase):
    def test_install_twice_is_harmless(self):
        self.write_old_bar()
        first_lines = self.ok()
        tree, items = self.tree(), copy.deepcopy(self.kc.items)
        calls_before = len(self.run.calls)
        second_lines = self.ok()
        self.assertEqual(self.tree(), tree)                             # every file, link and folder, byte for byte
        self.assertEqual(self.kc.items, items)
        self.assertEqual([k for k in self.tree() if k.endswith(".tmp")], [])
        self.assertEqual(self.step(second_lines, 2), "2. nothing to migrate")
        self.assertEqual(self.step(second_lines, 6), "6. status bar already up to date")
        self.assertEqual(self.step(second_lines, 5),
                         "5. %s already points to %s" % (self.where.bin_link, self.app / "acct"))
        for number in (1, 3, 4, 7, 8):
            self.assertEqual(self.step(second_lines, number), self.step(first_lines, number))
        again = [c for c in self.run.calls[calls_before:]]              # only the agent is reloaded
        self.assertEqual([c[:2] for c in again], [["launchctl", "bootout"], ["launchctl", "bootstrap"]])
        self.assertNotIn(OFF_LINE, second_lines)


# ------------------------------------------------------------------------------- uninstall

class UninstallTests(InstallTestCase):
    def test_uninstall_removes_what_install_made_and_keeps_the_parked_logins(self):
        self.ok()
        items = copy.deepcopy(self.kc.items)
        deletes = [op for op in self.kc.ops if op[0] == "delete"]
        code, lines = self.take_down()
        self.assertEqual(code, 0, lines)
        self.assertFalse((self.where.launch_agents / "com.dmytro.cc-accounts.plist").exists())
        self.assertFalse(self.where.bin_link.is_symlink() or self.where.bin_link.exists())
        self.assertFalse((self.where.skills_dir / "acct").exists())
        self.assertEqual(self.kc.items, items)
        self.assertEqual([op for op in self.kc.ops if op[0] == "delete"], deletes)
        self.assertTrue((self.p.home / "settings.json").exists())
        self.assertIn("parked logins and settings are kept in the Keychain (service cc-accounts) and %s"
                      % self.p.home, lines)
        self.assertTrue(any("status bar" in l and "not restored" in l for l in lines), lines)
        self.assertTrue(self.where.statusline.exists(), "the new status bar stays")
        self.assertFalse(self.app.exists())
        self.assertIn("removed %s" % self.app, lines)

    def test_uninstall_says_the_launch_agent_was_removed_and_claims_no_stop(self):
        self.ok()
        code, lines = self.take_down()
        self.assertIn("launch agent removed", lines)
        self.assertFalse([l for l in lines if "stopped" in l], lines)

    def test_uninstall_with_a_plist_that_cannot_be_removed_does_not_say_removed(self):
        self.ok()
        self.where.launch_agents.chmod(0o500)
        self.addCleanup(self.where.launch_agents.chmod, 0o700)
        code, lines = self.take_down()
        self.assertEqual(code, 1)
        self.assertNotIn("launch agent removed", lines)
        self.assertTrue(any(l.startswith("could not remove %s" % (self.where.launch_agents / "com.dmytro.cc-accounts.plist"))
                            for l in lines), lines)
        # launchd would restart the watcher from the copy every 10 s: the copy stays while the plist does
        self.assertTrue((self.app / "acct").is_file())
        self.assertIn("the program copy in %s was kept: the launch agent file is still there" % self.app, lines)
        self.assertNotIn("removed %s" % self.app, lines)
        self.assertFalse(os.path.lexists(str(self.where.bin_link)))         # the rest is done as before
        self.assertFalse((self.where.skills_dir / "acct").exists())
        self.assertIn("parked logins and settings are kept in the Keychain (service cc-accounts) and %s"
                      % self.p.home, lines)

    def test_uninstall_removes_only_the_skill_files_the_program_has(self):
        self.ok()
        (self.where.skills_dir / "acct" / "notes.md").write_text("the owner's notes\n")
        (self.where.skills_dir / "acct" / "extra").mkdir()
        (self.where.skills_dir / "acct" / "extra" / "more.md").write_text("more\n")
        code, lines = self.take_down()
        self.assertEqual(code, 0, lines)
        self.assertFalse((self.where.skills_dir / "acct" / "SKILL.md").exists())
        self.assertEqual((self.where.skills_dir / "acct" / "notes.md").read_text(), "the owner's notes\n")
        self.assertEqual((self.where.skills_dir / "acct" / "extra" / "more.md").read_text(), "more\n")
        self.assertIn("removed the files of the tool from %s; the other files stay"
                      % (self.where.skills_dir / "acct"), lines)

    def test_uninstall_also_takes_away_a_usage_skill_an_earlier_install_brought(self):
        self.ok()
        (self.where.skills_dir / "usage").mkdir()
        (self.where.skills_dir / "usage" / "SKILL.md").write_text(SKILL_USAGE, encoding="utf-8")
        (self.where.skills_dir / "mine").mkdir()
        (self.where.skills_dir / "mine" / "SKILL.md").write_text("mine\n")
        code, lines = self.take_down()
        self.assertEqual(code, 0, lines)
        self.assertFalse((self.where.skills_dir / "usage").exists())
        self.assertIn("removed the earlier usage skill of the tool (%s)" % (self.where.skills_dir / "usage"), lines)
        self.assertEqual((self.where.skills_dir / "mine" / "SKILL.md").read_text(), "mine\n")

    def test_uninstall_rewrites_the_accounts_file_with_the_account_lines_only(self):
        self.ok()
        self.edit_settings(lambda s: (setattr(s, "lock", "kz"), setattr(s.accounts[1], "paused", "manual")))
        self.edit_state(lambda st: setattr(st, "last_switch", {"at": NOW, "from": "pers", "to": "kz", "reason": "wall"}))
        with store.locked(self.p):
            s, st = store.load_settings(self.p), store.load_state(self.p)
            store.write_bar_conf(self.p, store.bar_conf(s, st, {}, NOW))
        self.assertNotEqual(self.p.bar_conf.read_text().splitlines()[0], "kz@example.com|kz|Team|")   # marks
        code, lines = self.take_down()
        self.assertEqual(code, 0, lines)
        self.assertEqual(self.p.bar_conf.read_text(encoding="utf-8").splitlines(),
                         ["kz@example.com|kz|Team|", "pers@example.com|pers|Max|"])
        self.assertIn("the status bar's accounts file now lists the accounts without marks", lines)

    def test_uninstall_writes_no_accounts_file_where_there_was_none(self):
        code, lines = self.take_down()
        self.assertFalse(self.p.bar_conf.exists())

    def test_uninstall_removes_a_link_into_the_repository_left_by_an_older_install(self):
        self.where.bin_link.parent.mkdir(parents=True)
        os.symlink(str(install.REPO / "acct"), str(self.where.bin_link))
        code, lines = self.take_down()
        self.assertEqual(code, 0, lines)
        self.assertFalse(os.path.lexists(str(self.where.bin_link)))

    def test_uninstall_boots_the_agent_out_and_ignores_the_result(self):
        self.ok()
        calls_before = len(self.run.calls)
        self.run.bootout = (113, "Could not find service")
        self.assertEqual(self.take_down()[0], 0)
        self.assertEqual(self.run.calls[calls_before:],
                         [["launchctl", "bootout", "gui/%d/com.dmytro.cc-accounts" % os.getuid()]])
        self.assertTrue(all(self.run.lock_free))

    def test_uninstall_leaves_a_foreign_symlink_alone(self):
        self.where.bin_link.parent.mkdir(parents=True)
        os.symlink(str(self.tmp / "some-other-acct"), str(self.where.bin_link))
        code, lines = self.take_down()
        self.assertEqual(code, 0)
        self.assertEqual(os.readlink(str(self.where.bin_link)), str(self.tmp / "some-other-acct"))
        self.assertTrue(any("left" in l and str(self.where.bin_link) in l for l in lines), lines)

    def test_uninstall_leaves_a_regular_file_at_the_link_path_alone(self):
        self.where.bin_link.parent.mkdir(parents=True)
        self.where.bin_link.write_text("mine\n")
        self.assertEqual(self.take_down()[0], 0)
        self.assertEqual(self.where.bin_link.read_text(), "mine\n")

    def test_uninstall_on_a_machine_where_nothing_was_installed(self):
        code, lines = self.take_down()
        self.assertEqual(code, 0, lines)
        self.assertIn("parked logins and settings are kept in the Keychain (service cc-accounts) and %s"
                      % self.p.home, lines)

    def test_uninstall_keeps_skills_that_are_not_ours(self):
        self.ok()
        (self.where.skills_dir / "mine").mkdir()
        self.take_down()
        self.assertTrue((self.where.skills_dir / "mine").is_dir())


# ------------------------------------------------------------------------------- the commands

class CommandTests(InstallTestCase):
    def test_acct_install_runs_the_installer_with_the_seams(self):
        code, out, err = self.acct("install")
        self.assertEqual((code, err), (0, ""), out)
        lines = out.splitlines()
        self.assertEqual([l[0] for l in lines if re.match(r"\d\. ", l)], list("12345678"))
        self.assertTrue(self.where.bin_link.is_symlink())
        self.assertEqual(self.names(), ["kz", "pers"])
        self.assertEqual(self.sleeps, [])

    def test_acct_install_with_problems_exits_1_with_one_error_line(self):
        self.where.bin_link.parent.mkdir(parents=True)
        self.where.bin_link.write_text("mine\n")
        code, out, err = self.acct("install")
        self.assertEqual(code, 1)
        self.assertEqual(err, "install finished with problems; see the lines above\n")
        self.assertIn("5. ", out)

    def test_acct_uninstall_runs_the_uninstaller_and_never_touches_the_keychain(self):
        self.ok()
        items, ops = copy.deepcopy(self.kc.items), list(self.kc.ops)
        code, out, err = self.acct("uninstall")
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(self.kc.items, items)
        self.assertEqual(self.kc.ops, ops)
        self.assertFalse(self.where.bin_link.is_symlink())
        self.assertIn("kept in the Keychain", out)

    def test_acct_uninstall_with_problems_exits_1_with_one_error_line(self):
        self.ok()
        self.where.skills_dir.chmod(0o500)
        self.addCleanup(self.where.skills_dir.chmod, 0o700)
        code, out, err = self.acct("uninstall")
        self.assertEqual(code, 1)
        self.assertEqual(err, "uninstall finished with problems; see the lines above\n")

    def test_both_commands_take_no_arguments(self):
        for name in ("install", "uninstall"):
            code, out, err = self.acct(name, "now")
            self.assertEqual((code, out, err), (1, "", "usage: acct %s\n" % name))
        self.assertEqual(self.run.calls, [])

    def test_help_lists_both(self):
        code, out, err = self.acct("help")
        self.assertEqual(code, 0)
        for name in ("install", "uninstall"):
            self.assertRegex(out, r"(?m)^  %s\b" % name)

    def test_a_busy_store_is_the_usual_one_line_error(self):
        with mock.patch.object(store, "locked", side_effect=store.StoreBusy("busy")):
            code, out, err = self.acct("install")
        self.assertEqual((code, out), (1, "1. home folder %s is ready\n" % self.p.home))
        self.assertEqual(err, "another acct command or the watcher is busy; try again\n")


if __name__ == "__main__":
    unittest.main()
