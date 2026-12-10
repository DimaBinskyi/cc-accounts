import calendar
import copy
import hashlib
import io
import json
import os
import shlex
import stat
import subprocess
import tempfile
import time
import unicodedata
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest import mock

from ccaccounts import cli, panes, picker, signin, store, swap, watcher
from ccaccounts.keychain import FakeKeychain, KeychainError
from ccaccounts.paths import LIVE_SERVICE, PARK_SERVICE, Paths
from ccaccounts.signin import SignInError
from ccaccounts.store import Account, Settings, State
from ccaccounts.swap import SwapError


def ts(year, month, day, hour=0, minute=0):
    """Epoch seconds of a UTC time (the tests run in UTC, see CliTestCase.setUp)."""
    return calendar.timegm((year, month, day, hour, minute, 0))


NOW = ts(2026, 12, 9, 20, 0)             # a Wednesday, 20:00
SWITCHED_AT = ts(2026, 12, 9, 18, 35)
USER = "tester"
SECRET = "tok-secret-"                   # every token value below contains this; it must never be printed
KZ, PERS, NEW = "uuid-kz-0001", "uuid-pers-0002", "uuid-new-0003"
LIVE = (LIVE_SERVICE, USER)
KZ_ENDS, PERS_ENDS = ts(2027, 1, 7, 12), ts(2027, 1, 5, 12)

STATUS = (
    "▶ 1 kz    Team  5h  45% ↻2h39  wk  8% ↻Sun   login ends 2027-01-07\n"
    "  2 pers  Max   5h ~62% ↻1h09  wk ~13% ↻Sat  login ends 2027-01-05  paused (paid-usage)\n"
    "automatic: on · lock: none · last switch: 18:35 kz → pers (wall)\n"
)


def login(uuid, tag, ends=KZ_ENDS, sub="team"):
    return {
        "accessToken": SECRET + "access-" + tag,
        "refreshToken": SECRET + "refresh-" + tag,
        "expiresAt": (NOW + 8 * 3600) * 1000,
        "refreshTokenExpiresAt": ends * 1000,
        "accountUuid": uuid,
        "subscriptionType": sub,
        "scopes": ["user:inference", "user:profile"],
    }


def identity(uuid, email, org):
    return {"accountUuid": uuid, "emailAddress": email, "organizationName": org}


KZ_ID = identity(KZ, "kz@example.com", "Example Team")
PERS_ID = identity(PERS, "pers@example.com", "Personal")
NEW_ID = identity(NEW, "Jo.Doe+work@example.com", "Jo")
MCP = {"server-a": {"accessToken": SECRET + "mcp", "expiresAt": 1}}


def mode_of(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def unreadable(service, account):
    raise KeychainError("reading keychain service %r failed (simulated)" % service)


class Keychain(FakeKeychain):
    """FakeKeychain that records writes and deletes; `before_read(service, account)` may raise."""

    def __init__(self):
        super().__init__()
        self.before_read = None
        self.fail_delete = False
        self.writes, self.deletes = [], []

    def read(self, service, account):
        if self.before_read:
            self.before_read(service, account)
        return super().read(service, account)

    def write(self, service, account, obj):
        self.writes.append((service, account))
        super().write(service, account, obj)

    def delete(self, service, account):
        self.deletes.append((service, account))
        if self.fail_delete:
            raise KeychainError("deleting keychain service %r failed (simulated)" % service)
        super().delete(service, account)


class CliTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        env = {
            "HOME": str(self.tmp / "h"),
            "USER": USER,
            "TZ": "UTC",
            "CC_ACCOUNTS_HOME": str(self.tmp / "home"),
            "STATUSLINE_STATE_DIR": str(self.tmp / "bar"),
            "STATUSLINE_ACCOUNTS_CONF": str(self.tmp / "bar" / "accounts.conf"),
            "CC_ACCOUNTS_CLAUDE_JSON": str(self.tmp / "cj" / "claude.json"),
            "CC_ACCOUNTS_CLAUDE_DIR": str(self.tmp / "claude"),
        }
        self.addCleanup(time.tzset)               # runs after the environment is restored
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        time.tzset()
        self.p = Paths.from_env()
        self.p.claude_dir.mkdir(parents=True)
        self.p.claude_json.parent.mkdir(parents=True)

        self.kc = Keychain()
        self.cmux = object()               # any use of it by a command that is not mocked would fail
        self.sleeps = []
        self.sign_in_calls = []
        self.signed_in = None              # what the sign-in stub returns, or an exception it raises

        self.park(login(KZ, "kz-1", KZ_ENDS), KZ_ID)
        self.park(login(PERS, "pers-1", PERS_ENDS, sub="max"), PERS_ID)
        self.kc.items[LIVE] = {"claudeAiOauth": login(KZ, "kz-1", KZ_ENDS), "mcpOAuth": MCP}
        self.write_claude_json({"numStartups": 7, "oauthAccount": KZ_ID})
        store.save_settings(self.p, Settings(accounts=[
            Account("kz", "kz@example.com", KZ, "Team"),
            Account("pers", "pers@example.com", PERS, "Max", paused="paid-usage"),
        ]))
        store.save_state(self.p, State(
            active="kz", last_switch={"at": SWITCHED_AT, "from": "kz", "to": "pers", "reason": "wall"}))
        self.write_acct("kz@example.com", 45, NOW + 2 * 3600 + 39 * 60, 8, ts(2026, 12, 13, 12))
        self.write_acct("pers@example.com", 62, NOW + 3600 + 9 * 60, 13, ts(2026, 12, 12, 12))

    # --- the world ---------------------------------------------------------------------

    def park(self, the_login, the_identity):
        self.kc.items[(PARK_SERVICE, the_login["accountUuid"])] = {
            "claudeAiOauth": the_login, "oauthAccount": the_identity, "parkedAt": "2026-12-01 10:00:00"}

    def parked(self, uuid):
        return self.kc.items.get((PARK_SERVICE, uuid))

    def write_claude_json(self, data):
        self.p.claude_json.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def claude_json(self):
        return json.loads(self.p.claude_json.read_text(encoding="utf-8"))

    def write_acct(self, email, p5, t5, p7, t7):
        path = self.p.bar_dir / "acct" / email
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("%s %s %s %s\n" % (p5, t5, p7, t7))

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

    def live_uuid(self):
        return self.kc.items[LIVE]["claudeAiOauth"]["accountUuid"]

    def names(self):
        return [a.name for a in self.settings().accounts]

    def lock_is_free(self):
        try:
            with store.locked(self.p, timeout=0.05):
                return True
        except store.StoreBusy:
            return False

    # --- driving -----------------------------------------------------------------------

    def sleep(self, seconds):
        self.sleeps.append(seconds)

    def sign_in(self, p, kc, claude_bin, email, sso):
        self.sign_in_calls.append({"claude_bin": claude_bin, "email": email, "sso": sso,
                                   "lock_free": self.lock_is_free()})
        if isinstance(self.signed_in, BaseException):
            raise self.signed_in
        return copy.deepcopy(self.signed_in)

    def acct(self, *argv, **seams):
        """Run one command: (exit code, out, err). Every call also checks that no token value was printed."""
        out, err = io.StringIO(), io.StringIO()
        kwargs = dict(paths=self.p, keychain=self.kc, cmux=self.cmux, now=lambda: NOW,
                      sign_in=self.sign_in, sleep=self.sleep)
        kwargs.update(seams)
        code = cli.main(list(argv), out=out, err=err, **kwargs)
        self.assertNotIn(SECRET, out.getvalue() + err.getvalue(), "a token value reached the output")
        return code, out.getvalue(), err.getvalue()

    def ok(self, *argv, **seams):
        code, out, err = self.acct(*argv, **seams)
        self.assertEqual((code, err), (0, ""), "acct %s failed: %s" % (" ".join(argv), err))
        return out

    def fails(self, *argv, **seams):
        """The one error line of a command that must exit 1 and print nothing on stdout."""
        code, out, err = self.acct(*argv, **seams)
        self.assertEqual(code, 1, "acct %s should have failed" % " ".join(argv))
        self.assertEqual(out, "")
        self.assertTrue(err.endswith("\n") and "\n" not in err[:-1], "not one line: %r" % err)
        return err[:-1]

    def bar_conf_lines(self):
        return self.p.bar_conf.read_text(encoding="utf-8").splitlines()


# ------------------------------------------------------------------------------- status and usage

class StatusTests(CliTestCase):
    def test_status_format(self):
        self.assertEqual(self.ok("status"), STATUS)

    def test_no_arguments_print_status(self):
        # Not on a terminal and not in a cmux pane: the seams say so, whatever the test run itself is attached to.
        self.assertEqual(self.ok(isatty=lambda: False, environ={}), STATUS)

    def test_status_only_reads(self):
        before = sorted((str(e), e.stat().st_mtime_ns) for e in self.p.home.iterdir())
        self.ok("status")
        self.ok("usage")
        self.assertEqual(sorted((str(e), e.stat().st_mtime_ns) for e in self.p.home.iterdir()), before)
        self.assertFalse(self.p.bar_conf.exists())
        self.assertEqual(self.kc.writes, [])

    def test_unknown_percent_prints_a_question_mark_and_no_reset(self):
        (self.p.bar_dir / "acct" / "pers@example.com").unlink()
        self.edit_settings(lambda s: setattr(s.accounts[1], "paused", ""))
        lines = self.ok("status").splitlines()
        self.assertEqual(lines[0], "▶ 1 kz    Team  5h  45% ↻2h39  wk  8% ↻Sun  login ends 2027-01-07")
        self.assertEqual(lines[1], "  2 pers  Max   5h  ?" + " " * 10 + "wk  ?" + " " * 8 + "login ends 2027-01-05")

    def test_marks_after_the_login_date_come_in_a_fixed_order(self):
        self.edit_settings(lambda s: (setattr(s.accounts[1], "paused", "manual"), setattr(s, "lock", "pers")))
        self.edit_state(lambda st: (st.relogin.append("pers"), st.out_until.update({"pers": NOW + 3600})))
        lines = self.ok("status").splitlines()
        self.assertEqual(lines[1], "  2 pers  Max   5h ~62% ↻1h09  wk ~13% ↻Sat  login ends 2027-01-05"
                                   "  paused (manual)  re-login needed  locked  out until 21:00")
        self.assertEqual(lines[2], "automatic: on · lock: pers · last switch: 18:35 kz → pers (wall)")

    def test_an_out_until_on_another_day_carries_its_weekday(self):
        self.edit_state(lambda st: st.out_until.update({"pers": NOW + 5 * 3600}))       # Thursday 01:00
        self.assertTrue(self.ok("status").splitlines()[1].endswith("out until Thu 01:00"))
        self.edit_state(lambda st: st.out_until.update({"pers": NOW + 3 * 3600 + 59 * 60}))   # 23:59 today
        self.assertTrue(self.ok("status").splitlines()[1].endswith("out until 23:59"))

    def test_an_out_until_in_the_past_is_not_shown(self):
        self.edit_state(lambda st: st.out_until.update({"pers": NOW - 5}))
        self.assertNotIn("out until", self.ok("status"))

    def test_marker_and_last_seen_follow_the_account_in_use(self):
        self.edit_state(lambda st: setattr(st, "active", "pers"))
        lines = self.ok("status").splitlines()
        self.assertEqual(lines[0], "  1 kz    Team  5h ~45% ↻2h39  wk ~8% ↻Sun   login ends 2027-01-07")
        self.assertEqual(lines[1], "▶ 2 pers  Max   5h  62% ↻1h09  wk  13% ↻Sat  login ends 2027-01-05  paused (paid-usage)")

    def test_reset_under_an_hour_is_in_minutes(self):
        self.write_acct("kz@example.com", 45, NOW + 45 * 60 + 20, 8, ts(2026, 12, 13, 12))
        self.assertIn("5h  45% ↻45m", self.ok("status"))

    def test_login_missing_and_login_ended(self):
        del self.kc.items[(PARK_SERVICE, PERS)]
        self.edit_settings(lambda s: setattr(s.accounts[1], "paused", ""))
        self.park(login(KZ, "kz-1", ts(2026, 12, 1, 12)), KZ_ID)
        lines = self.ok("status").splitlines()
        self.assertTrue(lines[0].endswith("login ended 2026-12-01"), lines[0])
        self.assertTrue(lines[1].endswith("login missing"), lines[1])

    def test_login_without_expiry_and_unreadable_login(self):
        item = self.parked(PERS)
        del item["claudeAiOauth"]["refreshTokenExpiresAt"]
        self.assertTrue(self.ok("status").splitlines()[1].endswith("login end unknown" + " " * 6 + "paused (paid-usage)"))
        self.kc.before_read = unreadable
        self.assertIn("login unreadable", self.ok("status"))

    def test_summary_without_a_switch_and_with_automatic_off(self):
        self.edit_state(lambda st: setattr(st, "last_switch", None))
        self.edit_settings(lambda s: setattr(s, "auto", False))
        self.assertEqual(self.ok("status").splitlines()[-1], "automatic: off · lock: none · last switch: none")

    def test_a_switch_from_another_day_carries_its_date(self):
        yesterday = {"from": "kz", "to": "pers", "reason": "wall"}
        for at, shown in ((ts(2026, 12, 8, 18, 35), "2026-12-08 18:35"),       # yesterday
                          (ts(2026, 12, 8, 23, 59), "2026-12-08 23:59"),       # one minute before today
                          (ts(2026, 12, 9, 0, 0), "00:00"),                     # the first minute of today
                          (ts(2026, 12, 9, 20, 0), "20:00")):                   # now
            self.edit_state(lambda st: setattr(st, "last_switch", dict(yesterday, at=at)))
            expected = "automatic: on · lock: none · last switch: %s kz → pers (wall)" % shown
            self.assertEqual(self.ok("status").splitlines()[-1], expected)
        self.edit_state(lambda st: setattr(st, "last_switch", dict(yesterday, at=ts(2026, 12, 8, 18, 35))))
        self.assertIn("last switch: 2026-12-08 18:35 kz → pers (wall)", self.ok("usage").splitlines()[2])

    def test_no_accounts_yet(self):
        store.save_settings(self.p, Settings(accounts=[]))
        self.assertEqual(self.ok("status"), "no accounts yet; add one with: acct add <name>\n"
                                            "automatic: on · lock: none · last switch: 18:35 kz → pers (wall)\n")


SURFACE = "11111111-2222-3333-4444-555555555555"


class FakeSplitCmux:
    """Stands in for panes.Cmux in the no-argument case: records the splits it is asked for."""

    def __init__(self, opens=True):
        self.opens = opens
        self.splits = []

    def split_below(self, surface, command):
        self.splits.append((surface, command))
        return self.opens


class FakeTerminal:
    """A stream that says whether it is a terminal and keeps what is written to it."""

    def __init__(self, tty):
        self.tty = tty
        self.text = ""

    def isatty(self):
        return self.tty

    def write(self, text):
        self.text += text
        return len(text)

    def flush(self):
        pass


class NoArgumentTests(CliTestCase):
    """`acct` alone: the picker on a terminal, a split below the Claude pane for `! acct`, else the status."""

    def picker_run(self, result=0):
        patcher = mock.patch.object(picker, "run", return_value=result)
        calls = patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_on_a_terminal_the_picker_runs(self):
        run = self.picker_run(0)
        self.assertEqual(self.acct(isatty=lambda: True, environ={}), (0, "", ""))
        run.assert_called_once()
        self.assertEqual(run.call_args[0], (self.p, self.kc))

    def test_the_picker_exit_code_is_the_exit_code(self):
        self.picker_run(3)
        self.assertEqual(self.acct(isatty=lambda: True, environ={})[0], 3)

    def test_the_picker_gets_the_clock_and_a_runner_with_the_same_seams(self):
        run = self.picker_run()
        self.ok(isatty=lambda: True, environ={})
        kwargs = run.call_args[1]
        self.assertEqual(kwargs["now"](), NOW)
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(kwargs["runner"](["resume", "pers"], out, err), 0)  # the same store and keychain, no cmux
        self.assertEqual((out.getvalue(), err.getvalue()), ("resumed pers\n", ""))
        self.assertEqual(self.settings().accounts[1].paused, "")
        out.truncate(0)
        out.seek(0)
        self.assertEqual(kwargs["runner"](["status"], out, err), 0)
        self.assertEqual(out.getvalue(), STATUS.replace("  paused (paid-usage)", ""))
        self.assertEqual(kwargs["runner"](["use", "nobody"], out, err), 1)
        self.assertEqual(err.getvalue(), "no account named nobody\n")

    def test_on_a_terminal_in_a_cmux_pane_the_picker_runs_in_place(self):
        run = self.picker_run()
        cmux = FakeSplitCmux()
        self.ok(isatty=lambda: True, environ={"CMUX_SURFACE_ID": SURFACE}, cmux=cmux)
        run.assert_called_once()
        self.assertEqual(cmux.splits, [])

    def test_a_command_never_opens_the_picker(self):
        run = self.picker_run()
        cmux = FakeSplitCmux()
        out = self.ok("status", isatty=lambda: True, environ={"CMUX_SURFACE_ID": SURFACE}, cmux=cmux)
        self.assertEqual(out, STATUS)
        run.assert_not_called()
        self.assertEqual(cmux.splits, [])

    def test_without_a_terminal_in_a_cmux_pane_a_split_opens_below_that_pane(self):
        run = self.picker_run()
        cmux = FakeSplitCmux()
        out = self.ok(isatty=lambda: False, environ={"CMUX_SURFACE_ID": SURFACE}, cmux=cmux)
        self.assertEqual(out, "account picker opened in the split below\n")
        run.assert_not_called()
        self.assertEqual(len(cmux.splits), 1)
        surface, command = cmux.splits[0]
        self.assertEqual(surface, SURFACE)
        self.assertTrue(command.endswith("; exit"))
        self.assertEqual(command, shlex.quote(str(cli.ACCT_LAUNCHER)) + "; exit")

    def test_the_split_runs_the_launcher_next_to_the_package(self):
        self.assertEqual(cli.ACCT_LAUNCHER, Path(cli.__file__).resolve().parent.parent / "acct")
        self.assertTrue(cli.ACCT_LAUNCHER.is_file())

    def test_the_path_to_the_launcher_is_quoted(self):
        cmux = FakeSplitCmux()
        with mock.patch.object(cli, "ACCT_LAUNCHER", Path("/tmp/my tools/it's/acct")):
            self.ok(isatty=lambda: False, environ={"CMUX_SURFACE_ID": SURFACE}, cmux=cmux)
        command = cmux.splits[0][1]
        self.assertEqual(shlex.split(command.rsplit("; exit", 1)[0]), ["/tmp/my tools/it's/acct"])

    def test_a_split_that_cannot_open_falls_back_to_the_status(self):
        cmux = FakeSplitCmux(opens=False)
        self.assertEqual(self.ok(isatty=lambda: False, environ={"CMUX_SURFACE_ID": SURFACE}, cmux=cmux), STATUS)
        self.assertEqual(len(cmux.splits), 1)

    def test_without_a_terminal_and_without_a_pane_the_status_prints(self):
        cmux = FakeSplitCmux()
        self.assertEqual(self.ok(isatty=lambda: False, environ={}, cmux=cmux), STATUS)
        self.assertEqual(self.ok(isatty=lambda: False, environ={"CMUX_SURFACE_ID": ""}, cmux=cmux), STATUS)
        self.assertEqual(cmux.splits, [])

    def test_an_invalid_surface_id_never_reaches_cmux_and_the_status_prints(self):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        for bad in (" ", "-x", "--focus", SURFACE + " ", "surface:", "pane:1", SURFACE + "\n"):
            cmux = panes.Cmux(bin="/fake/cmux", run=run)
            self.assertEqual(self.ok(isatty=lambda: False, environ={"CMUX_SURFACE_ID": bad}, cmux=cmux), STATUS, bad)
        self.assertEqual(calls, [])

    def test_a_valid_surface_goes_to_cmux_as_a_split_below_it(self):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        cmux = panes.Cmux(bin="/fake/cmux", run=run)
        self.ok(isatty=lambda: False, environ={"CMUX_SURFACE_ID": SURFACE}, cmux=cmux)
        self.assertEqual(calls, [["/fake/cmux", "new-split", "down", "--surface", SURFACE, "--focus", "true",
                                  "--command", shlex.quote(str(cli.ACCT_LAUNCHER)) + "; exit"]])

    def test_the_environment_is_the_processs_own_by_default(self):
        cmux = FakeSplitCmux()
        with mock.patch.dict(os.environ, {"CMUX_SURFACE_ID": SURFACE}):
            out = self.ok(isatty=lambda: False, cmux=cmux)
        self.assertEqual(out, "account picker opened in the split below\n")
        self.assertEqual([s[0] for s in cmux.splits], [SURFACE])

    def test_by_default_a_terminal_means_stdin_and_the_output_both_are_one(self):
        run = self.picker_run()

        def main_with(stdin, out):
            with mock.patch.dict(os.environ):
                os.environ.pop("CMUX_SURFACE_ID", None)
                with mock.patch.object(cli.sys, "stdin", stdin):
                    return cli.main([], out=out, err=io.StringIO(), paths=self.p, keychain=self.kc,
                                    cmux=FakeSplitCmux(), now=lambda: NOW)

        # A buffer is not a terminal: the status is printed, whatever stdin is.
        out = io.StringIO()
        self.assertEqual(main_with(FakeTerminal(True), out), 0)
        self.assertEqual(out.getvalue(), STATUS)
        run.assert_not_called()
        # Output on a terminal but input from a pipe: the status again.
        out = FakeTerminal(True)
        self.assertEqual(main_with(FakeTerminal(False), out), 0)
        self.assertEqual(out.text, STATUS)
        run.assert_not_called()
        # Both on a terminal: the picker.
        out = FakeTerminal(True)
        self.assertEqual(main_with(FakeTerminal(True), out), 0)
        self.assertEqual(out.text, "")
        run.assert_called_once()

    def test_a_stream_that_cannot_say_is_not_a_terminal(self):
        closed = io.StringIO()
        closed.close()
        self.assertFalse(cli._is_terminal(closed))
        self.assertFalse(cli._is_terminal(None))
        self.assertFalse(cli._is_terminal(object()))
        self.assertFalse(cli._is_terminal(io.StringIO()))
        self.assertTrue(cli._is_terminal(FakeTerminal(True)))
        self.assertFalse(cli._is_terminal(FakeTerminal(False)))


class UsageTests(CliTestCase):
    def switch(self, hour, frm, to, reason, before=None):
        at = ts(2026, 12, 1, hour, 0)
        store.append_switch(self.p, {"at": at, "from": frm, "to": to, "reason": reason,
                                     "target_before": {"p5": before, "p7": 3}})
        return at

    def cost(self, switch_at, to, after):
        store.append_switch(self.p, {"at": switch_at + 600, "cost_of": switch_at, "to": to,
                                     "target_after": {"p5": after, "p7": 4}})

    def test_usage_lists_last_five(self):
        self.switch(8, "kz", "pers", "manual", before=1)
        s1 = self.switch(9, "pers", "kz", "wall", before=10)
        self.cost(s1, "kz", 11)
        self.switch(10, "kz", "pers", "wall", before=20)
        s3 = self.switch(11, "pers", "kz", "back-when-free", before=30)
        self.cost(s3, "kz", 35)
        self.switch(12, "kz", "pers", "hand-login", before=40)
        self.switch(13, None, "kz", "hand-login", before=None)
        s6 = self.switch(14, "kz", "pers", "early-5h", before=60)
        self.cost(s6, "pers", None)
        out = self.ok("usage")
        self.assertTrue(out.startswith(STATUS))
        self.assertEqual(out[len(STATUS):], (
            "Last switches:\n"
            "2026-12-01 14:00  kz → pers  early-5h\n"           # cost entry, but 'after' unknown: no target part
            "2026-12-01 13:00  ? → kz  hand-login\n"             # no 'before' known, no cost entry
            "2026-12-01 12:00  kz → pers  hand-login\n"          # 'before' known, no cost entry: no target part
            "2026-12-01 11:00  pers → kz  back-when-free  target 5h 30% → 35%\n"
            "2026-12-01 10:00  kz → pers  wall\n"
        ))

    def test_usage_pairs_a_switch_with_its_cost_entry_and_skips_cost_rows(self):
        at = self.switch(9, "kz", "pers", "wall", before=62)
        self.cost(at, "pers", 70)
        out = self.ok("usage")
        rows = out[len(STATUS):].splitlines()
        self.assertEqual(rows, ["Last switches:", "2026-12-01 09:00  kz → pers  wall  target 5h 62% → 70%"])

    def test_usage_with_no_switches(self):
        self.assertEqual(self.ok("usage")[len(STATUS):], "Last switches: none\n")

    def test_usage_finds_a_cost_entry_written_after_a_later_switch(self):
        first = self.switch(9, "kz", "pers", "manual", before=62)
        second = self.switch(10, "pers", "kz", "manual", before=15)
        self.cost(first, "pers", 70)                      # written after the second switch
        self.cost(second, "kz", 25)
        self.assertEqual(self.ok("usage")[len(STATUS):], (
            "Last switches:\n"
            "2026-12-01 10:00  pers → kz  manual  target 5h 15% → 25%\n"
            "2026-12-01 09:00  kz → pers  manual  target 5h 62% → 70%\n"))


# ------------------------------------------------------------------------------- use, pause, lock, ...

class UseTests(CliTestCase):
    def test_use_switches_and_sets_hold_back(self):
        with mock.patch.object(swap, "switch_to", wraps=swap.switch_to) as switch_to:
            self.assertEqual(self.ok("use", "pers"), "now on pers\n")
        args, kwargs = switch_to.call_args
        self.assertEqual(args[4:7], ("pers", "manual", NOW))
        self.assertTrue(kwargs["at_wall"])
        self.assertEqual(self.live_uuid(), PERS)
        self.assertEqual(self.claude_json()["oauthAccount"]["accountUuid"], PERS)
        st = self.state()
        self.assertEqual((st.active, st.hold_back), ("pers", True))
        self.assertEqual(store.last_switches(self.p, 1)[0]["reason"], "manual")

    def test_use_the_account_already_in_use(self):
        self.assertFalse(self.state().hold_back)
        self.assertEqual(self.ok("use", "kz"), "already on kz\n")
        self.assertEqual(self.live_uuid(), KZ)
        self.assertTrue(self.state().hold_back)             # it is the owner's choice either way

    def test_use_forgets_what_it_knew_about_the_account(self):
        self.edit_state(lambda st: st.out_until.update({"pers": NOW + 3000, "kz": NOW + 99}))
        self.ok("use", "pers")
        self.assertEqual(self.state().out_until, {"kz": NOW + 99})
        self.assertFalse((self.p.bar_dir / "acct" / "pers@example.com").exists())
        self.assertTrue((self.p.bar_dir / "acct" / "kz@example.com").exists())

    def test_use_forgets_also_when_already_there(self):
        self.edit_state(lambda st: st.out_until.update({"kz": NOW + 99}))
        self.assertEqual(self.ok("use", "kz"), "already on kz\n")
        self.assertEqual(self.state().out_until, {})
        self.assertFalse((self.p.bar_dir / "acct" / "kz@example.com").exists())

    def test_use_adopts_a_hand_login_before_switching(self):
        self.kc.items[LIVE] = {"claudeAiOauth": login(NEW, "new-1", ts(2027, 1, 20), sub="max"), "mcpOAuth": MCP}
        self.write_claude_json({"numStartups": 7, "oauthAccount": NEW_ID})
        out = self.ok("use", "pers")
        self.assertEqual(out, "new account jodoework added last: it is the login signed in by hand\n"
                              "now on pers\n")
        self.assertEqual(self.names(), ["kz", "pers", "jodoework"])
        self.assertEqual(self.parked(NEW)["claudeAiOauth"]["accessToken"], SECRET + "access-new-1")
        self.assertEqual(self.live_uuid(), PERS)
        self.assertEqual(self.state().active, "pers")

    def test_use_leaves_a_known_hand_login_parked_without_a_word(self):
        self.kc.items[LIVE] = {"claudeAiOauth": login(PERS, "pers-hand", PERS_ENDS, sub="max")}
        self.write_claude_json({"oauthAccount": PERS_ID})
        self.assertEqual(self.ok("use", "kz"), "now on kz\n")
        self.assertEqual(self.parked(PERS)["claudeAiOauth"]["accessToken"], SECRET + "access-pers-hand")

    def test_use_rewrites_the_status_bar_accounts_file(self):
        self.ok("use", "pers")
        self.assertTrue(self.bar_conf_lines()[-1].startswith("@|"))
        self.assertIn("⇄ 20:00", self.bar_conf_lines()[-1])

    def test_a_failed_switch_changes_nothing_that_was_decided(self):
        del self.kc.items[LIVE]
        self.assertEqual(self.fails("use", "pers"), "Claude Code has no stored login; nothing was changed")
        self.assertEqual(self.state().active, "kz")

    def test_a_failed_switch_still_saves_the_hand_login_that_was_parked_before_it(self):
        self.kc.items[LIVE] = {"claudeAiOauth": login(NEW, "new-1", ts(2027, 1, 20), sub="max")}
        self.write_claude_json({"oauthAccount": NEW_ID})
        with mock.patch.object(swap, "switch_to", side_effect=SwapError("the swap did not happen", retry=False)):
            code, out, err = self.acct("use", "pers")
        self.assertEqual((code, err), (1, "the swap did not happen\n"))
        self.assertEqual(out, "new account jodoework added last: it is the login signed in by hand\n")
        self.assertEqual(self.names(), ["kz", "pers", "jodoework"])
        self.assertEqual(self.state().active, "jodoework")
        self.assertIsNotNone(self.parked(NEW))

    def test_wrong_arguments(self):
        self.assertEqual(self.fails("use"), "usage: acct use <name>")
        self.assertEqual(self.fails("use", "kz", "pers"), "usage: acct use <name>")

    # --- ruling R26: a manual choice releases a lock held on another account

    def test_use_releases_a_lock_held_on_another_account(self):
        self.edit_settings(lambda s: setattr(s, "lock", "kz"))
        self.assertEqual(self.ok("use", "pers"), "now on pers\nlock on kz released\n")
        self.assertEqual((self.settings().lock, self.state().active, self.live_uuid()), (None, "pers", PERS))
        self.assertNotIn("lock: kz", self.ok("status"))
        self.assertNotIn("🔒", "".join(self.bar_conf_lines()))

    def test_use_of_the_account_in_use_releases_a_lock_held_on_another_one(self):
        self.edit_settings(lambda s: setattr(s, "lock", "pers"))
        self.assertEqual(self.ok("use", "kz"), "already on kz\nlock on pers released\n")
        self.assertIsNone(self.settings().lock)

    def test_use_of_the_locked_account_keeps_the_lock(self):
        self.edit_settings(lambda s: setattr(s, "lock", "kz"))
        self.assertEqual(self.ok("use", "kz"), "already on kz\n")
        self.assertEqual(self.settings().lock, "kz")

    def test_a_failed_use_keeps_the_lock(self):
        self.edit_settings(lambda s: setattr(s, "lock", "kz"))
        del self.kc.items[LIVE]
        self.fails("use", "pers")
        self.assertEqual(self.settings().lock, "kz")

    def test_lock_moves_the_lock_from_another_account(self):
        self.edit_settings(lambda s: setattr(s, "lock", "kz"))
        self.assertEqual(self.ok("lock", "pers"), "now on pers\nlocked on pers\n")
        self.assertEqual((self.settings().lock, self.state().active), ("pers", "pers"))

    def sign_in_to_pers_by_hand(self):
        """kz is locked and in use; the owner signs in to pers by hand (the watcher has not seen it yet)."""
        self.edit_settings(lambda s: setattr(s, "lock", "kz"))
        self.kc.items[LIVE] = {"claudeAiOauth": login(PERS, "pers-hand", PERS_ENDS, sub="max")}
        self.write_claude_json({"oauthAccount": PERS_ID})

    def test_a_hand_login_adopted_by_use_releases_the_lock_even_when_the_switch_then_fails(self):
        self.sign_in_to_pers_by_hand()
        with mock.patch.object(swap, "switch_to", side_effect=SwapError("the swap did not happen", retry=False)):
            code, out, err = self.acct("use", "kz")
        self.assertEqual((code, err), (1, "the swap did not happen\n"))
        self.assertEqual(out, "lock on kz released\n")
        self.assertIsNone(self.settings().lock)
        self.assertEqual(self.state().active, "pers")
        self.assertNotIn("🔒", "".join(self.bar_conf_lines()))

    def test_a_hand_login_adopted_by_lock_releases_the_old_lock_even_when_the_switch_then_fails(self):
        self.sign_in_to_pers_by_hand()
        with mock.patch.object(swap, "switch_to", side_effect=SwapError("the swap did not happen", retry=False)):
            code, out, err = self.acct("lock", "kz")
        self.assertEqual((code, err), (1, "the swap did not happen\n"))
        self.assertEqual(out, "lock on kz released\n")
        self.assertEqual((self.settings().lock, self.state().active), (None, "pers"))

    def test_a_hand_login_adopted_by_use_says_the_lock_is_released_once(self):
        self.sign_in_to_pers_by_hand()
        self.assertEqual(self.ok("use", "pers"), "lock on kz released\nalready on pers\n")
        self.assertEqual((self.settings().lock, self.state().active), (None, "pers"))
        self.sign_in_to_pers_by_hand()
        self.edit_state(lambda st: setattr(st, "active", "kz"))
        self.assertEqual(self.ok("use", "kz"), "lock on kz released\nnow on kz\n")
        self.assertEqual((self.settings().lock, self.state().active, self.live_uuid()), (None, "kz", KZ))

    def test_a_hand_login_of_the_locked_account_keeps_the_lock(self):
        self.edit_settings(lambda s: setattr(s, "lock", "kz"))
        self.edit_state(lambda st: setattr(st, "active", "pers"))      # kz was signed in by hand
        self.assertEqual(self.ok("use", "kz"), "already on kz\n")
        self.assertEqual(self.settings().lock, "kz")

    # --- the bookkeeping of a hand login and of "already on"

    def add_session_reading(self, sid="s1", reading="45 1796850000 8 1797000000"):
        sess = self.p.bar_dir / "sess" / sid
        sess.parent.mkdir(parents=True, exist_ok=True)
        sess.write_text("%s\t0\t%d\t%s\n%s\n" % ("", NOW, "/nowhere.jsonl", reading))
        return sess.with_name(sid + ".stale")

    def test_use_of_the_account_in_use_marks_the_readings_stale(self):
        stale = self.add_session_reading()
        self.assertEqual(self.ok("use", "kz"), "already on kz\n")
        self.assertEqual(stale.read_text(), "45 1796850000 8 1797000000\n")

    def test_lock_of_the_account_in_use_marks_the_readings_stale(self):
        stale = self.add_session_reading()
        self.ok("lock", "kz")
        self.assertTrue(stale.exists())

    def test_use_that_adopts_a_hand_login_keeps_the_same_books_as_the_watcher(self):
        self.kc.items[LIVE] = {"claudeAiOauth": login(PERS, "pers-hand", PERS_ENDS, sub="max")}
        self.write_claude_json({"oauthAccount": PERS_ID})
        self.edit_state(lambda st: st.out_until.update({"pers": NOW + 3000}))
        stale = self.add_session_reading()
        with mock.patch.object(swap, "record_hand_login", wraps=swap.record_hand_login) as record:
            self.assertEqual(self.ok("use", "pers"), "already on pers\n")
        self.assertEqual(record.call_count, 1)
        self.assertTrue(stale.exists())
        self.assertEqual(self.state().out_until, {})
        self.assertFalse((self.p.bar_dir / "acct" / "pers@example.com").exists())
        self.assertEqual(store.last_switches(self.p, 5), [{"at": NOW, "from": "kz", "to": "pers", "reason": "hand-login"}])
        self.assertEqual(self.state().last_switch, {"at": NOW, "from": "kz", "to": "pers", "reason": "hand-login"})

    def test_use_that_adopts_a_hand_login_and_switches_on_logs_both(self):
        self.kc.items[LIVE] = {"claudeAiOauth": login(PERS, "pers-hand", PERS_ENDS, sub="max")}
        self.write_claude_json({"oauthAccount": PERS_ID})
        self.assertEqual(self.ok("use", "kz"), "now on kz\n")
        self.assertEqual([(e["from"], e["to"], e["reason"]) for e in store.last_switches(self.p, 5)],
                         [("pers", "kz", "manual"), ("kz", "pers", "hand-login")])

    def test_an_unknown_login_without_its_identity_asks_to_try_again(self):
        self.kc.items[LIVE] = {"claudeAiOauth": login(NEW, "new-1", ts(2027, 1, 20), sub="max")}
        self.assertEqual(self.fails("use", "pers"),
                         'the signed-in login belongs to an account this tool does not know; '
                         'try "acct use" again in a moment')


class PauseResumeLockTests(CliTestCase):
    def test_pause_resume(self):
        self.assertEqual(self.ok("pause", "pers"), "paused pers\n")
        self.assertEqual(store.account(self.settings(), "pers").paused, "manual")
        self.edit_state(lambda st: st.notified.update({"can-spend:pers": 5, "can-spend:kz": 6}))
        self.assertEqual(self.ok("resume", "pers"), "resumed pers\n")
        self.assertEqual(store.account(self.settings(), "pers").paused, "")
        self.assertEqual(self.state().notified, {"can-spend:kz": 6})
        self.assertIn("pers@example.com|pers|Max|", self.bar_conf_lines()[1])

    def test_resume_clears_any_reason(self):
        self.ok("resume", "pers")            # the fixture's pers is paused for paid usage
        self.assertEqual(store.account(self.settings(), "pers").paused, "")

    def test_pausing_the_account_in_use_is_allowed_and_said(self):
        self.assertEqual(self.ok("pause", "kz"),
                         'kz is paused but still in use; "acct use <other>" leaves it\n')
        self.assertEqual(store.account(self.settings(), "kz").paused, "manual")
        self.assertEqual(self.state().active, "kz")
        self.assertEqual(self.live_uuid(), KZ)

    def test_lock_unlock(self):
        self.assertEqual(self.ok("lock", "pers"), "now on pers\nlocked on pers\n")
        self.assertEqual((self.settings().lock, self.state().active, self.live_uuid()), ("pers", "pers", PERS))
        self.assertIn("🔒", self.bar_conf_lines()[1])
        self.assertEqual(self.ok("unlock"), "unlocked\n")
        self.assertIsNone(self.settings().lock)
        self.assertNotIn("🔒", self.bar_conf_lines()[1])

    def test_lock_the_account_in_use(self):
        self.assertFalse(self.state().hold_back)
        self.assertEqual(self.ok("lock", "kz"), "already on kz\nlocked on kz\n")
        self.assertEqual(self.settings().lock, "kz")
        self.assertTrue(self.state().hold_back)

    def test_lock_forgets_what_it_knew_about_the_account(self):
        self.edit_state(lambda st: st.out_until.update({"pers": NOW + 3000}))
        self.ok("lock", "pers")
        self.assertEqual(self.state().out_until, {})
        self.assertFalse((self.p.bar_dir / "acct" / "pers@example.com").exists())

    def test_lock_that_cannot_switch_sets_no_lock(self):
        del self.kc.items[LIVE]
        self.fails("lock", "pers")
        self.assertIsNone(self.settings().lock)

    def test_auto_on_off(self):
        self.assertEqual(self.ok("auto", "off"), "automatic switching is off\n")
        self.assertFalse(self.settings().auto)
        self.assertIn("auto off", self.bar_conf_lines()[-1])
        self.assertEqual(self.ok("auto", "on"), "automatic switching is on\n")
        self.assertTrue(self.settings().auto)
        self.assertEqual(self.fails("auto", "maybe"), "usage: acct auto on|off")
        self.assertEqual(self.fails("auto"), "usage: acct auto on|off")

    def test_auto_on_is_refused_while_the_storage_check_finds_a_problem(self):
        self.ok("auto", "off")
        self.write_claude_json({"numStartups": 7})
        self.assertEqual(self.fails("auto", "on"),
                         "automatic switching stays off: .claude.json has no oauthAccount.accountUuid")
        self.assertFalse(self.settings().auto)
        self.assertEqual(self.ok("auto", "off"), "automatic switching is off\n")   # off needs no check
        self.write_claude_json({"numStartups": 7, "oauthAccount": KZ_ID})
        self.assertEqual(self.ok("auto", "on"), "automatic switching is on\n")


class OrderRenameLabelTests(CliTestCase):
    def test_order_and_rename_and_label_update_bar_conf(self):
        self.assertEqual(self.ok("order", "pers", "kz"), "order: pers, kz\n")
        self.assertEqual(self.names(), ["pers", "kz"])
        self.assertEqual([l.split("|")[1] for l in self.bar_conf_lines()[:2]], ["pers", "kz"])
        self.assertEqual(self.ok("rename", "kz", "team"), "renamed kz to team\n")
        self.assertEqual(self.names(), ["pers", "team"])
        self.assertEqual(self.state().active, "team")
        self.assertTrue(self.bar_conf_lines()[1].startswith("kz@example.com|team|Team|"))
        self.assertEqual(self.ok("label", "team", "Work", "seat"), "label of team is now Work seat\n")
        self.assertEqual(store.account(self.settings(), "team").label, "Work seat")
        self.assertTrue(self.bar_conf_lines()[1].startswith("kz@example.com|team|Work seat|"))

    def test_order_must_name_every_account(self):
        self.assertEqual(self.fails("order", "kz"),
                         "order must name every account exactly once (missing: pers)")
        self.assertEqual(self.fails("order", "kz", "pers", "ghost"),
                         "order must name every account exactly once (unknown: ghost)")
        self.assertEqual(self.names(), ["kz", "pers"])
        self.assertEqual(self.fails("order"), "usage: acct order <name>...")

    def test_rename_to_a_bad_or_taken_name(self):
        self.assertIn("bad account name", self.fails("rename", "kz", "Bad Name"))
        self.assertIn("already taken", self.fails("rename", "kz", "pers"))
        self.assertEqual(self.names(), ["kz", "pers"])

    def test_label_needs_text_without_line_breaks(self):
        self.assertEqual(self.fails("label", "kz"), "usage: acct label <name> <text>...")
        self.assertIn("one line", self.fails("label", "kz", "two\nlines"))
        self.assertEqual(store.account(self.settings(), "kz").label, "Team")


# ------------------------------------------------------------------------------- add, login, remove

class AddTests(CliTestCase):
    def test_add_parks_and_appends_last(self):
        self.signed_in = (login(NEW, "new-1", ts(2027, 1, 20), sub="max"), NEW_ID)
        self.assertEqual(self.ok("add", "jo"), "added jo (Max) as last\n")
        self.assertEqual(self.names(), ["kz", "pers", "jo"])
        account = store.account(self.settings(), "jo")
        self.assertEqual((account.email, account.uuid, account.label), ("Jo.Doe+work@example.com", NEW, "Max"))
        self.assertEqual(self.parked(NEW)["claudeAiOauth"]["refreshToken"], SECRET + "refresh-new-1")
        self.assertEqual(self.parked(NEW)["oauthAccount"], NEW_ID)
        self.assertEqual(self.live_uuid(), KZ)                      # the live login is untouched
        self.assertTrue(self.bar_conf_lines()[2].startswith("Jo.Doe+work@example.com|jo|Max|"))

    def test_add_passes_options_and_the_claude_binary_to_the_sign_in(self):
        self.edit_settings(lambda s: setattr(s, "claude_bin", "/opt/claude"))
        self.signed_in = (login(NEW, "new-1", sub="max"), NEW_ID)
        self.ok("add", "jo", "--email", "jo@example.com", "--sso")
        self.assertEqual([(c["claude_bin"], c["email"], c["sso"]) for c in self.sign_in_calls],
                         [("/opt/claude", "jo@example.com", True)])
        self.ok("remove", "jo")
        self.ok("add", "--sso", "jo")                                  # options may come first
        self.assertEqual([(c["email"], c["sso"]) for c in self.sign_in_calls][1:], [(None, True)])

    def test_add_never_holds_the_lock_during_the_sign_in(self):
        self.signed_in = (login(NEW, "new-1", sub="max"), NEW_ID)
        self.ok("add", "jo")
        self.assertEqual([c["lock_free"] for c in self.sign_in_calls], [True])
        self.assertTrue(self.lock_is_free())

    def test_add_checks_the_name_before_the_sign_in(self):
        self.assertIn("bad account name", self.fails("add", "Bad Name"))
        self.assertIn("already taken", self.fails("add", "kz"))
        self.assertEqual(self.sign_in_calls, [])
        self.assertEqual(self.names(), ["kz", "pers"])

    def test_add_known_account_is_refused(self):
        before = copy.deepcopy(self.parked(KZ))
        self.signed_in = (login(KZ, "kz-2"), KZ_ID)
        error = self.fails("add", "again")
        self.assertIn('acct login kz', error)
        self.assertEqual(self.names(), ["kz", "pers"])
        self.assertEqual(self.parked(KZ), before)
        self.assertEqual(len(self.sign_in_calls), 1)

    def test_add_clears_a_stale_relogin_flag_of_that_name(self):
        self.edit_state(lambda st: st.relogin.append("jo"))
        self.signed_in = (login(NEW, "new-1", sub="max"), NEW_ID)
        self.ok("add", "jo")
        self.assertEqual(self.state().relogin, [])

    def test_a_failed_sign_in_is_one_line_and_changes_nothing(self):
        self.signed_in = SignInError("claude did not complete the sign-in; nothing was changed")
        self.assertEqual(self.fails("add", "jo"), "claude did not complete the sign-in; nothing was changed")
        self.assertEqual(self.names(), ["kz", "pers"])

    def test_an_interrupted_sign_in_is_one_line(self):
        self.signed_in = KeyboardInterrupt()
        self.assertEqual(self.fails("add", "jo"), "interrupted")

    def test_wrong_arguments(self):
        self.assertEqual(self.fails("add"), "usage: acct add <name> [--email ADDR] [--sso]")
        self.assertEqual(self.fails("add", "jo", "--email"), "usage: acct add <name> [--email ADDR] [--sso]")
        self.assertEqual(self.fails("add", "jo", "--bogus"), "usage: acct add <name> [--email ADDR] [--sso]")
        self.assertEqual(self.fails("add", "jo", "x"), "usage: acct add <name> [--email ADDR] [--sso]")
        self.assertEqual(self.sign_in_calls, [])


class LoginTests(CliTestCase):
    def setUp(self):
        super().setUp()
        self.edit_state(lambda st: (st.relogin.extend(["kz", "pers"]), st.notified.update({
            "relogin:kz:123": 1, "login7:kz:123": 2, "login2:kz:123": 3,
            "relogin:pers:456": 4, "locked-limit:kz:9": 5})))

    def test_login_wrong_account_is_refused(self):
        before = copy.deepcopy(self.kc.items)
        self.signed_in = (login(PERS, "pers-2", PERS_ENDS, sub="max"), PERS_ID)
        error = self.fails("login", "kz")
        self.assertIn("pers@example.com", error)
        self.assertIn("not kz", error)
        self.assertEqual(self.kc.items, before)
        self.assertEqual(self.state().relogin, ["kz", "pers"])

    def test_login_for_active_account_updates_live_item(self):
        self.signed_in = (login(KZ, "kz-2", ts(2027, 2, 1)), KZ_ID)
        self.assertEqual(self.ok("login", "kz"), "login of kz renewed\n")
        self.assertEqual(self.kc.items[LIVE]["claudeAiOauth"]["accessToken"], SECRET + "access-kz-2")
        self.assertEqual(self.kc.items[LIVE]["mcpOAuth"], MCP)             # only claudeAiOauth is replaced
        self.assertEqual(self.claude_json()["oauthAccount"], KZ_ID)
        self.assertEqual(self.parked(KZ)["claudeAiOauth"]["accessToken"], SECRET + "access-kz-2")
        st = self.state()
        self.assertEqual(st.relogin, ["pers"])
        self.assertEqual(st.notified, {"relogin:pers:456": 4, "locked-limit:kz:9": 5})
        self.assertEqual([(c["email"], c["sso"]) for c in self.sign_in_calls], [("kz@example.com", False)])
        self.assertTrue(self.sign_in_calls[0]["lock_free"])

    def test_login_for_an_account_that_is_not_in_use_does_not_touch_the_live_item(self):
        live_before = copy.deepcopy(self.kc.items[LIVE])
        claude_json_before = self.p.claude_json.read_text(encoding="utf-8")
        self.signed_in = (login(PERS, "pers-2", ts(2027, 2, 1), sub="max"), PERS_ID)
        self.assertEqual(self.ok("login", "pers"), "login of pers renewed\n")
        self.assertEqual(self.kc.items[LIVE], live_before)
        self.assertNotIn(LIVE, self.kc.writes)
        self.assertEqual(self.p.claude_json.read_text(encoding="utf-8"), claude_json_before)
        self.assertEqual(self.parked(PERS)["claudeAiOauth"]["accessToken"], SECRET + "access-pers-2")
        self.assertEqual(self.state().relogin, ["kz"])
        self.assertEqual(self.sleeps, [])

    def test_login_decides_by_the_live_login_not_by_a_stale_state(self):
        self.edit_state(lambda st: setattr(st, "active", "pers"))           # the watcher has not caught up
        self.signed_in = (login(KZ, "kz-2", ts(2027, 2, 1)), KZ_ID)         # but kz is what is signed in
        self.ok("login", "kz")
        self.assertEqual(self.kc.items[LIVE]["claudeAiOauth"]["accessToken"], SECRET + "access-kz-2")

    def test_a_failed_live_write_leaves_the_parked_login_alone(self):
        self.signed_in = (login(KZ, "kz-2", ts(2027, 2, 1)), KZ_ID)
        parked_before = copy.deepcopy(self.parked(KZ))
        self.kc.fail_next_write = True
        self.assertIn("could not be written", self.fails("login", "kz"))
        self.assertEqual(self.parked(KZ), parked_before)
        self.assertEqual(self.state().relogin, ["kz", "pers"])

    def test_a_failed_sign_in_changes_nothing(self):
        self.signed_in = SignInError("the sign-in produced no usable login; nothing was changed")
        self.assertEqual(self.fails("login", "kz"), "the sign-in produced no usable login; nothing was changed")
        self.assertEqual(self.state().relogin, ["kz", "pers"])

    def test_login_clears_a_failing_pause_of_that_account_only(self):
        self.edit_settings(lambda s: (setattr(s.accounts[0], "paused", "failing"),
                                      setattr(s.accounts[1], "paused", "failing")))
        self.signed_in = (login(PERS, "pers-2", ts(2027, 2, 1), sub="max"), PERS_ID)
        self.ok("login", "pers")
        self.assertEqual([a.paused for a in self.settings().accounts], ["failing", ""])

    def test_login_keeps_a_pause_for_another_reason(self):
        self.signed_in = (login(PERS, "pers-2", ts(2027, 2, 1), sub="max"), PERS_ID)
        self.ok("login", "pers")                     # the fixture's pers is paused for paid usage
        self.assertEqual(store.account(self.settings(), "pers").paused, "paid-usage")
        self.edit_settings(lambda s: setattr(s.accounts[1], "paused", "manual"))
        self.ok("login", "pers")
        self.assertEqual(store.account(self.settings(), "pers").paused, "manual")

    def test_login_passes_sso_to_the_sign_in(self):
        self.signed_in = (login(PERS, "pers-2", ts(2027, 2, 1), sub="max"), PERS_ID)
        self.ok("login", "pers", "--sso")
        self.ok("login", "--sso", "pers")
        self.ok("login", "pers")
        self.assertEqual([(c["email"], c["sso"]) for c in self.sign_in_calls],
                         [("pers@example.com", True), ("pers@example.com", True), ("pers@example.com", False)])

    def test_wrong_arguments(self):
        usage = "usage: acct login <name> [--sso]"
        self.assertEqual(self.fails("login"), usage)
        self.assertEqual(self.fails("login", "kz", "pers"), usage)
        self.assertEqual(self.fails("login", "kz", "--email", "x@example.com"), usage)    # only `add` takes it
        self.assertEqual(self.fails("login", "kz", "--bogus"), usage)
        self.assertEqual(self.fails("login", "--sso"), usage)
        self.assertEqual(self.sign_in_calls, [])


class RemoveTests(CliTestCase):
    def test_remove_refuses_active(self):
        self.assertEqual(self.fails("remove", "kz"), "kz is the account in use; switch to another one first")
        self.assertEqual(self.names(), ["kz", "pers"])
        self.assertIsNotNone(self.parked(KZ))

    def test_remove_refuses_the_account_signed_in_even_when_the_state_is_behind(self):
        self.edit_state(lambda st: setattr(st, "active", "pers"))
        self.assertEqual(self.fails("remove", "kz"), "kz is the account in use; switch to another one first")

    def test_remove_refuses_the_locked_account(self):
        self.edit_settings(lambda s: setattr(s, "lock", "pers"))
        self.assertEqual(self.fails("remove", "pers"), "pers is locked; unlock it first")
        self.assertIsNotNone(self.parked(PERS))

    def test_remove_cleans_the_state(self):
        self.edit_state(lambda st: (st.relogin.extend(["pers", "kz"]), st.out_until.update({"pers": 5, "kz": 6}),
                                    st.notified.update({
                                        "relogin:pers:1": 1, "login7:pers:1": 1, "login2:pers:1": 1,
                                        "locked-limit:pers:2": 1, "paid-usage:pers": 1, "can-spend:pers": 1,
                                        "retry-since:pers": 1, "retry-told:pers": 1,
                                        "relogin:kz:1": 1, "paid-usage:kz": 1, "cont:pers:77": 1})))
        self.assertEqual(self.ok("remove", "pers"), "removed pers\n")
        self.assertEqual(self.names(), ["kz"])
        self.assertIsNone(self.parked(PERS))
        self.assertIsNotNone(self.parked(KZ))
        st = self.state()
        self.assertEqual((st.relogin, st.out_until), (["kz"], {"kz": 6}))
        self.assertEqual(st.notified, {"relogin:kz:1": 1, "paid-usage:kz": 1, "cont:pers:77": 1})
        self.assertEqual([l.split("|")[1] for l in self.bar_conf_lines() if not l.startswith("@")], ["kz"])

    def test_a_failed_delete_removes_nothing(self):
        self.kc.fail_delete = True
        self.assertIn("deleting keychain service", self.fails("remove", "pers"))
        self.assertEqual(self.names(), ["kz", "pers"])


# ------------------------------------------------------------------------------- the table, errors

class TableTests(CliTestCase):
    def test_help_prints_the_command_table(self):
        for word in ("help", "-h", "--help"):
            out = self.ok(word)
            for name in ("status", "use", "pause", "resume", "lock", "unlock", "auto", "order", "rename",
                         "label", "add", "login", "remove", "usage", "watch", "tick", "install", "uninstall"):
                self.assertRegex(out, r"(?m)^  %s\b" % name)

    def test_unknown_name_exits_1_with_one_line(self):
        for argv in (("use", "nope"), ("pause", "nope"), ("resume", "nope"), ("lock", "nope"),
                     ("label", "nope", "x"), ("rename", "nope", "x"), ("login", "nope"), ("remove", "nope")):
            self.assertEqual(self.fails(*argv), "no account named nope", argv)
        self.assertEqual(self.sign_in_calls, [])
        self.assertEqual(self.names(), ["kz", "pers"])

    def test_unknown_name_with_odd_characters_stays_one_line(self):
        self.assertEqual(self.fails("use", "a\nb"), "no account named a b")

    def test_unknown_command(self):
        self.assertEqual(self.fails("frobnicate"), 'unknown command frobnicate; "acct help" lists the commands')

    def test_wrong_arguments(self):
        for argv, usage in ((("status", "x"), "status"), (("usage", "x"), "usage"), (("unlock", "x"), "unlock"),
                            (("pause",), "pause <name>"), (("resume", "a", "b"), "resume <name>"),
                            (("rename", "kz"), "rename <old> <new>"), (("watch", "x"), "watch"),
                            (("tick", "x"), "tick")):
            self.assertEqual(self.fails(*argv), "usage: acct " + usage, argv)

    def test_watch_runs_the_watcher_and_returns_0(self):
        with mock.patch.object(watcher, "run") as run:
            self.assertEqual(self.ok("watch"), "")
        args, kwargs = run.call_args
        self.assertEqual(args, (self.p,))
        self.assertIs(kwargs["keychain"], self.kc)
        self.assertIs(kwargs["cmux"], self.cmux)

    def test_tick_prints_the_lines_of_one_tick(self):
        with mock.patch.object(watcher, "tick", return_value=["first thing", "second thing"]) as tick:
            self.assertEqual(self.ok("tick"), "first thing\nsecond thing\n")
        args, kwargs = tick.call_args
        self.assertEqual(args, (self.p, self.kc, self.cmux, NOW))
        self.assertEqual(sorted(kwargs), ["clock", "sleep"])
        self.assertEqual(kwargs["sleep"], self.sleep)
        self.assertEqual(kwargs["clock"](), NOW)               # a swap is recorded when it ends

    def test_tick_does_not_take_the_lock_itself(self):
        with store.locked(self.p), mock.patch.object(watcher, "tick", return_value=[]):
            self.assertEqual(self.ok("tick"), "")


class ErrorTests(CliTestCase):
    def test_a_damaged_settings_file(self):
        (self.p.home / "settings.json").write_text("{not json", encoding="utf-8")
        for argv in (("status",), ("usage",), ("pause", "kz"), ("add", "jo")):
            error = self.fails(*argv)
            self.assertIn("settings.json is damaged", error)

    def test_a_damaged_state_file(self):
        (self.p.home / "state.json").write_text("[]", encoding="utf-8")
        self.assertIn("state.json is damaged", self.fails("status"))
        self.assertIn("state.json is damaged", self.fails("use", "pers"))

    def test_a_busy_store(self):
        with store.locked(self.p), mock.patch.object(cli, "LOCK_TIMEOUT", 0.05):
            self.assertEqual(self.fails("pause", "pers"), "another acct command or the watcher is busy; try again")
            self.assertEqual(self.fails("use", "pers"), "another acct command or the watcher is busy; try again")

    def test_status_does_not_wait_for_the_lock(self):
        with store.locked(self.p), mock.patch.object(cli, "LOCK_TIMEOUT", 0.05):
            self.assertEqual(self.ok("status"), STATUS)

    def test_a_swap_error_that_can_be_retried(self):
        with mock.patch.object(swap, "switch_to", side_effect=SwapError("the swap did not happen", retry=True)):
            self.assertEqual(self.fails("use", "pers"), "the swap did not happen; try again in a moment")

    def test_the_retry_hint_is_not_doubled(self):
        for message in ("the login is due; Try Again once it is renewed", "wait, TRY AGAIN later"):
            with mock.patch.object(swap, "switch_to", side_effect=SwapError(message, retry=True)):
                self.assertEqual(self.fails("use", "pers"), message)

    def test_a_swap_error_that_needs_attention(self):
        with mock.patch.object(swap, "switch_to", side_effect=SwapError("the swap did not happen", retry=False)):
            self.assertEqual(self.fails("use", "pers"), "the swap did not happen")

    def test_a_real_swap_error_with_retry(self):
        def fail(service, account):
            if (service, account) == (PARK_SERVICE, PERS):
                raise KeychainError("reading keychain service %r failed (simulated)" % service)
        self.kc.before_read = fail
        self.assertEqual(self.fails("use", "pers"), "the parked login of pers could not be read; try again later")
        self.assertEqual(self.state().active, "kz")

    def test_a_keychain_error(self):
        def fail(service, account):
            if service == LIVE_SERVICE:
                raise KeychainError("reading keychain service %r failed (simulated)" % service)
        self.kc.before_read = fail
        self.assertEqual(self.fails("use", "pers"),
                         "reading keychain service 'Claude Code-credentials' failed (simulated)")

    def test_an_unexpected_error_shows_its_type_only(self):
        with mock.patch.object(store, "load_settings", side_effect=RuntimeError(SECRET + "oops")):
            self.assertEqual(self.fails("status"), "unexpected error: RuntimeError")

    def test_an_os_error_shows_its_message(self):
        with mock.patch.object(store, "save_settings", side_effect=PermissionError(13, "Permission denied")):
            self.assertIn("Permission denied", self.fails("pause", "pers"))

    def test_nothing_is_saved_after_an_input_error(self):
        before = (self.p.home / "settings.json").read_text(encoding="utf-8")
        self.fails("rename", "kz", "pers")
        self.assertEqual((self.p.home / "settings.json").read_text(encoding="utf-8"), before)


class NoTokensTests(CliTestCase):
    def test_no_command_prints_a_token_value(self):
        self.signed_in = (login(NEW, "new-1", sub="max"), NEW_ID)
        commands = [("status",), ("usage",), (), ("help",), ("frobnicate",), ("use", "pers"), ("use", "kz"),
                    ("pause", "pers"), ("resume", "pers"), ("lock", "pers"), ("unlock",), ("auto", "off"),
                    ("auto", "on"), ("order", "pers", "kz"), ("rename", "kz", "team"), ("label", "team", "X"),
                    ("add", "jo"), ("login", "jo"), ("remove", "jo"), ("use", "nope")]
        for argv in commands:
            self.acct(*argv)                                   # run() checks out and err for SECRET
        with mock.patch.object(watcher, "tick", return_value=["a line"]):
            self.acct("tick")
        self.assertTrue(any(SECRET in json.dumps(v) for v in self.kc.items.values()))   # the tokens did exist

    def test_errors_from_the_keychain_do_not_print_values(self):
        self.signed_in = (login(NEW, "new-1", sub="max"), NEW_ID)
        self.kc.fail_next_write = True
        self.assertEqual(self.fails("add", "jo"), "writing keychain service 'cc-accounts' failed (simulated)")


# ------------------------------------------------------------------------------- sign_in

class FakeClaude:
    """Stands in for `claude auth login`: records the call and writes what a login leaves behind."""

    def __init__(self, kc, user):
        self.kc, self.user = kc, user
        self.returncode = 0
        self.item = {"claudeAiOauth": login(NEW, "new-1", ts(2027, 1, 20), sub="max"), "mcpOAuth": MCP}
        self.claude_json = {"oauthAccount": NEW_ID}      # a dict, a str (raw text) or None (no file)
        self.raises = None
        self.calls = []
        self.folder = None

    def __call__(self, argv, **kwargs):
        folder = kwargs["env"]["CLAUDE_CONFIG_DIR"]
        self.folder = folder
        self.calls.append({"argv": list(argv), "kwargs": kwargs, "mode": mode_of(folder)})
        if self.raises is not None:
            raise self.raises
        if self.item is not None:
            self.kc.items[(signin.service_for(folder), self.user)] = copy.deepcopy(self.item)
        if self.claude_json is not None:
            text = self.claude_json if isinstance(self.claude_json, str) else json.dumps(self.claude_json)
            Path(folder, ".claude.json").write_text(text, encoding="utf-8")
        return CompletedProcess(argv, self.returncode)


class SignInTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.p = Paths(home=self.tmp / "home", bar_dir=self.tmp / "bar", bar_conf=self.tmp / "bar.conf",
                       claude_json=self.tmp / "claude.json", claude_dir=self.tmp / "claude", user=USER)
        self.kc = Keychain()
        self.claude = FakeClaude(self.kc, USER)

    def sign_in(self, email=None, sso=False, claude_bin="claude"):
        return signin.sign_in(self.p, self.kc, claude_bin, email, sso, run=self.claude)

    def assertCleanedUp(self):
        self.assertEqual([e.name for e in self.p.home.iterdir() if e.name.startswith("signin-")], [])
        self.assertEqual(self.kc.items, {})

    def test_sign_in_returns_the_login_and_the_identity(self):
        the_login, the_identity = self.sign_in()
        self.assertEqual(the_login, self.claude.item["claudeAiOauth"])
        self.assertEqual(the_identity, NEW_ID)
        self.assertCleanedUp()

    def test_command_line_and_environment(self):
        self.sign_in()
        call = self.claude.calls[0]
        self.assertEqual(call["argv"], ["claude", "auth", "login", "--claudeai"])
        self.assertEqual(set(call["kwargs"]), {"env"})            # nothing captured: the terminal is attached
        self.assertEqual(call["kwargs"]["env"]["PATH"], os.environ["PATH"])
        self.sign_in(email="jo@example.com", sso=True, claude_bin="/opt/claude")
        self.assertEqual(self.claude.calls[1]["argv"],
                         ["/opt/claude", "auth", "login", "--claudeai", "--email", "jo@example.com", "--sso"])
        self.sign_in(sso=True)
        self.assertEqual(self.claude.calls[2]["argv"], ["claude", "auth", "login", "--claudeai", "--sso"])

    def test_the_folder_is_private_and_named_signin_plus_eight_hex(self):
        self.sign_in()
        folder = Path(self.claude.folder)
        self.assertEqual(folder.parent, self.p.home)
        self.assertRegex(folder.name, r"^signin-[0-9a-f]{8}$")
        self.assertEqual(self.claude.calls[0]["mode"], 0o700)
        self.sign_in()
        self.assertNotEqual(Path(self.claude.folder), folder)

    def test_the_temporary_item_is_filed_under_the_hash_of_the_folder_path_and_the_user(self):
        self.sign_in()
        folder = self.claude.folder
        expected = "Claude Code-credentials-" + hashlib.sha256(folder.encode("utf-8")).hexdigest()[:8]
        self.assertEqual(signin.service_for(folder), expected)
        self.assertEqual(self.claude.calls[0]["kwargs"]["env"]["CLAUDE_CONFIG_DIR"], folder)
        self.assertIn((expected, USER), self.kc.deletes)

    def test_service_name_uses_the_normalised_path(self):
        decomposed = unicodedata.normalize("NFD", "/tmp/café")
        composed = unicodedata.normalize("NFC", decomposed)
        self.assertNotEqual(decomposed, composed)
        self.assertEqual(signin.service_for(decomposed), signin.service_for(composed))
        self.assertEqual(signin.service_for(composed),
                         "Claude Code-credentials-" + hashlib.sha256(composed.encode("utf-8")).hexdigest()[:8])

    def test_signin_cleans_up_on_failure(self):
        self.claude.returncode = 1                                   # the login wrote an item, then failed
        with self.assertRaises(SignInError) as caught:
            self.sign_in()
        self.assertEqual(str(caught.exception), "claude did not complete the sign-in; nothing was changed")
        self.assertCleanedUp()
        self.assertTrue(Path(self.claude.folder).parent.exists())

    def test_every_failure_is_one_fixed_line_and_cleans_up(self):
        good = login(NEW, "new-1", sub="max")
        cases = {
            "no item": dict(item=None),
            "no claudeAiOauth": dict(item={"mcpOAuth": MCP}),
            "no refresh token": dict(item={"claudeAiOauth": dict(good, refreshToken="")}),
            "no account uuid": dict(item={"claudeAiOauth": {k: v for k, v in good.items() if k != "accountUuid"}}),
            "login is not a dict": dict(item={"claudeAiOauth": SECRET}),
            "no .claude.json": dict(claude_json=None),
            "damaged .claude.json": dict(claude_json="{" + SECRET),
            ".claude.json is not an object": dict(claude_json="[1]"),
            "no oauthAccount": dict(claude_json={"numStartups": 1}),
            "identity of another account": dict(claude_json={"oauthAccount": PERS_ID}),
            "identity without a uuid": dict(claude_json={"oauthAccount": {"emailAddress": "x@example.com"}}),
        }
        for label, change in cases.items():
            with self.subTest(label):
                self.claude = FakeClaude(self.kc, USER)
                for key, value in change.items():
                    setattr(self.claude, key, value)
                with self.assertRaises(SignInError) as caught:
                    self.sign_in()
                message = str(caught.exception)
                self.assertTrue(message and "\n" not in message and SECRET not in message, message)
                self.assertTrue(message.endswith("nothing was changed"), message)
                self.assertCleanedUp()

    def test_claude_that_cannot_start(self):
        self.claude.raises = FileNotFoundError(2, "No such file", "claude")
        with self.assertRaises(SignInError) as caught:
            self.sign_in()
        self.assertEqual(str(caught.exception), "could not start claude; nothing was changed")
        self.assertCleanedUp()

    def test_an_interrupt_cleans_up_and_goes_on(self):
        self.claude.raises = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.sign_in()
        self.assertCleanedUp()

    def test_a_keychain_that_cannot_be_read_cleans_up_and_goes_on(self):
        self.kc.before_read = unreadable
        with self.assertRaises(KeychainError):
            self.sign_in()
        self.kc.before_read = None
        self.assertEqual([e.name for e in self.p.home.iterdir() if e.name.startswith("signin-")], [])

    def test_a_temporary_item_that_cannot_be_deleted_is_an_error_not_a_second_copy(self):
        self.kc.fail_delete = True
        with self.assertRaises(SignInError) as caught:
            self.sign_in()
        self.assertIn("could not be removed", str(caught.exception))
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertEqual([e.name for e in self.p.home.iterdir() if e.name.startswith("signin-")], [])

    def leftover(self, name, age):
        """A `signin-*` folder a crashed sign-in left `age` seconds ago, with its temporary item."""
        folder = self.p.home / name
        folder.mkdir(parents=True, mode=0o700)
        (folder / ".claude.json").write_text("{}", encoding="utf-8")
        os.utime(str(folder), (NOW - age, NOW - age))
        service = signin.service_for(str(folder))
        self.kc.items[(service, USER)] = {"claudeAiOauth": login(NEW, "left-" + name, sub="max")}
        return folder, (service, USER)

    def test_sign_in_first_removes_leftovers_older_than_an_hour_with_their_items(self):
        old, old_item = self.leftover("signin-0000aaaa", 3601)
        fresh, fresh_item = self.leftover("signin-0000bbbb", 3599)
        other = self.p.home / "keep-me"
        other.mkdir()
        os.utime(str(other), (NOW - 99999, NOW - 99999))
        signin.sign_in(self.p, self.kc, "claude", None, False, run=self.claude, clock=lambda: NOW)
        self.assertFalse(old.exists())
        self.assertNotIn(old_item, self.kc.items)
        self.assertIn(old_item, self.kc.deletes)
        self.assertTrue(fresh.exists())                 # maybe another sign-in that is still running
        self.assertIn(fresh_item, self.kc.items)
        self.assertTrue(other.exists())
        self.assertLess(self.kc.deletes.index(old_item), len(self.kc.deletes) - 1)   # before its own clean-up
        self.assertNotIn(LIVE, self.kc.deletes)

    def test_a_leftover_that_cannot_be_removed_does_not_stop_the_sign_in(self):
        old, old_item = self.leftover("signin-0000aaaa", 7200)
        original = self.kc.delete

        def delete(service, account):
            if (service, account) == old_item:
                self.kc.deletes.append((service, account))
                raise KeychainError("deleting keychain service %r failed (simulated)" % service)
            original(service, account)
        self.kc.delete = delete
        the_login, _ = signin.sign_in(self.p, self.kc, "claude", None, False, run=self.claude, clock=lambda: NOW)
        self.assertEqual(the_login["accountUuid"], NEW)
        self.assertIn(old_item, self.kc.items)
        self.assertTrue(old.exists())                    # its folder names the item: tried again next time

    def test_a_failed_delete_does_not_hide_the_first_failure(self):
        self.kc.fail_delete = True
        self.claude.returncode = 1
        with self.assertRaises(SignInError) as caught:
            self.sign_in()
        self.assertEqual(str(caught.exception), "claude did not complete the sign-in; nothing was changed")


if __name__ == "__main__":
    unittest.main()
