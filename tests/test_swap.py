import copy
import json
import os
import shutil
import stat
import tempfile
import traceback
import unittest
from pathlib import Path
from unittest import mock

from ccaccounts import store, swap
from ccaccounts.keychain import FakeKeychain, KeychainError
from ccaccounts.paths import LIVE_SERVICE, PARK_SERVICE, Paths
from ccaccounts.store import Account, Settings, State
from ccaccounts.swap import SwapError

NOW = 1796830000
USER = "tester"
SECRET = "tok-secret-"   # every token value below contains this; it must never leave the keychain
KZ, PERS, NEW = "uuid-kz-0001", "uuid-pers-0002", "uuid-new-0003"
LIVE = (LIVE_SERVICE, USER)
PARKED_AT = r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$"


def login(uuid, tag, expires_in=8 * 3600, sub="team"):
    return {
        "accessToken": SECRET + "access-" + tag,
        "refreshToken": SECRET + "refresh-" + tag,
        "expiresAt": (NOW + expires_in) * 1000,
        "refreshTokenExpiresAt": (NOW + 30 * 86400) * 1000,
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


def failure_text(error):
    """Everything an exception could show: message, repr and the formatted chain."""
    return "".join(traceback.format_exception(type(error), error, error.__traceback__)) + repr(error)


class Keychain(FakeKeychain):
    """FakeKeychain with hooks. `before_read(service, account, n)` and `before_write(service, account, n)`
    may raise; `after_write(service, account, n)` runs after a successful write. `n` counts the calls
    for that item from 1 (a write's read-back counts as a read). Every call is kept in `calls`."""

    def __init__(self):
        super().__init__()
        self.calls = []
        self.before_read = self.before_write = self.after_write = None
        self._counts = {}

    def _count(self, op, service, account):
        key = (op, service, account)
        self._counts[key] = self._counts.get(key, 0) + 1
        self.calls.append(key)
        return self._counts[key]

    def read(self, service, account):
        n = self._count("read", service, account)
        if self.before_read:
            self.before_read(service, account, n)
        return super().read(service, account)

    def write(self, service, account, obj):
        n = self._count("write", service, account)
        if self.before_write:
            self.before_write(service, account, n)
        super().write(service, account, obj)
        if self.after_write:
            self.after_write(service, account, n)

    def writes(self):
        return [(service, account) for op, service, account in self.calls if op == "write"]


def simulated_failure(service):
    return KeychainError("reading keychain service %r failed (simulated)" % service)


class SwapTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        env = {
            "HOME": str(self.tmp / "h"),
            "USER": USER,
            "CC_ACCOUNTS_HOME": str(self.tmp / "home"),
            "STATUSLINE_STATE_DIR": str(self.tmp / "bar"),
            "STATUSLINE_ACCOUNTS_CONF": str(self.tmp / "bar" / "accounts.conf"),
            "CC_ACCOUNTS_CLAUDE_JSON": str(self.tmp / "cj" / "claude.json"),
            "CC_ACCOUNTS_CLAUDE_DIR": str(self.tmp / "claude"),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.p = Paths.from_env()
        self.addCleanup(lambda: os.chmod(self.p.claude_json.parent, 0o755) if self.p.claude_json.parent.exists() else None)
        self.reset()

    def reset(self):
        """A fresh world: kz signed in, kz and pers parked, nothing on disk but .claude.json."""
        for entry in self.tmp.iterdir():
            os.chmod(entry, 0o755)
            shutil.rmtree(entry)
        self.p.claude_dir.mkdir(parents=True)
        self.p.claude_json.parent.mkdir(parents=True)
        self.kz_login = login(KZ, "kz-1")
        self.pers_login = login(PERS, "pers-1", sub="max")
        self.kc = Keychain()
        self.kc.items[(PARK_SERVICE, KZ)] = {
            "claudeAiOauth": self.kz_login, "oauthAccount": KZ_ID, "parkedAt": "2026-12-01 10:00:00"}
        self.kc.items[(PARK_SERVICE, PERS)] = {
            "claudeAiOauth": self.pers_login, "oauthAccount": PERS_ID, "parkedAt": "2026-12-01 10:00:00"}
        self.kc.items[LIVE] = {"claudeAiOauth": self.kz_login, "mcpOAuth": MCP}
        self.s = Settings(accounts=[
            Account("kz", "kz@example.com", KZ, "Team"),
            Account("pers", "pers@example.com", PERS, "Max"),
        ])
        self.st = State(active="kz")
        self.claude_json_data = {"numStartups": 7, "oauthAccount": KZ_ID, "userID": "user-1",
                                 "projects": {"/work": {"allowedTools": []}}}
        for key in swap.ACCOUNT_BOUND_CACHES:
            self.claude_json_data[key] = {"cached": key}
        self.write_claude_json(self.claude_json_data)
        os.chmod(self.p.claude_json, 0o644)
        self.sleeps = []
        self.sleep_hook = None

    # --- helpers -------------------------------------------------------------------------

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        if self.sleep_hook:
            self.sleep_hook(seconds)

    def switch(self, name="pers", reason="manual", **kwargs):
        return swap.switch_to(self.p, self.kc, self.s, self.st, name, reason, NOW, sleep=self.sleep, **kwargs)

    def failed_switch(self, name="pers", reason="manual", **kwargs):
        with self.assertRaises(SwapError) as caught:
            self.switch(name, reason, **kwargs)
        return caught.exception

    def write_claude_json(self, data):
        self.p.claude_json.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def claude_json(self):
        return json.loads(self.p.claude_json.read_text(encoding="utf-8"))

    def live(self):
        return self.kc.items.get(LIVE)

    def parked(self, uuid):
        return self.kc.items.get((PARK_SERVICE, uuid))

    def assertSame(self, actual, expected, what):
        """Equality without printing the values (they hold token strings)."""
        self.assertTrue(actual == expected, what)

    def snapshot(self):
        return (copy.deepcopy(self.kc.items), self.p.claude_json.read_bytes()
                if self.p.claude_json.exists() else None, copy.deepcopy(self.st), copy.deepcopy(self.s))

    def assertUnchanged(self, before):
        items, claude_json, st, s = before
        self.assertSame(self.kc.items, items, "keychain items changed")
        now_json = self.p.claude_json.read_bytes() if self.p.claude_json.exists() else None
        self.assertTrue(now_json == claude_json, ".claude.json changed")
        self.assertEqual(self.st, st)
        self.assertEqual(self.s, s)
        self.assertFalse((self.p.home / store.SWITCH_LOG_FILE).exists(), "a switch was logged")

    def assertNoKeychainWrites(self):
        self.assertEqual(self.kc.writes(), [])


# ------------------------------------------------------------------------------- switch_to

class SwitchTests(SwapTestCase):
    def test_switch_replaces_only_the_login(self):
        self.kc.items[LIVE]["otherKey"] = {"kept": True}
        entry = self.switch()
        live = self.live()
        self.assertSame(live["claudeAiOauth"], self.pers_login, "the live login is not pers's")
        self.assertSame(live["mcpOAuth"], MCP, "mcpOAuth changed")
        self.assertEqual(live["otherKey"], {"kept": True})
        self.assertEqual(sorted(live), ["claudeAiOauth", "mcpOAuth", "otherKey"])
        self.assertEqual(entry["to"], "pers")
        self.assertEqual(self.st.active, "pers")

    def test_switch_parks_the_renewed_live_login_first(self):
        renewed = login(KZ, "kz-2")
        self.kc.items[LIVE]["claudeAiOauth"] = renewed
        self.kc.items[(PARK_SERVICE, KZ)]["oauthAccount"] = dict(KZ_ID, organizationName="Old name")
        self.switch()
        parked = self.parked(KZ)
        self.assertSame(parked["claudeAiOauth"], renewed, "parked kz does not hold the renewed login")
        self.assertEqual(parked["oauthAccount"], KZ_ID)   # the matching identity from .claude.json
        self.assertRegex(parked["parkedAt"], PARKED_AT)
        self.assertNotEqual(parked["parkedAt"], "2026-12-01 10:00:00")
        self.assertEqual(sorted(parked), ["claudeAiOauth", "oauthAccount", "parkedAt"])
        self.assertEqual(self.kc.writes(), [(PARK_SERVICE, KZ), LIVE])   # parked before the live write

    def test_live_identity_of_another_account_is_not_parked(self):
        old = dict(KZ_ID, organizationName="Old name")
        self.kc.items[(PARK_SERVICE, KZ)]["oauthAccount"] = old
        self.write_claude_json(dict(self.claude_json_data, oauthAccount=NEW_ID))
        self.switch()
        self.assertEqual(self.parked(KZ)["oauthAccount"], old)
        self.assertSame(self.parked(KZ)["claudeAiOauth"], self.kz_login, "parked kz login wrong")

    def test_switch_writes_identity_and_drops_caches(self):
        self.switch()
        data = self.claude_json()
        self.assertEqual(data["oauthAccount"], PERS_ID)
        for key in swap.ACCOUNT_BOUND_CACHES:
            self.assertNotIn(key, data)
        self.assertIn("cachedExtraUsageDisabledReason", swap.ACCOUNT_BOUND_CACHES)
        self.assertEqual((data["numStartups"], data["userID"], data["projects"]),
                         (7, "user-1", {"/work": {"allowedTools": []}}))
        self.assertEqual(mode_of(self.p.claude_json), 0o644)
        self.assertEqual(os.listdir(self.p.claude_json.parent), ["claude.json"])   # no temp file left
        backups = self.p.home / "backups"
        self.assertEqual(mode_of(backups), 0o700)
        backup = backups / ("claude.json.%d" % NOW)
        self.assertEqual(mode_of(backup), 0o600)
        self.assertEqual(json.loads(backup.read_text(encoding="utf-8")), self.claude_json_data)
        self.assertEqual(self.sleeps, [2])

    def test_identity_rewritten_by_session_is_reapplied(self):
        def session_puts_old_identity_back(seconds):
            if seconds == 2 and self.sleeps.count(2) == 1:
                self.write_claude_json(dict(self.claude_json(), oauthAccount=KZ_ID))
        self.sleep_hook = session_puts_old_identity_back
        entry = self.switch()
        self.assertEqual(self.claude_json()["oauthAccount"], PERS_ID)
        self.assertEqual(self.sleeps, [2, 2])
        self.assertSame(self.live()["claudeAiOauth"], self.pers_login, "the live login is not pers's")
        self.assertEqual((entry["to"], self.st.active), ("pers", "pers"))

    def test_claude_json_holding_a_lone_surrogate_is_rewritten_as_it_was(self):
        self.write_claude_json(dict(self.claude_json_data, note="\ud800 half a pair"))
        self.assertIn("\\ud800", self.p.claude_json.read_text(encoding="utf-8"))
        self.switch()
        data = self.claude_json()
        self.assertEqual(data["oauthAccount"], PERS_ID)
        self.assertEqual(data["note"], "\ud800 half a pair")
        self.assertEqual(self.st.active, "pers")

    def test_claude_json_lock_is_waited_for_then_ignored(self):
        Path(str(self.p.claude_json) + ".lock").mkdir()
        self.switch()
        self.assertEqual(self.sleeps, [0.1] * 30 + [2])
        self.assertEqual(self.claude_json()["oauthAccount"], PERS_ID)

    def test_same_account_is_a_noop(self):
        renewed = login(KZ, "kz-2")
        self.kc.items[LIVE]["claudeAiOauth"] = renewed
        self.st.active, self.st.hold_back, self.st.last_auto_switch_at = "pers", False, 5
        self.st.notified = {"all-out": 9}
        json_before = self.p.claude_json.read_bytes()
        result = self.switch("kz", reason="early-5h")
        self.assertEqual(result, {"noop": True, "at": NOW, "to": "kz"})
        self.assertSame(self.live(), {"claudeAiOauth": renewed, "mcpOAuth": MCP}, "the live item changed")
        self.assertSame(self.parked(KZ)["claudeAiOauth"], renewed, "the parked copy was not refreshed")
        self.assertEqual(self.parked(KZ)["oauthAccount"], KZ_ID)
        self.assertEqual(self.kc.writes(), [(PARK_SERVICE, KZ)])
        self.assertEqual((self.st.active, self.st.hold_back, self.st.last_auto_switch_at), ("kz", False, 5))
        self.assertEqual(self.st.notified, {"all-out": 9})
        self.assertIsNone(self.st.last_switch)
        self.assertTrue(self.p.claude_json.read_bytes() == json_before)
        self.assertFalse((self.p.home / store.SWITCH_LOG_FILE).exists())

    def test_missing_parked_login_fails_before_any_write(self):
        without_refresh = dict(self.pers_login)
        del without_refresh["refreshToken"]
        cases = {
            "missing": None,
            "no refreshToken": {"claudeAiOauth": without_refresh, "oauthAccount": PERS_ID},
            "no claudeAiOauth": {"oauthAccount": PERS_ID},
            "login of another account": {"claudeAiOauth": login(NEW, "x"), "oauthAccount": NEW_ID},
        }
        for label, item in cases.items():
            with self.subTest(label):
                self.reset()
                if item is None:
                    del self.kc.items[(PARK_SERVICE, PERS)]
                else:
                    self.kc.items[(PARK_SERVICE, PERS)] = item
                before = self.snapshot()
                error = self.failed_switch()
                self.assertFalse(error.retry)
                self.assertIn("pers", str(error))
                self.assertUnchanged(before)
                self.assertNoKeychainWrites()

    def test_parked_login_without_matching_identity_is_refused(self):
        for label, ident in (("none", None), ("other account", KZ_ID), ("not an object", "pers")):
            with self.subTest(label):
                self.reset()
                item = self.kc.items[(PARK_SERVICE, PERS)]
                if ident is None:
                    del item["oauthAccount"]
                else:
                    item["oauthAccount"] = ident
                before = self.snapshot()
                error = self.failed_switch()
                self.assertFalse(error.retry)
                self.assertIn("identity", str(error))
                self.assertUnchanged(before)
                self.assertNoKeychainWrites()

    def test_unknown_account_name_raises(self):
        with self.assertRaises(store.UnknownAccount):
            self.switch("nobody")
        self.assertNoKeychainWrites()

    def test_renewal_lock_present_gives_retry(self):
        (self.p.claude_dir / ".oauth_refresh.lock").mkdir()
        before = self.snapshot()
        error = self.failed_switch()
        self.assertTrue(error.retry)
        self.assertEqual(self.sleeps, [0.5] * 40)
        self.assertUnchanged(before)
        self.assertNoKeychainWrites()

    def test_renewal_lock_that_goes_away_is_waited_for(self):
        lock = self.p.claude_dir / ".oauth_refresh.lock"
        lock.write_text("")

        def renewal_ends(seconds):
            if seconds == 0.5 and self.sleeps.count(0.5) == 3:
                lock.unlink()
        self.sleep_hook = renewal_ends
        self.switch()
        self.assertEqual(self.sleeps, [0.5, 0.5, 0.5, 2])
        self.assertSame(self.live()["claudeAiOauth"], self.pers_login, "the live login is not pers's")

    def test_token_about_to_expire_gives_retry_unless_at_wall(self):
        due = login(KZ, "kz-2", expires_in=599)
        self.kc.items[LIVE]["claudeAiOauth"] = due
        before = self.snapshot()
        error = self.failed_switch(reason="early-5h")
        self.assertTrue(error.retry)
        self.assertUnchanged(before)
        self.assertNoKeychainWrites()

        self.switch(reason="wall", at_wall=True)
        self.assertSame(self.parked(KZ)["claudeAiOauth"], due, "the due login was not parked")
        self.assertSame(self.live()["claudeAiOauth"], self.pers_login, "the live login is not pers's")

    def test_token_exactly_ten_minutes_away_is_not_due(self):
        self.kc.items[LIVE]["claudeAiOauth"] = login(KZ, "kz-2", expires_in=600)
        self.switch(reason="early-5h")
        self.assertEqual(self.st.active, "pers")

    def test_token_ending_in_five_minutes_gives_retry(self):
        self.kc.items[LIVE]["claudeAiOauth"] = login(KZ, "kz-2", expires_in=300)
        before = self.snapshot()
        error = self.failed_switch(reason="early-5h")
        self.assertTrue(error.retry)
        self.assertIn("due for renewal", str(error))
        self.assertUnchanged(before)

    def test_token_that_already_ended_is_parked_and_swapped_when_nobody_renews_it(self):
        ended = login(KZ, "kz-2", expires_in=-3600)       # an idle session renews only when it is used
        self.kc.items[LIVE]["claudeAiOauth"] = ended
        self.switch(reason="early-5h")
        self.assertSame(self.parked(KZ)["claudeAiOauth"], ended, "the ended login was not parked")
        self.assertSame(self.live()["claudeAiOauth"], self.pers_login, "the live login is not pers's")
        self.assertEqual(self.st.active, "pers")

    def test_token_that_already_ended_while_the_renewal_lock_was_seen_gives_retry(self):
        self.kc.items[LIVE]["claudeAiOauth"] = login(KZ, "kz-2", expires_in=-3600)
        lock = self.p.claude_dir / swap.REFRESH_LOCK
        lock.write_text("")

        def renewal_ends(seconds):
            if seconds == 0.5 and self.sleeps.count(0.5) == 2:
                lock.unlink()
        self.sleep_hook = renewal_ends
        before = self.snapshot()
        error = self.failed_switch(reason="early-5h")
        self.assertTrue(error.retry)
        self.assertIn("due for renewal", str(error))
        self.assertUnchanged(before)

    def test_token_that_already_ended_with_the_renewal_lock_held_gives_the_renewing_retry(self):
        self.kc.items[LIVE]["claudeAiOauth"] = login(KZ, "kz-2", expires_in=-3600)
        (self.p.claude_dir / swap.REFRESH_LOCK).write_text("")
        before = self.snapshot()
        error = self.failed_switch(reason="early-5h")
        self.assertTrue(error.retry)
        self.assertEqual(str(error), "Claude Code is renewing its login; try again later")
        self.assertUnchanged(before)

    def test_renewal_lock_that_appears_after_parking_backs_out_before_the_live_write(self):
        lock = self.p.claude_dir / swap.REFRESH_LOCK

        def renewal_starts(service, account, n):
            if (service, account, n) == (LIVE_SERVICE, USER, 2):      # step 8: the read after the park
                lock.write_text("")
        self.kc.before_read = renewal_starts
        json_before = self.p.claude_json.read_bytes()
        st_before = copy.deepcopy(self.st)
        error = self.failed_switch()
        self.assertTrue(error.retry)
        self.assertEqual(str(error), "Claude Code is renewing its login; try again later")
        self.assertEqual(self.kc.writes(), [(PARK_SERVICE, KZ)])        # the park, nothing else
        self.assertSame(self.live(), {"claudeAiOauth": self.kz_login, "mcpOAuth": MCP}, "live changed")
        self.assertTrue(self.p.claude_json.read_bytes() == json_before)
        self.assertEqual(self.st, st_before)
        self.assertFalse((self.p.home / store.SWITCH_LOG_FILE).exists())

    def test_live_login_changing_under_us_restarts(self):
        renewed = login(KZ, "kz-2")

        def renewal_while_parking(service, account, n):
            if (service, account, n) == (PARK_SERVICE, KZ, 1):
                self.kc.items[LIVE]["claudeAiOauth"] = renewed
        self.kc.after_write = renewal_while_parking
        self.switch()
        self.assertSame(self.parked(KZ)["claudeAiOauth"], renewed, "parked kz misses the renewal")
        self.assertSame(self.live()["claudeAiOauth"], self.pers_login, "the live login is not pers's")
        self.assertSame(self.live()["mcpOAuth"], MCP, "mcpOAuth changed")
        self.assertEqual(self.kc.writes(), [(PARK_SERVICE, KZ), (PARK_SERVICE, KZ), LIVE])

    def test_live_login_that_keeps_changing_gives_retry(self):
        def renewal_every_time(service, account, n):
            if (service, account) == (PARK_SERVICE, KZ):
                self.kc.items[LIVE]["claudeAiOauth"] = login(KZ, "kz-%d" % (n + 1))
        self.kc.after_write = renewal_every_time
        json_before = self.p.claude_json.read_bytes()
        st_before = copy.deepcopy(self.st)
        error = self.failed_switch()
        self.assertTrue(error.retry)
        self.assertEqual(self.kc.writes(), [(PARK_SERVICE, KZ)] * 3)
        self.assertSame(self.live()["claudeAiOauth"], login(KZ, "kz-4"), "the live login was touched")
        self.assertTrue(self.p.claude_json.read_bytes() == json_before)
        self.assertEqual(self.st, st_before)

    def test_write_failure_restores_previous_login(self):
        def fail_the_live_write(service, account, n):
            if (service, account) == (PARK_SERVICE, KZ):
                self.kc.fail_next_write = True
        self.kc.after_write = fail_the_live_write
        json_before = self.p.claude_json.read_bytes()
        st_before = copy.deepcopy(self.st)
        error = self.failed_switch()
        self.assertFalse(error.retry)
        self.assertIn("previous login", str(error))
        self.assertSame(self.live(), {"claudeAiOauth": self.kz_login, "mcpOAuth": MCP}, "live not restored")
        self.assertEqual(self.kc.writes(), [(PARK_SERVICE, KZ), LIVE, LIVE])   # failed write, then restore
        self.assertTrue(self.p.claude_json.read_bytes() == json_before)
        self.assertFalse((self.p.home / "backups").exists())
        self.assertEqual(self.st, st_before)
        self.assertFalse((self.p.home / store.SWITCH_LOG_FILE).exists())

    def test_corrupted_live_write_restores_previous_login(self):
        def corrupt_the_live_write(service, account, n):
            if (service, account) == (PARK_SERVICE, KZ):
                self.kc.corrupt_next_write = True
        self.kc.after_write = corrupt_the_live_write
        error = self.failed_switch()
        self.assertFalse(error.retry)
        self.assertSame(self.live()["claudeAiOauth"], self.kz_login, "live login not restored")
        self.assertSame(self.live()["mcpOAuth"], MCP, "mcpOAuth changed")
        self.assertEqual(self.claude_json()["oauthAccount"], KZ_ID)

    def test_identity_failure_restores_login_and_identity(self):
        def session_always_puts_a_third_identity_in(seconds):
            if seconds == 2:   # neither the old nor the new one: only the restore can bring KZ_ID back
                self.write_claude_json(dict(self.claude_json(), oauthAccount=NEW_ID, numStartups=8))
        self.sleep_hook = session_always_puts_a_third_identity_in
        st_before = copy.deepcopy(self.st)
        error = self.failed_switch()
        self.assertFalse(error.retry)
        self.assertIn("identity", str(error))
        self.assertEqual(self.sleeps, [2, 2, 2])
        self.assertSame(self.live(), {"claudeAiOauth": self.kz_login, "mcpOAuth": MCP}, "live not restored")
        data = self.claude_json()
        self.assertEqual(data["oauthAccount"], KZ_ID)
        self.assertEqual(data["numStartups"], 8)   # the rest of the file is not rolled back to the backup
        self.assertEqual(self.st, st_before)
        self.assertFalse((self.p.home / store.SWITCH_LOG_FILE).exists())

    def test_a_login_renewed_during_a_failed_identity_write_is_parked_before_the_restore(self):
        renewed = login(PERS, "pers-renewed")

        def busy_session(seconds):
            # The new login's first request renews it (both tokens change) and the session keeps
            # writing its own identity back, so the swap is undone.
            if seconds == swap.IDENTITY_SETTLE:
                if self.sleeps.count(swap.IDENTITY_SETTLE) == 1:
                    self.kc.items[LIVE]["claudeAiOauth"] = renewed
                self.write_claude_json(dict(self.claude_json(), oauthAccount=KZ_ID))
        self.sleep_hook = busy_session
        error = self.failed_switch(reason="wall", at_wall=True)
        self.assertFalse(error.retry)
        self.assertNotIn("could not be parked", str(error))
        self.assertSame(self.parked(PERS)["claudeAiOauth"], renewed, "the renewed pers login was lost")
        self.assertEqual(self.parked(PERS)["oauthAccount"], PERS_ID)
        self.assertSame(self.live(), {"claudeAiOauth": self.kz_login, "mcpOAuth": MCP}, "live not restored")
        self.assertEqual(self.claude_json()["oauthAccount"], KZ_ID)

    def test_a_renewed_login_that_cannot_be_parked_is_said_and_the_restore_still_happens(self):
        renewed = login(PERS, "pers-renewed")

        def busy_session(seconds):
            if seconds == swap.IDENTITY_SETTLE:
                if self.sleeps.count(swap.IDENTITY_SETTLE) == 1:
                    self.kc.items[LIVE]["claudeAiOauth"] = renewed
                self.write_claude_json(dict(self.claude_json(), oauthAccount=KZ_ID))

        def parking_pers_fails(service, account, n):
            if (service, account) == (PARK_SERVICE, PERS):
                raise KeychainError("writing keychain service %r failed (simulated)" % service)
        self.sleep_hook = busy_session
        self.kc.before_write = parking_pers_fails
        error = self.failed_switch(reason="wall", at_wall=True)
        self.assertFalse(error.retry)
        self.assertIn("previous login and identity are back in place", str(error))
        self.assertIn("could not be parked", str(error))
        self.assertNotIn(SECRET, failure_text(error))
        self.assertSame(self.live(), {"claudeAiOauth": self.kz_login, "mcpOAuth": MCP}, "live not restored")

    def test_restore_parks_nothing_when_the_live_login_is_the_one_written(self):
        self.sleep_hook = lambda seconds: self.write_claude_json(dict(self.claude_json(), oauthAccount=KZ_ID))
        self.failed_switch()
        self.assertEqual(self.kc.writes(), [(PARK_SERVICE, KZ), LIVE, LIVE])

    # --- the restore finds a login Claude Code renewed meanwhile (both tokens change: older copies are dead)

    def live_write_fails_after(self, renewed, kz_park_fails=False):
        """Step 9 fails, and by then a session has put `renewed` into the live item. With
        `kz_park_fails`, every write of kz's parked item after the first (step 7) fails too."""
        def hook(service, account, n):
            if (service, account, n) == (LIVE_SERVICE, USER, 1):
                self.kc.items[LIVE]["claudeAiOauth"] = renewed
                raise KeychainError("writing keychain service %r failed (simulated)" % service)
            if kz_park_fails and (service, account) == (PARK_SERVICE, KZ) and n > 1:
                raise KeychainError("writing keychain service %r failed (simulated)" % service)
        self.kc.before_write = hook

    def test_a_renewed_login_of_the_account_left_stays_live_and_is_parked_when_the_live_write_fails(self):
        renewed = login(KZ, "kz-renewed")
        self.live_write_fails_after(renewed)
        json_before = self.p.claude_json.read_bytes()
        st_before = copy.deepcopy(self.st)
        error = self.failed_switch()
        self.assertFalse(error.retry)
        self.assertEqual(str(error), "Claude Code's keychain item could not be written; a newer login of the "
                                     "account signed in before is kept instead of the previous one")
        self.assertNotIn(SECRET, failure_text(error))
        self.assertSame(self.live(), {"claudeAiOauth": renewed, "mcpOAuth": MCP},
                        "the renewed kz login was overwritten with the dead one")
        self.assertSame(self.parked(KZ)["claudeAiOauth"], renewed, "parked kz does not hold the renewed login")
        self.assertEqual(self.parked(KZ)["oauthAccount"], KZ_ID)
        self.assertEqual(self.kc.writes(), [(PARK_SERVICE, KZ), LIVE, (PARK_SERVICE, KZ)])   # no live write back
        self.assertTrue(self.p.claude_json.read_bytes() == json_before)
        self.assertEqual(self.st, st_before)
        self.assertFalse((self.p.home / store.SWITCH_LOG_FILE).exists())

    def test_a_renewed_login_of_the_account_left_stays_live_and_its_identity_goes_back_when_the_identity_fails(self):
        renewed = login(KZ, "kz-renewed")

        def kz_session(seconds):
            # A kz session renews its login over the new one, and something keeps putting a third
            # identity into .claude.json: only the restore can bring KZ_ID back.
            if seconds == swap.IDENTITY_SETTLE:
                if self.sleeps.count(swap.IDENTITY_SETTLE) == 1:
                    self.kc.items[LIVE]["claudeAiOauth"] = renewed
                self.write_claude_json(dict(self.claude_json(), oauthAccount=NEW_ID))
        self.sleep_hook = kz_session
        error = self.failed_switch(reason="wall", at_wall=True)
        self.assertFalse(error.retry)
        self.assertEqual(str(error), "the new identity did not stay in .claude.json; a newer login of the account "
                                     "signed in before is kept instead of the previous one, and the previous "
                                     "identity is back")
        self.assertSame(self.live(), {"claudeAiOauth": renewed, "mcpOAuth": MCP},
                        "the renewed kz login was overwritten with the dead one")
        self.assertSame(self.parked(KZ)["claudeAiOauth"], renewed, "parked kz does not hold the renewed login")
        self.assertEqual(self.parked(KZ)["oauthAccount"], KZ_ID)
        self.assertEqual(self.kc.writes(), [(PARK_SERVICE, KZ), LIVE, (PARK_SERVICE, KZ)])
        self.assertEqual(self.claude_json()["oauthAccount"], KZ_ID)

    def test_a_renewed_login_of_the_account_left_that_cannot_be_parked_is_said_and_stays_live(self):
        renewed = login(KZ, "kz-renewed")
        self.live_write_fails_after(renewed, kz_park_fails=True)
        error = self.failed_switch()
        self.assertFalse(error.retry)
        self.assertEqual(str(error), "Claude Code's keychain item could not be written; a newer login of the "
                                     "account signed in before is kept instead of the previous one; the newer "
                                     "login kept in place could not be parked: the watcher parks it while that "
                                     "account is in use")
        self.assertNotIn(SECRET, failure_text(error))
        self.assertSame(self.live(), {"claudeAiOauth": renewed, "mcpOAuth": MCP},
                        "the renewed kz login was overwritten with the dead one")
        self.assertEqual(self.kc.writes(), [(PARK_SERVICE, KZ), LIVE, (PARK_SERVICE, KZ)])

    def test_a_renewed_login_of_the_target_found_after_a_failed_live_write_is_parked_and_the_previous_put_back(self):
        renewed = login(PERS, "pers-renewed")
        self.live_write_fails_after(renewed)
        error = self.failed_switch()
        self.assertFalse(error.retry)
        self.assertNotIn("could not be parked", str(error))
        self.assertSame(self.parked(PERS)["claudeAiOauth"], renewed, "the renewed pers login was lost")
        self.assertEqual(self.parked(PERS)["oauthAccount"], PERS_ID)
        self.assertSame(self.live(), {"claudeAiOauth": self.kz_login, "mcpOAuth": MCP}, "live not restored")
        self.assertEqual(self.kc.writes(), [(PARK_SERVICE, KZ), LIVE, (PARK_SERVICE, PERS), LIVE])

    def test_identity_restore_removes_an_identity_that_was_not_there(self):
        data = dict(self.claude_json_data)
        del data["oauthAccount"]
        self.write_claude_json(data)
        self.sleep_hook = lambda seconds: self.write_claude_json(dict(self.claude_json(), oauthAccount=KZ_ID))
        self.failed_switch()
        self.assertNotIn("oauthAccount", self.claude_json())

    def test_identity_restore_puts_back_a_null_identity(self):
        self.write_claude_json(dict(self.claude_json_data, oauthAccount=None))
        self.sleep_hook = lambda seconds: self.write_claude_json(dict(self.claude_json(), oauthAccount=KZ_ID))
        self.failed_switch()
        data = self.claude_json()
        self.assertIn("oauthAccount", data)
        self.assertIsNone(data["oauthAccount"])

    def test_identity_write_error_restores_login(self):
        json_before = self.p.claude_json.read_bytes()
        os.chmod(self.p.claude_json.parent, 0o555)   # no temporary file can be made next to .claude.json
        error = self.failed_switch()
        self.assertFalse(error.retry)
        self.assertSame(self.live(), {"claudeAiOauth": self.kz_login, "mcpOAuth": MCP}, "live not restored")
        self.assertTrue(self.p.claude_json.read_bytes() == json_before)
        self.assertEqual(os.listdir(self.p.claude_json.parent), ["claude.json"])

    def test_failing_restore_says_so(self):
        def live_writes_fail(service, account, n):
            if service == LIVE_SERVICE:
                raise KeychainError("writing keychain service %r failed (simulated)" % service)
        self.kc.before_write = live_writes_fail
        error = self.failed_switch()
        self.assertFalse(error.retry)
        self.assertIn("restoring", str(error))
        self.assertIn("failed", str(error))
        self.assertEqual(self.kc.writes(), [(PARK_SERVICE, KZ), LIVE, LIVE])

    def test_failing_identity_restore_says_so(self):
        def session_wins_then_file_locks(seconds):
            self.write_claude_json(dict(self.claude_json(), oauthAccount=KZ_ID))
            if self.sleeps.count(2) == 3:
                os.chmod(self.p.claude_json.parent, 0o555)
        self.sleep_hook = session_wins_then_file_locks
        error = self.failed_switch()
        self.assertFalse(error.retry)
        self.assertIn("restoring", str(error))
        self.assertSame(self.live()["claudeAiOauth"], self.kz_login, "live login not restored")

    def test_switch_marks_sessions_stale_and_logs(self):
        sess = self.p.bar_dir / "sess" / "session-1"
        sess.parent.mkdir(parents=True)
        sess.write_text("surf-1\t0\t%d\t/t/x.jsonl\n45 1796850000 8 1797000000\n" % NOW)
        acct = self.p.bar_dir / "acct" / "pers@example.com"
        acct.parent.mkdir(parents=True)
        acct.write_text("40 %d 10 %d\n" % (NOW + 3600, NOW + 86400))
        entry = self.switch(reason="early-5h")
        expected = {"at": NOW, "from": "kz", "to": "pers", "reason": "early-5h",
                    "target_before": {"p5": 40, "p7": 10}}
        self.assertEqual(entry, expected)
        self.assertEqual((self.p.bar_dir / "sess" / "session-1.stale").read_text(), "45 1796850000 8 1797000000\n")
        self.assertEqual(self.st.last_switch, expected)
        self.assertEqual(self.st.pending_cost, {"at": NOW, "to": "pers"})
        self.assertEqual(store.last_switches(self.p), [expected])

        back = self.switch("kz", reason="manual")   # no reading for kz: unknown
        self.assertEqual(back["target_before"], {"p5": None, "p7": None})
        self.assertEqual(back["from"], "pers")
        self.assertEqual(store.last_switches(self.p), [back, expected])

    def test_manual_sets_hold_back_and_not_pacing(self):
        self.st.last_auto_switch_at = 100
        self.st.notified = {"all-out": 5, "login7:kz:1": 6}
        self.switch(reason="manual")
        self.assertTrue(self.st.hold_back)
        self.assertEqual(self.st.last_auto_switch_at, 100)
        self.assertEqual(self.st.notified, {"login7:kz:1": 6})

    def test_automatic_switch_clears_hold_back_and_paces(self):
        self.st.hold_back = True
        self.st.notified = {"all-out": 5}
        self.switch(reason="wall", at_wall=True)
        self.assertFalse(self.st.hold_back)
        self.assertEqual(self.st.last_auto_switch_at, NOW)
        self.assertEqual(self.st.notified, {})


class RefusalTests(SwapTestCase):
    def test_overflow_live_item_is_refused_before_any_change(self):
        self.kc.items[LIVE]["keychainOverflow"] = {"sections": 2}
        before = self.snapshot()
        error = self.failed_switch()
        self.assertFalse(error.retry)
        self.assertIn("overflow", str(error))
        self.assertUnchanged(before)
        self.assertNoKeychainWrites()

    def test_unreadable_claude_json_is_refused_before_any_change(self):
        for label, content in (("missing", None), ("not an object", "[1, 2]"), ("not JSON", "{oops")):
            with self.subTest(label):
                self.reset()
                if content is None:
                    self.p.claude_json.unlink()
                else:
                    self.p.claude_json.write_text(content)
                before = self.snapshot()
                error = self.failed_switch()
                self.assertFalse(error.retry)
                self.assertUnchanged(before)
                self.assertNoKeychainWrites()

    def test_no_live_login_is_refused(self):
        for label, item in (("no item", None), ("no claudeAiOauth", {"mcpOAuth": MCP})):
            with self.subTest(label):
                self.reset()
                if item is None:
                    del self.kc.items[LIVE]
                else:
                    self.kc.items[LIVE] = item
                before = self.snapshot()
                error = self.failed_switch()
                self.assertFalse(error.retry)
                self.assertUnchanged(before)
                self.assertNoKeychainWrites()

    def test_live_login_of_unknown_account_is_refused(self):
        self.kc.items[LIVE]["claudeAiOauth"] = login(NEW, "new-1")
        before = self.snapshot()
        error = self.failed_switch()
        self.assertFalse(error.retry)
        self.assertEqual(str(error), 'the signed-in login belongs to an account this tool does not know; '
                                     'try "acct use" again in a moment')
        self.assertUnchanged(before)
        self.assertNoKeychainWrites()

    def test_keychain_read_errors_give_retry(self):
        for failing in ((PARK_SERVICE, PERS, 1), (LIVE_SERVICE, USER, 1), (LIVE_SERVICE, USER, 2)):
            with self.subTest(failing):
                self.reset()

                def fail(service, account, n, failing=failing):
                    if (service, account, n) == failing:
                        raise simulated_failure(service)
                self.kc.before_read = fail
                live_before = copy.deepcopy(self.live())
                json_before = self.p.claude_json.read_bytes()
                error = self.failed_switch()
                self.assertTrue(error.retry)
                self.assertSame(self.live(), live_before, "the live item changed")
                self.assertTrue(self.p.claude_json.read_bytes() == json_before)
                self.assertNotIn(LIVE, self.kc.writes())

    def test_failure_parking_the_live_login_leaves_live_untouched(self):
        def fail_park(service, account, n):
            if service == PARK_SERVICE:
                raise KeychainError("writing keychain service %r failed (simulated)" % service)

        def corrupt_park(service, account, n):
            if service == PARK_SERVICE:
                self.kc.corrupt_next_write = True

        def unreadable_old_copy(service, account, n):
            if service == PARK_SERVICE:
                raise simulated_failure(service)

        for label, hook in (("write fails", fail_park), ("read-back differs", corrupt_park)):
            with self.subTest(label):
                self.reset()
                self.kc.before_write = hook
                before = self.snapshot()
                error = self.failed_switch()
                self.assertFalse(error.retry)
                self.assertIn("kz", str(error))
                self.assertSame(self.live(), before[0][LIVE], "the live item changed")
                self.assertNotIn(LIVE, self.kc.writes())
                self.assertTrue(self.p.claude_json.read_bytes() == before[1])
                self.assertEqual(self.st, before[2])

        with self.subTest("old parked copy unreadable while the live identity does not match"):
            self.reset()
            self.write_claude_json(dict(self.claude_json_data, oauthAccount=NEW_ID))
            self.kc.before_read = lambda service, account, n: unreadable_old_copy(service, account, n) \
                if (service, account) == (PARK_SERVICE, KZ) else None
            live_before = copy.deepcopy(self.live())
            error = self.failed_switch()
            self.assertFalse(error.retry)
            self.assertSame(self.live(), live_before, "the live item changed")
            self.assertNoKeychainWrites()

    def test_live_login_without_refresh_token_is_not_swapped_out(self):
        broken = dict(self.kz_login)
        del broken["refreshToken"]
        self.kc.items[LIVE]["claudeAiOauth"] = broken
        before = self.snapshot()
        error = self.failed_switch()
        self.assertFalse(error.retry)
        self.assertUnchanged(before)
        self.assertNoKeychainWrites()


# ------------------------------------------------------------------------------- write_live

class WriteLiveTests(SwapTestCase):
    def test_write_live_without_identity_replaces_only_the_login(self):
        fresh = login(KZ, "kz-9")
        json_before = self.p.claude_json.read_bytes()
        swap.write_live(self.p, self.kc, fresh, None, sleep=self.sleep)
        self.assertSame(self.live(), {"claudeAiOauth": fresh, "mcpOAuth": MCP}, "live item wrong")
        self.assertTrue(self.p.claude_json.read_bytes() == json_before)
        self.assertFalse((self.p.home / "backups").exists())
        self.assertEqual(self.sleeps, [])

    def test_write_live_with_identity(self):
        swap.write_live(self.p, self.kc, self.pers_login, PERS_ID, sleep=self.sleep)
        self.assertSame(self.live(), {"claudeAiOauth": self.pers_login, "mcpOAuth": MCP}, "live item wrong")
        self.assertEqual(self.claude_json()["oauthAccount"], PERS_ID)
        self.assertEqual(len(list((self.p.home / "backups").iterdir())), 1)

    def test_write_live_refuses_what_it_cannot_use(self):
        no_refresh = dict(self.pers_login)
        del no_refresh["refreshToken"]
        cases = (("login without refreshToken", no_refresh, None),
                 ("identity of another account", self.pers_login, KZ_ID))
        for label, new_login, ident in cases:
            with self.subTest(label):
                before = self.snapshot()
                with self.assertRaises(SwapError) as caught:
                    swap.write_live(self.p, self.kc, new_login, ident, sleep=self.sleep)
                self.assertFalse(caught.exception.retry)
                self.assertUnchanged(before)
                self.assertNoKeychainWrites()

    # --- `acct login` writes a fresh login of the account signed in, and that write fails (ruling R32)

    def failed_login_write(self, third=None, park_fails=False):
        """`write_live` of a fresh kz login over kz; its live write fails, and by then the live item holds
        `third` (None: nothing changed it). With `park_fails`, every write of kz's parked item fails.
        Returns the SwapError."""
        def hook(service, account, n):
            if (service, account, n) == (LIVE_SERVICE, USER, 1):
                if third is not None:
                    self.kc.items[LIVE]["claudeAiOauth"] = third
                raise KeychainError("writing keychain service %r failed (simulated)" % service)
            if park_fails and (service, account) == (PARK_SERVICE, KZ):
                raise KeychainError("writing keychain service %r failed (simulated)" % service)
        self.kc.before_write = hook
        with self.assertRaises(SwapError) as caught:
            swap.write_live(self.p, self.kc, login(KZ, "kz-fresh"), KZ_ID, sleep=self.sleep)
        self.assertFalse(caught.exception.retry)
        self.assertNotIn(SECRET, failure_text(caught.exception))
        return caught.exception

    def test_a_failed_write_of_a_fresh_login_keeps_a_newer_login_of_the_account_live_and_parks_it_once(self):
        # A kz session renewed the login meanwhile: whichever login it renewed, the third one is the
        # newest valid kz login; writing the previous one back could leave every copy of kz dead.
        renewed = login(KZ, "kz-renewed")
        error = self.failed_login_write(third=renewed)
        self.assertSame(self.live(), {"claudeAiOauth": renewed, "mcpOAuth": MCP},
                        "the newer kz login was overwritten with the previous one")
        self.assertSame(self.parked(KZ)["claudeAiOauth"], renewed, "parked kz does not hold the newer login")
        self.assertEqual(self.parked(KZ)["oauthAccount"], KZ_ID)
        self.assertEqual(self.kc.writes(), [LIVE, (PARK_SERVICE, KZ)])             # parked once, no write back
        self.assertEqual(str(error), "Claude Code's keychain item could not be written; a newer login of the "
                                     "account signed in before is kept instead of the previous one")

    def test_a_failed_write_of_a_fresh_login_puts_the_previous_one_back_when_nothing_changed_it(self):
        parked_before = copy.deepcopy(self.parked(KZ))
        error = self.failed_login_write()
        self.assertEqual(str(error), "Claude Code's keychain item could not be written; the previous login is "
                                     "back in place")
        self.assertSame(self.live(), {"claudeAiOauth": self.kz_login, "mcpOAuth": MCP}, "live not restored")
        self.assertSame(self.parked(KZ), parked_before, "the parked kz copy changed")
        self.assertEqual(self.kc.writes(), [LIVE, LIVE])

    def test_a_newer_login_of_the_account_that_cannot_be_parked_is_said_and_stays_live(self):
        renewed = login(KZ, "kz-renewed")
        parked_before = copy.deepcopy(self.parked(KZ))
        error = self.failed_login_write(third=renewed, park_fails=True)
        self.assertSame(self.live(), {"claudeAiOauth": renewed, "mcpOAuth": MCP},
                        "the newer kz login was overwritten with the previous one")
        self.assertSame(self.parked(KZ), parked_before, "the parked kz copy changed")
        self.assertEqual(self.kc.writes(), [LIVE, (PARK_SERVICE, KZ)])
        self.assertEqual(str(error), "Claude Code's keychain item could not be written; a newer login of the "
                                     "account signed in before is kept instead of the previous one; the newer "
                                     "login kept in place could not be parked: the watcher parks it while that "
                                     "account is in use")

    def test_a_fresh_login_that_was_written_but_did_not_read_back_is_kept_live_and_parked(self):
        fresh = login(KZ, "kz-fresh")
        self.kc.corrupt_next_write = True                       # stored, but the read-back differs
        with self.assertRaises(SwapError) as caught:
            swap.write_live(self.p, self.kc, fresh, KZ_ID, sleep=self.sleep)
        self.assertSame(self.live()["claudeAiOauth"], fresh, "the fresh kz login was overwritten")
        self.assertSame(self.parked(KZ)["claudeAiOauth"], fresh, "parked kz does not hold the fresh login")
        self.assertEqual(self.kc.writes(), [LIVE, (PARK_SERVICE, KZ)])
        self.assertIn("a newer login of the account signed in before is kept", str(caught.exception))

    def test_write_live_refuses_overflow_item(self):
        self.kc.items[LIVE]["keychainOverflow"] = {"sections": 2}
        with self.assertRaises(SwapError) as caught:
            swap.write_live(self.p, self.kc, self.pers_login, PERS_ID, sleep=self.sleep)
        self.assertFalse(caught.exception.retry)
        self.assertNoKeychainWrites()

    def test_backups_keep_the_newest_five(self):
        backups = self.p.home / "backups"
        backups.mkdir(parents=True)
        for name in ("claude.json.9", "claude.json.10", "notes.txt"):
            (backups / name).write_text("{}")
        for stamp in range(100, 106):
            swap.write_live(self.p, self.kc, self.pers_login, PERS_ID, sleep=self.sleep, now=stamp)
        self.assertEqual(sorted(os.listdir(backups)),
                         sorted(["claude.json.%d" % n for n in range(101, 106)] + ["notes.txt"]))
        self.assertEqual(mode_of(backups), 0o700)


# ------------------------------------------------------------------------------- park

class ParkTests(SwapTestCase):
    def test_park_known_uuid_refreshes_and_keeps_its_identity(self):
        renewed = login(KZ, "kz-2")
        account = swap.park(self.p, self.kc, self.s, renewed, None, name="ignored", label="Ignored")
        self.assertIs(account, self.s.accounts[0])
        self.assertEqual((len(self.s.accounts), account.name, account.label), (2, "kz", "Team"))
        parked = self.parked(KZ)
        self.assertSame(parked["claudeAiOauth"], renewed, "parked login not refreshed")
        self.assertEqual(parked["oauthAccount"], KZ_ID)
        self.assertRegex(parked["parkedAt"], PARKED_AT)

    def test_park_known_uuid_with_identity_replaces_it(self):
        renamed = dict(KZ_ID, organizationName="Renamed")
        swap.park(self.p, self.kc, self.s, login(KZ, "kz-2"), renamed)
        self.assertEqual(self.parked(KZ)["oauthAccount"], renamed)

    def test_park_unknown_uuid_needs_identity(self):
        before = self.snapshot()
        with self.assertRaises(ValueError):
            swap.park(self.p, self.kc, self.s, login(NEW, "new-1"), None)
        self.assertUnchanged(before)
        self.assertNoKeychainWrites()

    def test_park_unknown_uuid_with_name_and_label(self):
        new_login = login(NEW, "new-1", sub="pro")
        account = swap.park(self.p, self.kc, self.s, new_login, NEW_ID, name="jo", label="Work")
        self.assertEqual(account, Account("jo", "Jo.Doe+work@example.com", NEW, "Work"))
        self.assertIs(self.s.accounts[-1], account)
        parked = self.parked(NEW)
        self.assertSame(parked["claudeAiOauth"], new_login, "parked login wrong")
        self.assertEqual(parked["oauthAccount"], NEW_ID)
        self.assertRegex(parked["parkedAt"], PARKED_AT)

    def test_park_unknown_uuid_with_bad_or_taken_name(self):
        for name in ("Bad Name", "kz", "-x", "a" * 13):
            with self.subTest(name):
                before = self.snapshot()
                with self.assertRaises(ValueError):
                    swap.park(self.p, self.kc, self.s, login(NEW, "new-1"), NEW_ID, name=name)
                self.assertUnchanged(before)
                self.assertNoKeychainWrites()

    def test_park_refuses_login_without_refresh_token_or_uuid(self):
        for key in ("refreshToken", "accountUuid"):
            with self.subTest(key):
                broken = login(KZ, "kz-2")
                del broken[key]
                before = self.snapshot()
                with self.assertRaises(ValueError) as caught:
                    swap.park(self.p, self.kc, self.s, broken, KZ_ID)
                self.assertNotIn(SECRET, failure_text(caught.exception))
                self.assertUnchanged(before)
                self.assertNoKeychainWrites()

    def test_park_refuses_identity_of_another_account(self):
        before = self.snapshot()
        with self.assertRaises(ValueError):
            swap.park(self.p, self.kc, self.s, login(KZ, "kz-2"), PERS_ID)
        self.assertUnchanged(before)
        self.assertNoKeychainWrites()

    def test_derived_names_are_cut_and_made_unique(self):
        self.s.accounts.append(Account("averyveryver", "x@example.com", "uuid-x", ""))
        cases = (
            ("Jo.Doe+work@example.com", "jodoework"),
            ("averyveryverylongname@example.com", "averyveryve2"),
            ("KZ@example.org", "kz2"),
            ("kz@example.net", "kz3"),
            ("._x@example.com", "x"),
            ("...@example.com", "account"),
        )
        for n, (email, expected) in enumerate(cases):
            with self.subTest(email):
                uuid = "uuid-derived-%d" % n
                account = swap.park(self.p, self.kc, self.s, login(uuid, "d%d" % n), identity(uuid, email, "Org"))
                self.assertEqual(account.name, expected)
                self.assertEqual(account.email, email)
                store.check_name(Settings(accounts=[]), account.name)   # fits the name rule

    def test_labels_from_subscription_type(self):
        cases = (("max", "Max"), ("team", "Team"), ("pro", "Pro"), ("enterprise", "Enterprise"), (None, ""))
        for n, (sub, expected) in enumerate(cases):
            with self.subTest(sub):
                uuid = "uuid-label-%d" % n
                new_login = login(uuid, "l%d" % n, sub=sub)
                account = swap.park(self.p, self.kc, self.s, new_login,
                                    identity(uuid, "label%d@example.com" % n, "Org"))
                self.assertEqual(account.label, expected)


# ------------------------------------------------------------------------------- adopt_live

class AdoptTests(SwapTestCase):
    def adopt(self):
        return swap.adopt_live(self.p, self.kc, self.s, self.st, NOW)

    def test_adopt_known_account_updates_state_without_swap(self):
        renewed = login(PERS, "pers-2", sub="max")
        self.kc.items[LIVE]["claudeAiOauth"] = renewed   # a /login by hand inside a session
        self.write_claude_json(dict(self.claude_json_data, oauthAccount=PERS_ID))
        json_before = self.p.claude_json.read_bytes()
        kz_before = copy.deepcopy(self.parked(KZ))
        self.assertEqual(self.adopt(), "known:pers")
        self.assertEqual((self.st.active, self.st.hold_back), ("pers", True))
        self.assertSame(self.live(), {"claudeAiOauth": renewed, "mcpOAuth": MCP}, "the live item changed")
        self.assertEqual(self.kc.writes(), [(PARK_SERVICE, PERS)])
        self.assertSame(self.parked(PERS)["claudeAiOauth"], renewed, "parked pers not refreshed")
        self.assertEqual(self.parked(PERS)["oauthAccount"], PERS_ID)
        self.assertSame(self.parked(KZ), kz_before, "parked kz changed")
        self.assertTrue(self.p.claude_json.read_bytes() == json_before)
        self.assertIsNone(self.st.last_switch)

    def test_adopt_known_account_keeps_parked_identity_when_file_lags(self):
        self.kc.items[LIVE]["claudeAiOauth"] = login(PERS, "pers-2")
        self.assertEqual(self.adopt(), "known:pers")   # .claude.json still names kz
        self.assertEqual(self.parked(PERS)["oauthAccount"], PERS_ID)

    def test_adopt_does_nothing_when_live_is_the_active_account(self):
        before = self.snapshot()
        self.assertIsNone(self.adopt())
        self.assertUnchanged(before)
        self.assertNoKeychainWrites()

    def test_adopt_unknown_account_is_added_last(self):
        new_login = login(NEW, "new-1", sub="pro")
        self.kc.items[LIVE]["claudeAiOauth"] = new_login
        self.write_claude_json(dict(self.claude_json_data, oauthAccount=NEW_ID))
        self.assertFalse(self.st.hold_back)
        self.assertEqual(self.adopt(), "added:jodoework")
        self.assertEqual([a.name for a in self.s.accounts], ["kz", "pers", "jodoework"])
        self.assertEqual(self.s.accounts[-1], Account("jodoework", "Jo.Doe+work@example.com", NEW, "Pro"))
        self.assertEqual((self.st.active, self.st.hold_back), ("jodoework", True))   # a hand login is a choice
        parked = self.parked(NEW)
        self.assertSame(parked["claudeAiOauth"], new_login, "parked login wrong")
        self.assertEqual(parked["oauthAccount"], NEW_ID)
        self.assertSame(self.live()["claudeAiOauth"], new_login, "the live item changed")

    def test_adopt_unknown_account_without_its_identity_waits(self):
        for label, content in (("file still names kz", "kz"), ("file missing", None)):
            with self.subTest(label):
                self.reset()
                self.kc.items[LIVE]["claudeAiOauth"] = login(NEW, "new-1")
                if content is None:
                    self.p.claude_json.unlink()
                before = self.snapshot()
                self.assertIsNone(self.adopt())
                self.assertUnchanged(before)
                self.assertNoKeychainWrites()

    def test_adopt_leaves_a_live_item_with_overflow_sections_alone(self):
        for uuid, ident in ((PERS, PERS_ID), (NEW, NEW_ID)):
            with self.subTest(uuid):
                self.reset()
                self.kc.items[LIVE] = {"claudeAiOauth": login(uuid, "hand"), "keychainOverflow": {"sections": 2}}
                self.write_claude_json(dict(self.claude_json_data, oauthAccount=ident))
                before = self.snapshot()
                self.assertIsNone(self.adopt())
                self.assertUnchanged(before)
                self.assertNoKeychainWrites()

    def test_adopt_uses_the_live_item_it_is_given(self):
        given = {"claudeAiOauth": login(PERS, "pers-2")}
        self.assertEqual(swap.adopt_live(self.p, self.kc, self.s, self.st, NOW, live=given), "known:pers")
        self.assertNotIn(("read",) + LIVE, self.kc.calls)
        self.assertSame(self.parked(PERS)["claudeAiOauth"], given["claudeAiOauth"], "parked pers not refreshed")


class ParkRenewedTests(SwapTestCase):
    def park_renewed(self, name="kz"):
        uuid = store.account(self.s, name).uuid
        return swap.park_renewed(self.p, self.kc, self.s, store.account(self.s, name), self.kc.read(*LIVE),
                                 self.kc.read(PARK_SERVICE, uuid))

    def test_a_renewed_live_login_is_parked_with_the_parked_identity(self):
        renewed = login(KZ, "kz-renewed")
        self.kc.items[LIVE]["claudeAiOauth"] = renewed
        self.write_claude_json(dict(self.claude_json_data, oauthAccount=PERS_ID))   # whatever the file says
        self.assertTrue(self.park_renewed())
        self.assertSame(self.parked(KZ)["claudeAiOauth"], renewed, "the renewal was not parked")
        self.assertEqual(self.parked(KZ)["oauthAccount"], KZ_ID)
        self.assertEqual(self.kc.writes(), [(PARK_SERVICE, KZ)])

    def test_an_equal_login_is_not_written(self):
        self.assertFalse(self.park_renewed())
        self.assertNoKeychainWrites()

    def test_a_live_login_of_another_account_or_with_overflow_is_left_alone(self):
        self.assertFalse(self.park_renewed("pers"))
        self.kc.items[LIVE] = {"claudeAiOauth": login(KZ, "kz-renewed"), "keychainOverflow": {"sections": 2}}
        self.assertFalse(self.park_renewed())
        del self.kc.items[LIVE]
        self.assertFalse(self.park_renewed())
        self.assertNoKeychainWrites()

    def test_a_login_park_refuses_raises_value_error(self):
        self.kc.items[LIVE]["claudeAiOauth"] = dict(login(KZ, "kz-renewed"), refreshToken="")
        with self.assertRaises(ValueError):
            self.park_renewed()
        self.assertNoKeychainWrites()


# ------------------------------------------------------------------------------- checks

class StorageCheckTests(SwapTestCase):
    def check(self):
        return swap.storage_check(self.p, self.kc)

    def test_storage_check_lists_each_problem(self):
        self.assertEqual(self.check(), [])

        def no_item():
            del self.kc.items[LIVE]

        def unreadable():
            self.kc.before_read = lambda service, account, n: (_ for _ in ()).throw(simulated_failure(service))

        def without_login():
            del self.kc.items[LIVE]["claudeAiOauth"]

        def overflow():
            self.kc.items[LIVE]["keychainOverflow"] = {"sections": 2}

        def file_missing():
            self.p.claude_json.unlink()

        def file_damaged():
            self.p.claude_json.write_text("{oops")

        def no_identity():
            self.write_claude_json({"numStartups": 1})

        def identity_without_uuid():
            self.write_claude_json({"oauthAccount": {"emailAddress": "kz@example.com"}})

        cases = [("no item", no_item, "claudeAiOauth"), ("unreadable", unreadable, "read"),
                 ("no claudeAiOauth", without_login, "claudeAiOauth"), ("overflow", overflow, "overflow"),
                 ("file missing", file_missing, ".claude.json"), ("file damaged", file_damaged, ".claude.json"),
                 ("no identity", no_identity, "oauthAccount.accountUuid"),
                 ("identity without uuid", identity_without_uuid, "oauthAccount.accountUuid")]
        for key in ("accessToken", "refreshToken", "expiresAt", "accountUuid"):
            cases.append(("no " + key, lambda key=key: self.kc.items[LIVE]["claudeAiOauth"].pop(key), key))
        for label, damage, word in cases:
            with self.subTest(label):
                self.reset()
                damage()
                problems = self.check()
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(word, problems[0])
                self.assertNotIn(SECRET, problems[0])
                self.assertNotIn("\n", problems[0])

    def test_storage_check_reports_problems_together(self):
        del self.kc.items[LIVE]["claudeAiOauth"]["accessToken"]
        del self.kc.items[LIVE]["claudeAiOauth"]["expiresAt"]
        self.p.claude_json.unlink()
        self.assertEqual(len(self.check()), 3)


class LoginEndsTests(SwapTestCase):
    def test_login_ends_per_account_leaves_out_the_unknown(self):
        self.s.accounts += [Account("gone", "g@example.com", "uuid-gone", ""),
                            Account("broken", "b@example.com", "uuid-broken", "")]
        del self.kc.items[(PARK_SERVICE, PERS)]["claudeAiOauth"]["refreshTokenExpiresAt"]
        self.kc.items[(PARK_SERVICE, "uuid-broken")] = {"claudeAiOauth": login("uuid-broken", "b")}
        self.kc.before_read = lambda service, account, n: (_ for _ in ()).throw(simulated_failure(service)) \
            if account == "uuid-broken" else None
        self.assertEqual(swap.login_ends(self.kc, self.s), {"kz": NOW + 30 * 86400})

    def test_login_ends_rounds_milliseconds_down(self):
        self.kc.items[(PARK_SERVICE, KZ)]["claudeAiOauth"]["refreshTokenExpiresAt"] = 1796830000999
        self.assertEqual(swap.login_ends(self.kc, self.s)["kz"], 1796830000)


# ------------------------------------------------------------------------------- no token leaks

class NoTokenLeakTests(SwapTestCase):
    def test_no_token_value_in_any_exception_or_log_entry(self):
        def drop_pers():
            del self.kc.items[(PARK_SERVICE, PERS)]

        def pers_without_identity():
            del self.kc.items[(PARK_SERVICE, PERS)]["oauthAccount"]

        def read_fails(target):
            def arm():
                self.kc.before_read = lambda service, account, n: (_ for _ in ()).throw(
                    simulated_failure(service)) if (service, account, n) == target else None
            return arm

        def overflow():
            self.kc.items[LIVE]["keychainOverflow"] = {"sections": 2}

        def damaged_file():
            self.p.claude_json.write_text("{oops")

        def unknown_live():
            self.kc.items[LIVE]["claudeAiOauth"] = login(NEW, "new-1")

        def renewal_lock():
            (self.p.claude_dir / ".oauth_refresh.lock").mkdir()

        def due():
            self.kc.items[LIVE]["claudeAiOauth"] = login(KZ, "kz-2", expires_in=10)

        def park_fails():
            def fail(service, account, n):
                if service == PARK_SERVICE:
                    raise KeychainError("writing keychain service %r failed (simulated)" % service)
            self.kc.before_write = fail

        def live_write_fails():
            self.kc.after_write = lambda service, account, n: setattr(self.kc, "fail_next_write", True) \
                if service == PARK_SERVICE else None

        def live_write_corrupt():
            self.kc.after_write = lambda service, account, n: setattr(self.kc, "corrupt_next_write", True) \
                if service == PARK_SERVICE else None

        def identity_kept_out():
            self.sleep_hook = lambda seconds: self.write_claude_json(dict(self.claude_json(), oauthAccount=KZ_ID))

        def identity_unwritable():
            os.chmod(self.p.claude_json.parent, 0o555)

        def restore_fails():
            def fail(service, account, n):
                if service == LIVE_SERVICE:
                    raise KeychainError("writing keychain service %r failed (simulated)" % service)
            self.kc.before_write = fail

        def keeps_changing():
            self.kc.after_write = lambda service, account, n: self.kc.items[LIVE].update(
                claudeAiOauth=login(KZ, "kz-r%d" % n)) if service == PARK_SERVICE else None

        scenarios = [drop_pers, pers_without_identity, read_fails((PARK_SERVICE, PERS, 1)),
                     read_fails((LIVE_SERVICE, USER, 1)), read_fails((LIVE_SERVICE, USER, 2)), overflow,
                     damaged_file, unknown_live, renewal_lock, due, park_fails, live_write_fails,
                     live_write_corrupt, identity_kept_out, identity_unwritable, restore_fails, keeps_changing]
        for scenario in scenarios:
            with self.subTest(scenario.__name__):
                self.reset()
                scenario()
                try:
                    self.switch(reason="early-5h")
                except SwapError as error:
                    text = failure_text(error)
                else:
                    self.fail("the switch did not fail")
                self.assertNotIn(SECRET, text)
                os.chmod(self.p.claude_json.parent, 0o755)

        for args in ((login(NEW, "n"), None), (login(KZ, "k"), PERS_ID), ({"accessToken": SECRET}, None)):
            with self.subTest("park %r" % (args[1],)):
                with self.assertRaises(ValueError) as caught:
                    swap.park(self.p, self.kc, self.s, *args)
                self.assertNotIn(SECRET, failure_text(caught.exception))

        # successful switches, an adoption and a storage check leave no token in any file
        self.reset()
        self.switch(reason="manual")
        self.switch("kz", reason="wall", at_wall=True)
        self.kc.items[LIVE]["claudeAiOauth"] = login(NEW, "new-1")
        self.write_claude_json(dict(self.claude_json(), oauthAccount=NEW_ID))
        self.assertEqual(swap.adopt_live(self.p, self.kc, self.s, self.st, NOW), "added:jodoework")
        self.assertEqual(swap.storage_check(self.p, self.kc), [])
        store.save_settings(self.p, self.s)
        store.save_state(self.p, self.st)
        files = [path for path in self.tmp.rglob("*") if path.is_file()]
        self.assertGreater(len(files), 4)
        for path in files:
            self.assertNotIn(SECRET.encode(), path.read_bytes(), str(path))


if __name__ == "__main__":
    unittest.main()
