import fcntl
import io
import json
import os
import shutil
import signal
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from ccaccounts import store, swap, watcher
from ccaccounts.keychain import FakeKeychain, KeychainError
from ccaccounts.paths import LIVE_SERVICE, PARK_SERVICE, Paths
from ccaccounts.readings import Limits, Stall
from ccaccounts.store import Account, Settings, State

FIXTURES = Path(__file__).resolve().parent / "fixtures"
NOW = 1796830000            # just after the fixture's stall, before its reset
STALL_AT = 1796829878       # the fixture's limit stop (2026-12-09T15:24:38Z)
RESET = 1796836200          # the fixture's resetsAt
WEEK = 1797300000
DAY = 86400
USER = "tester"
SECRET = "tok-secret-"      # every token value below contains this; it must never leave the keychain
KZ, PERS, NEW = "uuid-kz-0001", "uuid-pers-0002", "uuid-new-0003"
LIVE = (LIVE_SERVICE, USER)
VERSION = "2.1.337"
SURF_A = "aaaaaaaa-0000-4000-8000-000000000001"
SURF_B = "bbbbbbbb-0000-4000-8000-000000000002"


def _screen(name):
    return (FIXTURES / ("screen_%s.txt" % name)).read_text(encoding="utf-8")


IDLE, WORKING, MENU = _screen("idle"), _screen("working"), _screen("menu")


def with_input(screen, text):
    """The screen with its last `❯` line holding `text`."""
    lines = screen.split("\n")
    last = max(i for i, line in enumerate(lines) if line.startswith("❯"))
    lines[last] = "❯ " + text
    return "\n".join(lines)


def login(uuid, tag, ends=NOW + 30 * DAY):
    return {
        "accessToken": SECRET + "access-" + tag,
        "refreshToken": SECRET + "refresh-" + tag,
        "expiresAt": (NOW + 8 * 3600) * 1000,
        "refreshTokenExpiresAt": ends * 1000,
        "accountUuid": uuid,
        "subscriptionType": "max",
    }


def identity(uuid, email):
    return {"accountUuid": uuid, "emailAddress": email, "organizationName": "Org"}


KZ_ID = identity(KZ, "kz@example.com")
PERS_ID = identity(PERS, "pers@example.com")
NEW_ID = identity(NEW, "new@example.com")


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(epoch))


def stall_line(at, resets_at=RESET):
    line = {"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit", "timestamp": iso(at),
            "message": {"content": [{"type": "text", "text": "You've hit your limit"}]}}
    if resets_at is not None:
        line["quotaLimits"] = {"status": "rejected", "resetsAt": resets_at, "rateLimitType": "five_hour",
                               "isUsingOverage": False}
    return line


def answer_line(at):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}, "timestamp": iso(at)}


def user_line(at, text="continue"):
    return {"type": "user", "message": {"role": "user", "content": text}, "timestamp": iso(at)}


def hhmm(epoch):
    return time.strftime("%H:%M", time.localtime(epoch))


class Keychain(FakeKeychain):
    """FakeKeychain that keeps a list of reads and writes; `before_read(service, account)` may raise."""

    def __init__(self):
        super().__init__()
        self.before_read = None
        self.reads, self.writes = [], []

    def read(self, service, account):
        self.reads.append((service, account))
        if self.before_read:
            self.before_read(service, account)
        return super().read(service, account)

    def write(self, service, account, obj):
        self.writes.append((service, account))
        super().write(service, account, obj)


class FakeCmux:
    """Stands in for panes.Cmux and records every call. Each added surface is a Claude pane with an
    input line; Enter submits it. `broken` makes every call fail the way the real Cmux fails when
    the binary is missing: an empty screen and False."""

    def __init__(self, broken=False):
        self.broken = broken
        self.calls = []
        self.panes = {}
        self.on_enter = None     # called with the surface after an Enter was taken

    def add_pane(self, surface, text="", working=False, menu=False):
        self.panes[surface] = {"input": text, "working": working, "menu": menu}

    def _pane(self, surface):
        return None if self.broken else self.panes.get(surface)

    def screen(self, surface, lines=40):
        self.calls.append(("screen", surface))
        pane = self._pane(surface)
        if pane is None:
            return ""
        if pane["menu"]:
            return MENU
        return with_input(WORKING if pane["working"] else IDLE, pane["input"])

    def send_text(self, surface, text):
        self.calls.append(("text", surface, text))
        pane = self._pane(surface)
        if pane is None:
            return False
        pane["input"] += text
        return True

    def send_key(self, surface, key):
        self.calls.append(("key", surface, key))
        pane = self._pane(surface)
        if pane is None:
            return False
        if key == "enter":
            pane["input"] = ""
            if self.on_enter:
                self.on_enter(surface)
        return True

    def notify(self, title, body):
        self.calls.append(("notify", title, body))
        return not self.broken

    def notes(self):
        return [c[2] for c in self.calls if c[0] == "notify"]

    def pane_calls(self):
        return [c for c in self.calls if c[0] != "notify"]

    def entered(self):
        """Surfaces that got an Enter."""
        return [c[1] for c in self.calls if c[0] == "key" and c[2] == "enter"]


class WatcherTestCase(unittest.TestCase):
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
        watcher._damaged_notified_at = None
        self.addCleanup(setattr, watcher, "_damaged_notified_at", None)
        watcher._failing_notified_at = None
        self.addCleanup(setattr, watcher, "_failing_notified_at", None)
        self.p = Paths.from_env()
        self.p.claude_dir.mkdir(parents=True)
        self.p.claude_json.parent.mkdir(parents=True)
        (self.tmp / "t").mkdir()

        self.kc = Keychain()
        self.park("kz", login(KZ, "kz"), KZ_ID)
        self.park("pers", login(PERS, "pers"), PERS_ID)
        self.kc.items[LIVE] = {"claudeAiOauth": login(KZ, "kz")}
        self.write_claude_json({"oauthAccount": KZ_ID})
        store.save_settings(self.p, Settings(accounts=[
            Account("kz", "kz@example.com", KZ, "Team"),
            Account("pers", "pers@example.com", PERS, "Max"),
        ]))
        store.save_state(self.p, State(active="kz", verified_version=VERSION))
        self.write_acct("kz@example.com", 50, RESET, 20, WEEK)
        self.write_acct("pers@example.com", 10, RESET + 3000, 5, WEEK + 3000)

        self.cmux = FakeCmux()
        self.version = VERSION
        self.version_calls = 0
        self.sleeps = []

    # --- the world ---------------------------------------------------------------------

    def park(self, name, the_login, the_identity):
        self.kc.items[(PARK_SERVICE, the_login["accountUuid"])] = {
            "claudeAiOauth": the_login, "oauthAccount": the_identity, "parkedAt": "2026-12-01 10:00:00"}

    def sign_in(self, name):
        """Make `name` the signed-in account everywhere: live item, identity and state."""
        uuid, ident = {"kz": (KZ, KZ_ID), "pers": (PERS, PERS_ID)}[name]
        self.kc.items[LIVE] = {"claudeAiOauth": login(uuid, name)}
        self.write_claude_json({"oauthAccount": ident})
        self.edit_state(lambda st: setattr(st, "active", name))

    def write_claude_json(self, data):
        self.p.claude_json.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def claude_json(self):
        return json.loads(self.p.claude_json.read_text(encoding="utf-8"))

    def write_acct(self, email, p5, t5, p7, t7):
        path = self.p.bar_dir / "acct" / email
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("%s %s %s %s\n" % (p5, t5, p7, t7))

    def add_session(self, sid, lines, surface=SURF_A, seen=NOW, cache=0):
        transcript = self.tmp / "t" / (sid + ".jsonl")
        transcript.write_text("".join(json.dumps(line) + "\n" for line in lines))
        sess = self.p.bar_dir / "sess" / sid
        sess.parent.mkdir(parents=True, exist_ok=True)
        sess.write_text("%s\t%d\t%d\t%s\n45 1796850000 8 1797000000\n" % (surface, cache, seen, transcript))
        return str(transcript)

    def add_stalled(self, sid="s1", surface=SURF_A, seen=NOW):
        """A session stopped at the fixture's limit (at STALL_AT, resets RESET)."""
        transcript = self.add_session(sid, [], surface=surface, seen=seen)
        shutil.copy(str(FIXTURES / "transcript_stalled.jsonl"), transcript)
        return transcript

    def append(self, transcript, *lines):
        with open(transcript, "a") as f:
            for line in lines:
                f.write(json.dumps(line) + "\n")

    def edit_settings(self, change):
        s = store.load_settings(self.p)
        change(s)
        store.save_settings(self.p, s)

    def edit_state(self, change):
        st = store.load_state(self.p)
        change(st)
        store.save_state(self.p, st)

    def settings(self):
        return store.load_settings(self.p)

    def state(self):
        return store.load_state(self.p)

    def paused(self, name):
        return store.account(self.settings(), name).paused

    def live_uuid(self):
        return self.kc.items[LIVE]["claudeAiOauth"]["accountUuid"]

    def switch_log(self):
        return list(reversed(store.last_switches(self.p, 100)))

    def switches(self):
        return [e for e in self.switch_log() if "cost_of" not in e]

    # --- driving -----------------------------------------------------------------------

    def claude_version(self):
        self.version_calls += 1
        if isinstance(self.version, Exception):
            raise self.version
        return self.version

    def sleep(self, seconds):
        self.sleeps.append(seconds)

    def tick(self, now=NOW, cmux=None, **kwargs):
        return watcher.tick(self.p, self.kc, cmux or self.cmux, now, self.claude_version,
                            sleep=kwargs.pop("sleep", self.sleep), **kwargs)

    def assertNoTokens(self, text):
        self.assertNotIn(SECRET, text, "a token value reached the output")


# ------------------------------------------------------------------------------- attribution

class AttributionTests(WatcherTestCase):
    def setUp(self):
        super().setUp()
        self.s = self.settings()
        self.st = State(active="pers", last_switch={"at": NOW - 10, "from": "kz", "to": "pers", "reason": "wall"})
        self.limits = {"kz": Limits(100, RESET, 40, WEEK), "pers": Limits(5, RESET + 3000, 3, WEEK + 3000)}

    def owner(self, at, resets_at):
        return watcher.stall_owner(Stall("s", SURF_A, "/t", at, resets_at, "five_hour", False),
                                   self.s, self.st, self.limits)

    def test_rule_1_reset_on_record_of_one_account(self):
        self.assertEqual(self.owner(NOW - 5, RESET), "kz")           # after the switch, still the old account
        self.assertEqual(self.owner(NOW - 5, WEEK), "kz")            # its week reset counts too
        self.assertEqual(self.owner(NOW - 100, RESET + 3000), "pers")

    def test_rule_1_needs_exactly_one_account_then_rule_2_decides(self):
        self.limits["pers"] = Limits(5, RESET, 3, WEEK + 3000)       # both have the same 5-hour reset
        self.st.out_until = {"kz": RESET}
        self.assertEqual(self.owner(NOW - 5, RESET), "kz")

    def test_rule_2_out_until_of_one_account(self):
        self.limits = {"kz": Limits(None, 0, None, 0), "pers": Limits(None, 0, None, 0)}
        self.st.out_until = {"kz": RESET + 77}
        self.assertEqual(self.owner(NOW - 5, RESET + 77), "kz")
        self.st.out_until = {"kz": RESET + 77, "pers": RESET + 77}   # not exactly one: by time
        self.assertEqual(self.owner(NOW - 5, RESET + 77), "pers")
        self.assertIsNone(self.owner(NOW - 50, RESET + 77))

    def test_rule_3_at_or_after_the_last_switch_is_the_active_account(self):
        self.assertEqual(self.owner(NOW - 10, RESET + 1), "pers")
        self.assertEqual(self.owner(NOW - 10, 0), "pers")
        self.st.last_switch = None                                   # never switched: always the active one
        self.assertEqual(self.owner(1, 0), "pers")

    def test_rule_4_before_the_last_switch_is_nobody(self):
        self.assertIsNone(self.owner(NOW - 11, RESET + 1))
        self.assertIsNone(self.owner(NOW - 11, 0))
        self.assertIsNone(self.owner(0, 0))


class SnapshotTests(WatcherTestCase):
    def test_snapshot_reads_numbers_flags_and_returns_the_active_accounts_walls(self):
        self.edit_settings(lambda s: setattr(store.account(s, "pers"), "paused", "manual"))
        self.edit_state(lambda st: (st.out_until.update({"pers": NOW + 100}), st.relogin.append("kz"),
                                    setattr(st, "last_switch", {"at": STALL_AT - 10, "to": "kz"}),
                                    setattr(st, "last_auto_switch_at", NOW - 50), setattr(st, "hold_back", True)))
        (self.p.bar_dir / "acct" / "kz@example.com").unlink()              # unknown numbers read as 0
        self.add_session("mine", [stall_line(STALL_AT, RESET + 1)], cache=NOW + 300)
        self.add_session("old", [stall_line(STALL_AT - 100, RESET + 2)], surface=SURF_B)
        self.add_session("lifted", [stall_line(STALL_AT, NOW - 10)], surface=SURF_B)
        self.write_claude_json({"oauthAccount": KZ_ID, "cachedExtraUsageDisabledReason": None})
        s, st = self.settings(), self.state()

        snap, stalls = watcher.snapshot(self.p, self.kc, s, st, NOW)

        self.assertEqual([(v.name, v.eligible, v.out_until, v.p5, v.p7) for v in snap.accounts],
                         [("kz", False, 0, 0, 0), ("pers", False, NOW + 100, 10, 5)])
        self.assertEqual((snap.now, snap.active, snap.auto, snap.lock, snap.hold_back, snap.last_auto_switch_at),
                         (NOW, "kz", True, None, True, NOW - 50))
        self.assertTrue(snap.active_stalled)
        self.assertTrue(snap.active_can_spend)
        self.assertTrue(snap.any_warm_cache)
        self.assertEqual([x.session_id for x in stalls], ["mine"])
        self.assertEqual(self.kc.reads, [])

    def test_snapshot_quiet_world(self):
        self.add_session("ok", [answer_line(NOW - 5)], cache=NOW)       # cache ending now is not warm
        snap, stalls = watcher.snapshot(self.p, self.kc, self.settings(), self.state(), NOW)
        self.assertEqual((snap.active_stalled, snap.active_can_spend, snap.any_warm_cache, stalls),
                         (False, False, False, []))


# ------------------------------------------------------------------------------- switching and continuing

class SwitchTests(WatcherTestCase):
    def test_early_move_switches_without_typing(self):
        self.write_acct("kz@example.com", 96, RESET, 20, WEEK)
        self.add_session("busy", [answer_line(NOW - 3)])
        self.cmux.add_pane(SURF_A)
        lines = self.tick(NOW)
        self.assertEqual(self.live_uuid(), PERS)
        st = self.state()
        self.assertEqual((st.active, st.last_switch["reason"], st.continue_queue), ("pers", "early-5h", []))
        self.assertIn("switched from kz to pers (early-5h)", lines)
        for later in (NOW + 35, NOW + 80, NOW + 200):
            self.tick(later)
        self.assertEqual(self.cmux.pane_calls(), [])
        self.assertEqual(self.cmux.notes(), [])
        self.assertNoTokens("\n".join(lines))

    def test_wall_switch_queues_continue_after_35s(self):
        transcript = self.add_stalled("s1")
        self.tick(NOW)
        self.assertEqual(self.live_uuid(), PERS)
        st = self.state()
        self.assertEqual(st.last_switch["reason"], "wall")
        self.assertEqual(st.continue_queue, [{"surface": SURF_A, "transcript": transcript, "session_id": "s1",
                                              "at": STALL_AT, "due": NOW + 35, "tries": 0}])
        self.assertEqual(st.notified["cont:s1:%d" % STALL_AT], NOW)
        self.assertEqual(self.cmux.pane_calls(), [])

    def test_continue_is_typed_only_when_due(self):
        self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        self.tick(NOW)
        self.tick(NOW + 34)
        self.assertEqual(self.cmux.pane_calls(), [])
        lines = self.tick(NOW + 35)
        self.assertEqual([c for c in self.cmux.pane_calls() if c[0] != "screen"],
                         [("text", SURF_A, "continue"), ("key", SURF_A, "enter")])
        (entry,) = self.state().continue_queue
        self.assertEqual((entry["tries"], entry["due"]), (1, NOW + 80))
        self.assertIn("typed continue into session s1 (try 1)", lines)

    def test_resumed_pane_is_dropped_from_queue(self):
        transcript = self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        self.tick(NOW)
        self.tick(NOW + 35)
        self.append(transcript, user_line(NOW + 36), answer_line(NOW + 40))
        self.tick(NOW + 80)
        self.assertEqual(self.state().continue_queue, [])
        self.assertEqual(self.cmux.entered(), [SURF_A])
        self.assertEqual(self.cmux.notes(), [])

    def test_resumed_before_the_first_try_nothing_is_typed(self):
        transcript = self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        self.tick(NOW)
        self.append(transcript, user_line(NOW + 20), answer_line(NOW + 25))
        self.tick(NOW + 35)
        self.assertEqual((self.state().continue_queue, self.cmux.pane_calls()), ([], []))

    def test_second_try_then_notification(self):
        self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        self.tick(NOW)
        self.tick(NOW + 35)
        self.tick(NOW + 80)
        self.assertEqual(self.cmux.entered(), [SURF_A, SURF_A])
        self.assertEqual(self.state().continue_queue[0]["tries"], 2)
        self.tick(NOW + 125)
        self.assertEqual(self.cmux.notes(), ["A pane did not continue after two tries"])
        self.assertEqual(self.state().continue_queue, [])
        for later in (NOW + 200, NOW + 400, NOW + 1000):            # queued at most once
            self.tick(later)
        self.assertEqual(self.cmux.entered(), [SURF_A, SURF_A])
        self.assertEqual(len(self.cmux.notes()), 1)

    def test_session_no_longer_stalled_is_dropped_without_typing(self):
        transcript = self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        self.tick(NOW)
        other_error = {"type": "assistant", "isApiErrorMessage": True, "error": "server_error",
                       "timestamp": iso(NOW + 10)}
        self.append(transcript, user_line(NOW + 9, "go"), other_error)    # not answered, but not a limit stop
        self.tick(NOW + 35)
        self.assertEqual((self.state().continue_queue, self.cmux.pane_calls()), ([], []))

    def queued_earlier(self, transcript, at, due=NOW, tries=1):
        """pers in use since NOW - 100 (chosen by hand); s1 already has a queue entry for its stop at `at`."""
        self.sign_in("pers")
        self.edit_state(lambda st: (
            setattr(st, "last_switch", {"at": NOW - 100, "to": "pers"}),
            setattr(st, "hold_back", True),
            st.notified.update({"cont:s1:%d" % at: NOW - 100}),
            st.continue_queue.append({"surface": SURF_A, "transcript": transcript, "session_id": "s1",
                                      "at": at, "due": due, "tries": tries})))

    def test_a_newer_stop_of_the_same_session_moves_the_entry_and_keeps_its_tries(self):
        transcript = self.add_stalled("s1")                          # its stop now: STALL_AT
        self.cmux.add_pane(SURF_A)
        self.queued_earlier(transcript, STALL_AT - 500)
        self.tick(NOW)
        (entry,) = self.state().continue_queue
        self.assertEqual((entry["at"], entry["tries"], entry["due"]), (STALL_AT, 2, NOW + 45))
        self.assertIn("cont:s1:%d" % STALL_AT, self.state().notified)
        self.assertEqual(self.cmux.entered(), [SURF_A])

    def test_an_older_stop_than_the_queued_one_is_dropped_without_typing(self):
        transcript = self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        self.queued_earlier(transcript, STALL_AT + 50)
        self.tick(NOW)
        self.assertEqual((self.state().continue_queue, self.cmux.pane_calls(), self.cmux.notes()), ([], [], []))

    def test_continue_answered_by_a_new_limit_stop_is_tried_twice_then_told(self):
        transcript = self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        clock = [NOW]
        # Each Enter is answered at once by a new stop from kz, the account just left (rule 1: kz).
        self.cmux.on_enter = lambda surface: self.append(
            transcript, user_line(clock[0]), stall_line(clock[0] + 1, RESET))
        for at in range(NOW, NOW + 301, 5):
            clock[0] = at
            self.tick(at)
        self.assertEqual(self.cmux.entered(), [SURF_A, SURF_A])
        self.assertEqual(self.cmux.notes(), ["A pane did not continue after two tries"])
        self.assertEqual(self.state().continue_queue, [])
        self.assertEqual(self.live_uuid(), PERS)

    def test_a_session_with_an_entry_is_not_queued_again_by_stragglers_or_a_switch(self):
        transcript = self.add_session("s1", [stall_line(STALL_AT, RESET + 7)])   # nobody's: a straggler
        self.cmux.add_pane(SURF_A)
        self.queued_earlier(transcript, STALL_AT - 500, due=NOW + 1000)
        self.tick(NOW)
        self.assertEqual([e["session_id"] for e in self.state().continue_queue], ["s1"])
        self.assertNotIn("cont:s1:%d" % STALL_AT, self.state().notified)
        self.add_session("s2", [stall_line(NOW + 1, RESET + 999)], surface=SURF_B)   # pers's own wall
        self.tick(NOW + 5)
        self.assertEqual(self.live_uuid(), KZ)
        self.assertEqual(sorted(e["session_id"] for e in self.state().continue_queue), ["s1", "s2"])

    def test_session_gone_from_the_bar_is_dropped_without_typing(self):
        self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        self.tick(NOW)
        (self.p.bar_dir / "sess" / "s1").unlink()
        lines = self.tick(NOW + 35)
        self.assertEqual((self.state().continue_queue, self.cmux.pane_calls(), self.cmux.notes()), ([], [], []))
        self.assertIn("session s1 has no current record; nothing typed", lines)

    def test_session_superseded_in_its_pane_is_never_typed_into(self):
        self.add_stalled("s1", surface=SURF_A)
        self.cmux.add_pane(SURF_A)
        self.tick(NOW)
        self.add_session("s2", [answer_line(NOW + 20)], surface=SURF_A, seen=NOW + 20)   # /clear, /resume, new claude
        lines = self.tick(NOW + 35)
        self.assertEqual((self.state().continue_queue, self.cmux.pane_calls(), self.cmux.notes()), ([], [], []))
        self.assertIn("another session is in the pane of session s1 now; nothing typed", lines)

    def test_superseded_session_is_not_queued_by_a_switch(self):
        self.add_stalled("s1", surface=SURF_A, seen=NOW - 50)
        self.add_session("s2", [answer_line(NOW - 3)], surface=SURF_A, seen=NOW)
        self.add_stalled("s3", surface=SURF_B)
        self.cmux.add_pane(SURF_A)
        self.cmux.add_pane(SURF_B)
        self.tick(NOW)
        self.assertEqual(self.live_uuid(), PERS)                     # its stop still counts as kz's wall
        self.assertEqual([e["session_id"] for e in self.state().continue_queue], ["s3"])
        for later in (NOW + 35, NOW + 100):
            self.tick(later)
        self.assertEqual(set(self.cmux.entered()), {SURF_B})        # s3 twice (it stays stalled), A never
        self.assertNotIn(("screen", SURF_A), self.cmux.calls)

    def test_superseded_session_is_not_queued_as_a_straggler(self):
        self.sign_in("pers")
        self.edit_state(lambda st: setattr(st, "last_switch", {"at": NOW - 10, "to": "pers"}))
        self.add_session("late", [stall_line(NOW - 5, RESET)], surface=SURF_B, seen=NOW - 4)
        self.add_session("new", [answer_line(NOW - 1)], surface=SURF_B, seen=NOW)
        self.cmux.add_pane(SURF_B)
        self.tick(NOW)
        self.assertEqual(self.state().continue_queue, [])
        self.tick(NOW + 40)
        self.assertEqual((self.state().continue_queue, self.cmux.pane_calls()), ([], []))
        self.assertEqual(self.state().out_until, {"kz": RESET})

    def test_superseded_session_is_not_queued_after_its_reset(self):
        self.add_stalled("s1", surface=SURF_A)
        self.add_session("s2", [answer_line(NOW + 100)], surface=SURF_A, seen=NOW + 100)
        self.cmux.add_pane(SURF_A)
        self.tick(RESET + 60)
        self.assertEqual(self.state().continue_queue, [])
        self.tick(RESET + 95)
        self.assertEqual((self.state().continue_queue, self.cmux.pane_calls()), ([], []))

    def test_two_sessions_seen_at_the_same_time_in_one_pane_are_both_left_alone(self):
        self.add_stalled("s1", surface=SURF_A, seen=NOW)
        self.add_session("s2", [answer_line(NOW - 1)], surface=SURF_A, seen=NOW)   # which one is there: unknown
        self.cmux.add_pane(SURF_A)
        self.tick(NOW)
        self.assertEqual(self.live_uuid(), PERS)
        self.assertEqual(self.state().continue_queue, [])
        self.tick(NOW + 35)
        self.assertEqual(self.cmux.pane_calls(), [])

    def test_continue_is_held_while_the_account_in_use_is_out(self):
        self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        self.tick(NOW)                                               # wall switch to pers
        self.edit_state(lambda st: st.out_until.update({"pers": NOW + 45}))
        self.tick(NOW + 35)
        (entry,) = self.state().continue_queue
        self.assertEqual((entry["tries"], entry["due"]), (0, NOW + 50))
        self.write_acct("pers@example.com", 100, NOW + 60, 5, WEEK + 3000)   # a window at 100 %
        self.tick(NOW + 50)
        (entry,) = self.state().continue_queue
        self.assertEqual((entry["tries"], entry["due"]), (0, NOW + 65))
        self.assertEqual(self.cmux.entered(), [])
        self.write_acct("pers@example.com", 10, RESET + 3000, 5, WEEK + 3000)
        self.tick(NOW + 65)
        self.assertEqual(self.cmux.entered(), [SURF_A])

    def test_continue_is_held_while_the_account_in_use_can_spend(self):
        self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        self.tick(NOW)                                               # wall switch to pers
        self.edit_settings(lambda s: setattr(s, "lock", "pers"))    # stays on pers, types as usual
        self.write_claude_json({"oauthAccount": PERS_ID, "cachedExtraUsageDisabledReason": None})
        lines = self.tick(NOW + 125)                                 # believed 120 s after the switch
        (entry,) = self.state().continue_queue
        self.assertEqual((entry["tries"], entry["due"]), (0, NOW + 140))
        self.assertEqual(self.cmux.pane_calls(), [])
        self.assertIn("continue for session s1 held: pers can spend paid credits", lines)
        self.write_claude_json({"oauthAccount": PERS_ID, "cachedExtraUsageDisabledReason": "out_of_credits"})
        self.tick(NOW + 140)
        self.assertEqual(self.cmux.entered(), [SURF_A])

    def test_continue_is_not_held_by_a_can_spend_reading_right_after_the_switch(self):
        self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        self.tick(NOW)                                               # wall switch to pers
        self.write_claude_json({"oauthAccount": PERS_ID, "cachedExtraUsageDisabledReason": None})
        lines = self.tick(NOW + 35)                                  # a late answer of kz wrote the flag back
        self.assertEqual(self.cmux.entered(), [SURF_A])
        self.assertFalse([l for l in lines if "held" in l])
        self.assertEqual((self.paused("pers"), self.cmux.notes()), ("", []))

    def test_menu_that_stays_open_drops_and_notifies(self):
        self.add_stalled("s1")
        self.cmux.add_pane(SURF_A, menu=True)
        self.tick(NOW)
        self.tick(NOW + 35)
        self.assertEqual(self.cmux.notes(), ["Could not continue a pane: the limit menu did not close"])
        self.assertNotIn(("key", SURF_A, "enter"), self.cmux.calls)
        self.assertEqual(self.state().continue_queue, [])
        self.tick(NOW + 100)
        self.assertEqual(len(self.cmux.notes()), 1)

    def test_text_in_the_input_line_is_never_typed_over(self):
        self.add_stalled("s1")
        self.cmux.add_pane(SURF_A, text="half a sentence")
        self.tick(NOW)
        self.tick(NOW + 35)
        self.assertEqual([c for c in self.cmux.pane_calls() if c[0] != "screen"], [])
        self.assertEqual(self.cmux.notes(), ["Could not continue a pane: its input line is not empty"])
        self.assertEqual(self.state().continue_queue, [])

    def test_gone_pane_drops_and_notifies(self):
        self.add_stalled("s1")
        self.tick(NOW)
        self.tick(NOW + 35)                                          # the fake knows no such pane
        self.assertEqual(self.cmux.notes(), ["Could not continue a pane: the pane is gone or cmux failed"])
        self.assertEqual(self.state().continue_queue, [])

    def test_working_pane_is_looked_at_again_in_15s(self):
        self.add_stalled("s1")
        self.cmux.add_pane(SURF_A, working=True)
        self.tick(NOW)
        self.tick(NOW + 35)
        (entry,) = self.state().continue_queue
        self.assertEqual((entry["tries"], entry["due"]), (0, NOW + 50))
        self.assertEqual(self.cmux.entered(), [])
        self.cmux.panes[SURF_A]["working"] = False
        self.tick(NOW + 50)
        self.assertEqual(self.cmux.entered(), [SURF_A])

    def test_typing_uses_the_pane_the_session_is_in_now(self):
        self.add_stalled("s1", surface=SURF_A)
        self.cmux.add_pane(SURF_A)
        self.cmux.add_pane(SURF_B)
        self.tick(NOW)
        self.add_stalled("s1", surface=SURF_B)                       # resumed in another pane
        self.tick(NOW + 35)
        self.assertEqual(self.cmux.entered(), [SURF_B])
        self.assertNotIn(("screen", SURF_A), self.cmux.calls)

    def test_stall_sets_out_until_from_transcript(self):
        self.add_stalled("s1")
        self.tick(NOW)
        self.assertEqual(self.state().out_until, {"kz": 1796836200})

    def test_stall_without_reset_time_is_out_one_hour(self):
        self.add_session("s1", [user_line(STALL_AT - 1, "go"), stall_line(STALL_AT, resets_at=None)])
        self.tick(NOW)
        self.assertEqual(self.state().out_until, {"kz": STALL_AT + 3600})   # an hour from the stop
        self.assertEqual(self.live_uuid(), PERS)
        for later in (NOW + 5, NOW + 600):
            self.tick(later)
        self.assertEqual(self.state().out_until, {"kz": STALL_AT + 3600})

    def test_stall_without_reset_time_never_pushes_the_end_later(self):
        self.edit_settings(lambda s: setattr(s, "lock", "kz"))      # stays on kz, the stop stays its own
        self.add_session("s1", [stall_line(STALL_AT, resets_at=None)])
        self.tick(NOW)
        self.assertEqual(self.state().out_until, {"kz": STALL_AT + 3600})
        state_file = self.p.home / store.STATE_FILE
        mtime = os.stat(state_file).st_mtime_ns
        for later in (NOW + 5, NOW + 60, NOW + 600):
            self.assertEqual(self.tick(later), [])
        self.assertEqual(os.stat(state_file).st_mtime_ns, mtime)   # quiet ticks do not rewrite it
        self.assertEqual(self.state().out_until, {"kz": STALL_AT + 3600})
        after = [self.tick(at) for at in (STALL_AT + 3600, STALL_AT + 3605, STALL_AT + 4000)]
        self.assertEqual(sum(lines.count("back from a limit: kz") for lines in after), 1)
        self.assertEqual(self.state().out_until, {})

    def test_old_stall_from_before_the_switch_does_not_trigger_again(self):
        self.add_stalled("s1")
        self.tick(NOW)
        self.assertEqual(self.live_uuid(), PERS)
        for later in (NOW + 1, NOW + 5, NOW + 20):
            self.tick(later)
        self.assertEqual(self.live_uuid(), PERS)
        self.assertEqual(len(self.switches()), 1)
        self.assertEqual(len(self.state().continue_queue), 1)

    def test_old_stall_without_reset_time_does_not_trigger_again_either(self):
        self.add_session("s1", [stall_line(STALL_AT, resets_at=None)])
        self.tick(NOW)
        self.tick(NOW + 5)
        self.assertEqual((self.live_uuid(), len(self.switches())), (PERS, 1))

    def test_stall_after_the_switch_with_the_previous_accounts_reset_is_a_straggler(self):
        self.sign_in("pers")
        self.edit_state(lambda st: setattr(st, "last_switch", {"at": NOW - 10, "from": "kz", "to": "pers",
                                                               "reason": "wall"}))
        transcript = self.add_session("late", [user_line(NOW - 6, "go"), stall_line(NOW - 5, RESET)], surface=SURF_B)
        self.cmux.add_pane(SURF_B)
        self.tick(NOW)
        st = self.state()
        self.assertEqual(self.live_uuid(), PERS)                    # not the new account's wall
        self.assertEqual(st.out_until, {"kz": RESET})               # the previous account is out
        self.assertEqual(st.continue_queue, [{"surface": SURF_B, "transcript": transcript, "session_id": "late",
                                              "at": NOW - 5, "due": NOW + 30, "tries": 0}])
        self.assertEqual(self.cmux.notes(), [])
        self.tick(NOW + 30)
        self.assertEqual(self.cmux.entered(), [SURF_B])

    def test_stall_matching_the_previous_accounts_out_until_is_a_straggler(self):
        (self.p.bar_dir / "acct" / "kz@example.com").unlink()     # no reset on record: rule 2 decides
        self.sign_in("pers")
        self.edit_state(lambda st: (setattr(st, "last_switch", {"at": NOW - 10, "to": "pers"}),
                                    st.out_until.update({"kz": RESET + 5})))
        self.add_session("late", [stall_line(NOW - 5, RESET + 5)], surface=SURF_B)
        self.tick(NOW)
        self.assertEqual((self.live_uuid(), len(self.state().continue_queue)), (PERS, 1))

    def test_a_new_stall_of_the_active_account_is_its_wall(self):
        self.sign_in("pers")
        self.edit_state(lambda st: setattr(st, "last_switch", {"at": NOW - 600, "to": "pers"}))
        self.add_session("p1", [stall_line(NOW - 5, RESET + 999)])
        self.tick(NOW)
        self.assertEqual(self.live_uuid(), KZ)
        self.assertEqual(self.state().out_until, {"pers": RESET + 999})

    def test_hand_switch_records_the_switch_and_waits_35s_before_continuing(self):
        self.kc.items[LIVE] = {"claudeAiOauth": login(PERS, "pers")}   # /login done by hand
        self.write_claude_json({"oauthAccount": PERS_ID})
        self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        lines = self.tick(NOW)
        st = self.state()
        self.assertEqual(st.active, "pers")
        self.assertEqual(st.last_switch, {"at": NOW, "from": "kz", "to": "pers", "reason": "hand-login"})
        self.assertEqual(self.switch_log(), [st.last_switch])
        self.assertTrue((self.p.bar_dir / "sess" / "s1.stale").exists())
        self.assertEqual([(e["session_id"], e["due"]) for e in st.continue_queue], [("s1", NOW + 35)])
        self.assertIn("adopted the hand login of pers (known account)", lines)
        self.tick(NOW + 34)
        self.assertEqual(self.cmux.pane_calls(), [])
        self.tick(NOW + 35)
        self.assertEqual(self.cmux.entered(), [SURF_A])

    def test_no_typing_within_35s_of_a_switch_even_for_an_entry_that_is_due(self):
        transcript = self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        self.sign_in("pers")
        self.edit_state(lambda st: (setattr(st, "last_switch", {"at": NOW - 5, "to": "pers"}),
                                    st.notified.update({"cont:s1:%d" % STALL_AT: NOW - 100}),
                                    st.continue_queue.append({"surface": SURF_A, "transcript": transcript,
                                                              "session_id": "s1", "at": STALL_AT, "due": NOW - 20,
                                                              "tries": 1})))
        self.tick(NOW)
        self.assertEqual(self.cmux.pane_calls(), [])
        self.assertEqual(self.state().continue_queue[0]["due"], NOW + 30)

    def test_session_outside_cmux_is_notified_once(self):
        self.add_stalled("s1", surface="")
        self.add_stalled("s2", surface="")
        self.tick(NOW)
        self.tick(NOW + 5)
        self.tick(NOW + 60)
        self.assertEqual(self.cmux.notes(), ["A session outside cmux is waiting: type continue"])
        st = self.state()
        self.assertEqual(st.continue_queue, [])
        self.assertIn("cont:s1:%d" % STALL_AT, st.notified)
        self.assertIn("cont:s2:%d" % STALL_AT, st.notified)

    def test_locked_account_at_limit_notifies_once(self):
        self.edit_settings(lambda s: setattr(s, "lock", "kz"))
        self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        for at in (NOW, NOW + 5, NOW + 60):
            self.tick(at)
        self.assertEqual(self.cmux.notes(), ["Locked account kz is at its limit"])
        self.assertEqual(self.live_uuid(), KZ)
        self.assertEqual(self.state().continue_queue, [])
        self.assertEqual(self.cmux.pane_calls(), [])

    def test_locked_accounts_pane_still_stalled_after_its_reset_is_continued(self):
        self.edit_settings(lambda s: setattr(s, "lock", "kz"))
        self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        self.tick(NOW)
        self.tick(RESET + 60)
        self.assertEqual([(e["session_id"], e["due"]) for e in self.state().continue_queue], [("s1", RESET + 95)])
        self.tick(RESET + 95)
        self.assertEqual(self.cmux.entered(), [SURF_A])
        self.assertEqual(self.live_uuid(), KZ)

    def test_all_out_notifies_once_then_back(self):
        self.write_acct("pers@example.com", 100, NOW + 600, 30, WEEK)
        self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        self.tick(NOW)
        self.tick(NOW + 5)
        self.assertEqual(self.cmux.notes(), ["All accounts are out. First back: pers at %s" % hhmm(NOW + 600)])
        self.assertEqual(self.live_uuid(), KZ)
        self.tick(NOW + 600)                                         # pers's window rolled over
        self.assertEqual(self.live_uuid(), PERS)
        self.assertEqual(self.cmux.notes()[1:], ["pers is back"])
        st = self.state()
        self.assertNotIn("all-out", st.notified)
        self.assertEqual([(e["session_id"], e["due"]) for e in st.continue_queue], [("s1", NOW + 635)])

    def test_all_out_then_the_active_account_resets_and_its_panes_are_continued(self):
        self.edit_settings(lambda s: setattr(store.account(s, "pers"), "paused", "manual"))
        self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        self.tick(NOW)
        self.assertEqual(self.cmux.notes(), ["All accounts are out. First back: kz at %s" % hhmm(RESET)])
        self.tick(RESET + 1)
        self.assertEqual(self.cmux.notes()[1:], ["kz is back"])
        st = self.state()
        self.assertEqual((st.out_until, st.continue_queue), ({}, []))
        self.assertNotIn("all-out", st.notified)
        self.tick(RESET + 59)
        self.assertEqual(self.state().continue_queue, [])            # Claude Code normally carries on by itself
        self.tick(RESET + 60)
        self.assertEqual([(e["session_id"], e["due"]) for e in self.state().continue_queue], [("s1", RESET + 95)])
        self.tick(RESET + 95)
        self.assertEqual(self.cmux.entered(), [SURF_A])
        self.assertEqual(self.live_uuid(), KZ)

    def test_all_out_from_the_numbers_alone_then_back_once_and_out_again(self):
        self.write_acct("kz@example.com", 100, NOW + 600, 20, WEEK)
        self.write_acct("pers@example.com", 100, NOW + 900, 5, WEEK + 3000)
        self.tick(NOW)
        self.assertEqual(self.cmux.notes(), ["All accounts are out. First back: kz at %s" % hhmm(NOW + 600)])
        self.tick(NOW + 600)                                         # kz's window rolled over; no out_until expired
        self.tick(NOW + 605)
        self.assertEqual(self.cmux.notes()[1:], ["kz is back"])
        self.assertNotIn("all-out", self.state().notified)
        self.assertEqual(self.live_uuid(), KZ)
        self.write_acct("kz@example.com", 100, NOW + 5000, 20, WEEK)
        self.tick(NOW + 700)
        self.assertEqual(self.cmux.notes()[2:], ["All accounts are out. First back: pers at %s" % hhmm(NOW + 900)])

    def test_hand_login_to_an_account_marked_out_is_not_bounced(self):
        self.sign_in("pers")
        self.write_acct("kz@example.com", 100, RESET, 100, WEEK)    # last seen at its limits
        self.edit_state(lambda st: st.out_until.update({"kz": WEEK}))
        self.kc.items[LIVE] = {"claudeAiOauth": login(KZ, "kz")}    # the owner signs in to kz by hand
        self.write_claude_json({"oauthAccount": KZ_ID})
        self.tick(NOW)
        st = self.state()
        self.assertEqual(st.active, "kz")
        self.assertNotIn("kz", st.out_until)
        self.assertFalse((self.p.bar_dir / "acct" / "kz@example.com").exists())
        for later in (NOW + 5, NOW + 60, NOW + 700):
            self.tick(later)
        self.assertEqual(self.live_uuid(), KZ)
        self.assertEqual(len(self.switches()), 1)                   # only the hand login
        self.add_session("s1", [user_line(NOW + 800, "go"), stall_line(NOW + 801, WEEK)])   # really at its limit
        self.tick(NOW + 805)
        self.assertEqual(self.state().out_until.get("kz"), WEEK)
        self.assertEqual(self.live_uuid(), PERS)
        self.assertEqual(self.state().last_switch["reason"], "wall")

    def test_first_back_more_than_a_day_away_shows_the_weekday(self):
        self.write_acct("pers@example.com", 30, RESET, 100, NOW + 3 * DAY)
        self.add_stalled("s1")
        self.tick(NOW)
        self.assertEqual(self.cmux.notes(), ["All accounts are out. First back: kz at %s" % hhmm(RESET)])
        self.edit_state(lambda st: (st.notified.pop("all-out"), st.out_until.update({"kz": NOW + 2 * DAY})))
        self.tick(NOW + 5)
        self.assertEqual(self.cmux.notes()[1],
                         "All accounts are out. First back: kz at %s"
                         % time.strftime("%a %H:%M", time.localtime(NOW + 2 * DAY)))


# ------------------------------------------------------------------------------- swap errors

class SwapErrorTests(WatcherTestCase):
    def setUp(self):
        super().setUp()
        self.write_acct("kz@example.com", 96, RESET, 20, WEEK)       # an early move is due

    def renewing(self, on=True):
        lock = self.p.claude_dir / swap.REFRESH_LOCK
        if on:
            lock.write_text("")
        elif lock.exists():
            lock.unlink()

    def test_retryable_swap_error_is_silent(self):
        self.renewing()
        lines = self.tick(NOW)
        self.assertEqual(self.cmux.notes(), [])
        self.assertEqual((self.live_uuid(), self.paused("pers")), (KZ, ""))
        self.assertEqual(self.state().notified["retry-since:pers"], NOW)
        self.assertIn("switch to pers not done, trying again: Claude Code is renewing its login; try again later",
                      lines)

    def test_retryable_swap_error_for_300s_notifies_once(self):
        self.renewing()
        for at in (NOW, NOW + 150, NOW + 299):
            self.tick(at)
        self.assertEqual(self.cmux.notes(), [])
        self.tick(NOW + 300)
        self.tick(NOW + 305)
        self.assertEqual(self.cmux.notes(), [
            "Switching to pers keeps failing: Claude Code is renewing its login; try again later"])
        self.renewing(False)
        self.tick(NOW + 310)
        self.assertEqual(self.live_uuid(), PERS)
        self.assertFalse([k for k in self.state().notified if k.startswith("retry")])

    def test_retry_clock_starts_again_when_no_switch_is_wanted_any_more(self):
        self.renewing()
        self.tick(NOW)
        self.write_acct("kz@example.com", 50, RESET, 20, WEEK)       # no longer due
        self.tick(NOW + 100)
        self.assertFalse([k for k in self.state().notified if k.startswith("retry")])
        self.write_acct("kz@example.com", 96, RESET, 20, WEEK)
        self.tick(NOW + 400)
        self.assertEqual((self.state().notified["retry-since:pers"], self.cmux.notes()), (NOW + 400, []))

    def test_failed_swap_pauses_target_and_notifies(self):
        del self.kc.items[(PARK_SERVICE, PERS)]
        lines = self.tick(NOW)
        self.assertEqual(self.paused("pers"), "failing")
        self.assertEqual(self.cmux.notes(), ["Switch to pers failed"])
        self.assertEqual(self.live_uuid(), KZ)
        self.assertIn("switch to pers failed: pers has no usable parked login; sign in again (acct login pers)", lines)
        self.tick(NOW + 5)
        self.assertEqual(len(self.cmux.notes()), 1)

    def test_unknown_account_from_the_swap_is_handled_like_a_failed_swap(self):
        with mock.patch.object(swap, "switch_to", side_effect=store.UnknownAccount("unknown account: pers")):
            self.tick(NOW)
        self.assertEqual((self.paused("pers"), self.cmux.notes()), ("failing", ["Switch to pers failed"]))


# ------------------------------------------------------------------------------- paid usage

class PaidUsageTests(WatcherTestCase):
    def can_spend(self, ident=KZ_ID, reason=None):
        self.write_claude_json({"oauthAccount": ident, "cachedExtraUsageDisabledReason": reason})

    def test_paid_usage_pauses_and_notifies_once(self):
        self.can_spend()
        self.tick(NOW)
        self.assertEqual(self.live_uuid(), PERS)
        self.assertEqual(self.paused("kz"), "paid-usage")
        self.assertEqual(self.state().last_switch["reason"], "paid-usage")
        self.tick(NOW + 5)
        self.tick(NOW + 60)
        self.assertEqual(self.cmux.notes(), ["kz can spend paid credits: taken out of automatic use (acct resume kz)"])

    def test_pause_is_saved_before_a_failing_swap(self):
        self.can_spend()
        seen = []
        real_switch_to = swap.switch_to

        def look_at_disk_first(*args, **kwargs):
            seen.append(store.account(store.load_settings(self.p), "kz").paused)
            return real_switch_to(*args, **kwargs)

        def parked_pers_unreadable(service, account):
            if (service, account) == (PARK_SERVICE, PERS):
                raise KeychainError("reading keychain service %r failed (simulated)" % service)
        self.kc.before_read = parked_pers_unreadable
        with mock.patch.object(swap, "switch_to", side_effect=look_at_disk_first):
            lines = self.tick(NOW)
        self.assertEqual(seen, ["paid-usage"])                       # on disk before the swap began
        self.assertEqual(self.paused("kz"), "paid-usage")            # and still after it failed
        self.assertEqual(self.live_uuid(), KZ)
        self.assertIn("switch to pers not done, trying again: the parked login of pers could not be read; "
                      "try again later", lines)

    def test_pause_stays_when_the_swap_fails_for_good(self):
        self.can_spend()
        del self.kc.items[(PARK_SERVICE, PERS)]
        self.tick(NOW)
        self.assertEqual((self.paused("kz"), self.paused("pers")), ("paid-usage", "failing"))
        self.assertEqual(self.cmux.notes(), ["kz can spend paid credits: taken out of automatic use (acct resume kz)",
                                             "Switch to pers failed"])

    def test_two_accounts_that_can_spend_do_not_flip_back(self):
        self.can_spend()
        self.tick(NOW)
        self.can_spend(PERS_ID)                                      # pers can spend as well
        self.tick(NOW + 5)
        self.tick(NOW + 700)
        self.assertEqual(self.live_uuid(), PERS)
        self.assertEqual((self.paused("kz"), self.paused("pers")), ("paid-usage", "paid-usage"))
        self.assertEqual(len(self.switches()), 1)
        self.assertEqual(self.cmux.notes(), [
            "kz can spend paid credits: taken out of automatic use (acct resume kz)",
            "pers can spend paid credits: taken out of automatic use (acct resume pers)"])

    def test_resumed_account_that_still_can_spend_is_paused_and_told_again(self):
        self.edit_settings(lambda s: setattr(store.account(s, "pers"), "paused", "manual"))
        self.can_spend()
        self.tick(NOW)                                               # no target: stays, paused
        self.assertEqual((self.live_uuid(), self.paused("kz")), (KZ, "paid-usage"))
        self.edit_settings(lambda s: setattr(store.account(s, "kz"), "paused", ""))   # acct resume kz
        self.tick(NOW + 5)
        self.assertEqual(self.paused("kz"), "paid-usage")
        self.assertEqual(len(self.cmux.notes()), 2)

    def test_locked_account_that_can_spend_notifies_once(self):
        self.edit_settings(lambda s: setattr(s, "lock", "kz"))
        self.can_spend()
        self.tick(NOW)
        self.tick(NOW + 5)
        self.assertEqual(self.cmux.notes(), ["Locked account kz can spend paid credits"])
        self.assertEqual((self.live_uuid(), self.paused("kz")), (KZ, ""))

    def test_auto_off_account_that_can_spend_notifies_once_and_again_after_it_stopped(self):
        self.edit_settings(lambda s: setattr(s, "auto", False))
        self.can_spend()
        self.tick(NOW)
        self.tick(NOW + 5)
        self.assertEqual(self.cmux.notes(), ["kz can spend paid credits (automatic switching is off)"])
        self.can_spend(reason="out_of_credits")
        self.tick(NOW + 10)
        self.assertNotIn("can-spend:kz", self.state().notified)
        self.can_spend()
        self.tick(NOW + 15)
        self.assertEqual(len(self.cmux.notes()), 2)
        self.assertEqual((self.live_uuid(), self.paused("kz")), (KZ, ""))


# ------------------------------------------------------------------------------- logins, adoption, version

class LoginTests(WatcherTestCase):
    def ends_in(self, name, ends):
        uuid = {"kz": KZ, "pers": PERS}[name]
        self.kc.items[(PARK_SERVICE, uuid)]["claudeAiOauth"]["refreshTokenExpiresAt"] = ends * 1000

    def test_login_expiry_notifications_fire_once_each(self):
        ends = NOW + 6 * DAY
        self.ends_in("pers", ends)
        date = time.strftime("%Y-%m-%d %H:%M", time.localtime(ends))
        self.tick(NOW)
        self.tick(NOW + 60)
        self.assertEqual(self.cmux.notes(), ["Login of pers ends in 6 days (%s): acct login pers" % date])
        self.tick(ends - DAY)
        self.tick(ends - DAY + 60)
        self.assertEqual(self.cmux.notes()[1:], ["Login of pers ends in 1 day (%s): acct login pers" % date])
        self.tick(ends)
        self.tick(ends + 60)
        self.assertEqual(self.cmux.notes()[2:], ["Re-login needed: pers (acct login pers)"])
        st = self.state()
        self.assertEqual(st.relogin, ["pers"])
        for key in ("login7:pers:%d" % ends, "login2:pers:%d" % ends, "relogin:pers:%d" % ends):
            self.assertIn(key, st.notified)
        self.ends_in("pers", ends + 30 * DAY)                        # acct login pers
        self.tick(ends + 120)
        self.assertEqual(self.state().relogin, [])
        self.assertEqual(len(self.cmux.notes()), 3)

    def test_login_first_seen_two_days_before_its_end_is_told_once(self):
        ends = NOW + DAY + 3600
        self.ends_in("pers", ends)
        self.tick(NOW)
        self.tick(NOW + 60)
        self.assertEqual(len(self.cmux.notes()), 1)
        self.assertTrue(self.cmux.notes()[0].startswith("Login of pers ends in 2 days ("))

    def test_relogin_account_is_not_switched_to(self):
        self.ends_in("pers", NOW - 1)
        self.write_acct("kz@example.com", 96, RESET, 20, WEEK)
        self.tick(NOW)
        self.assertEqual((self.live_uuid(), self.state().relogin), (KZ, ["pers"]))


class AdoptionTests(WatcherTestCase):
    def test_adopting_a_new_account_announces_it(self):
        self.kc.items[LIVE] = {"claudeAiOauth": login(NEW, "new")}
        self.write_claude_json({"oauthAccount": NEW_ID})
        self.tick(NOW)
        s, st = self.settings(), self.state()
        self.assertEqual([a.name for a in s.accounts], ["kz", "pers", "new"])
        self.assertEqual(st.last_switch, {"at": NOW, "from": "kz", "to": "new", "reason": "hand-login"})
        self.assertEqual(self.cmux.notes(), ["New account new added last"])

    def test_adoption_keeps_its_books_through_the_code_acct_use_shares(self):
        self.kc.items[LIVE] = {"claudeAiOauth": login(PERS, "pers")}
        self.write_claude_json({"oauthAccount": PERS_ID})
        with mock.patch.object(swap, "record_hand_login", wraps=swap.record_hand_login) as record:
            self.tick(NOW)
        self.assertEqual(record.call_count, 1)
        self.assertEqual(record.call_args[0][3:], ("pers", "kz", NOW))

    def test_a_hand_login_releases_a_lock_held_on_another_account(self):
        self.edit_settings(lambda s: setattr(s, "lock", "kz"))
        self.kc.items[LIVE] = {"claudeAiOauth": login(PERS, "pers")}
        self.write_claude_json({"oauthAccount": PERS_ID})
        lines = self.tick(NOW)
        self.assertEqual((self.settings().lock, self.state().active), (None, "pers"))
        self.assertIn("lock on kz released: pers was signed in by hand", lines)
        self.assertEqual(self.cmux.notes(), ["Lock on kz released: you signed in to pers"])
        self.tick(NOW + 60)
        self.assertEqual(self.cmux.notes(), ["Lock on kz released: you signed in to pers"])
        self.assertNotIn("🔒", self.p.bar_conf.read_text(encoding="utf-8"))

    def test_a_hand_login_to_a_new_account_releases_the_lock_too(self):
        self.edit_settings(lambda s: setattr(s, "lock", "kz"))
        self.kc.items[LIVE] = {"claudeAiOauth": login(NEW, "new")}
        self.write_claude_json({"oauthAccount": NEW_ID})
        self.tick(NOW)
        self.assertIsNone(self.settings().lock)
        self.assertEqual(self.cmux.notes(), ["New account new added last",
                                             "Lock on kz released: you signed in to new"])

    def test_a_hand_login_to_the_locked_account_keeps_the_lock(self):
        self.edit_settings(lambda s: setattr(s, "lock", "pers"))
        self.kc.items[LIVE] = {"claudeAiOauth": login(PERS, "pers")}
        self.write_claude_json({"oauthAccount": PERS_ID})
        self.tick(NOW)
        self.assertEqual((self.settings().lock, self.state().active), ("pers", "pers"))
        self.assertEqual(self.cmux.notes(), [])

    def test_keychain_error_from_adoption_skips_the_rest_and_saves_what_changed(self):
        self.write_acct("kz@example.com", 96, RESET, 20, WEEK)       # would move early
        self.add_stalled("s1")

        def locked_keychain(service, account):
            if (service, account) == LIVE:
                raise KeychainError("reading keychain service %r failed (security exit 36)" % service)
        self.kc.before_read = locked_keychain
        lines = self.tick(NOW)
        self.assertIn("keychain: reading keychain service 'Claude Code-credentials' failed (security exit 36); "
                      "rest of the tick skipped", lines)
        st = self.state()
        self.assertEqual(st.notified.get("version-check-at"), NOW)  # the version check ran first and was saved
        self.assertEqual((st.active, st.out_until, st.continue_queue), ("kz", {}, []))
        self.assertEqual(self.kc.writes, [])
        self.assertFalse(self.p.bar_conf.exists())
        self.assertEqual(self.cmux.notes(), [])


class AutoOffTests(WatcherTestCase):
    """Ruling R24: with automatic switching off the watcher types nothing."""

    def setUp(self):
        super().setUp()
        self.edit_settings(lambda s: setattr(s, "auto", False))

    def run_ticks(self, start, seconds):
        lines = []
        for at in range(start, start + seconds, 5):
            lines += self.tick(at)
        return lines

    def test_a_pane_stopped_at_another_accounts_limit_gets_nothing(self):
        self.add_session("s1", [stall_line(NOW - 500, RESET + 3000)])    # pers's reset: a straggler
        self.cmux.add_pane(SURF_A)
        self.run_ticks(NOW, 120)
        self.assertEqual(self.cmux.pane_calls(), [])
        self.assertEqual(self.state().continue_queue, [])

    def test_a_pane_of_the_account_in_use_after_its_reset_gets_nothing(self):
        self.write_acct("kz@example.com", 100, NOW - 120, 20, WEEK)
        self.add_session("s1", [stall_line(NOW - 4000, NOW - 120)])
        self.cmux.add_pane(SURF_A)
        self.run_ticks(NOW, 120)
        self.assertEqual(self.cmux.pane_calls(), [])
        self.assertEqual(self.state().continue_queue, [])

    def test_a_queued_entry_is_dropped_untyped_and_queued_again_when_auto_is_back_on(self):
        self.edit_settings(lambda s: setattr(s, "auto", True))
        self.add_session("s1", [stall_line(NOW - 10, RESET + 3000)])     # due 35 s after its stop
        self.cmux.add_pane(SURF_A)
        self.tick(NOW)
        self.assertEqual([e["due"] for e in self.state().continue_queue], [NOW + 25])
        self.edit_settings(lambda s: setattr(s, "auto", False))      # acct auto off
        lines = self.tick(NOW + 5)
        self.assertIn("continue for session s1 dropped: automatic switching is off", lines)
        self.run_ticks(NOW + 10, 60)
        self.assertEqual((self.cmux.pane_calls(), self.state().continue_queue), ([], []))
        self.edit_settings(lambda s: setattr(s, "auto", True))       # acct auto on
        self.tick(NOW + 100)                                         # still stalled: queued and due at once
        self.assertEqual([e["session_id"] for e in self.state().continue_queue], ["s1"])
        self.assertEqual(self.cmux.entered(), [SURF_A])

    def test_everything_else_keeps_running(self):
        self.kc.items[LIVE] = {"claudeAiOauth": login(KZ, "kz-renewed")}
        lines = self.tick(NOW)
        self.assertIn("parked the renewed login of kz", lines)
        self.assertIn("status bar accounts file updated", lines)
        self.add_session("s2", [stall_line(NOW - 10, RESET + 3000)], surface="")
        self.tick(NOW + 5)
        self.assertEqual(self.cmux.notes(), ["A session outside cmux is waiting: type continue"])
        self.assertEqual(self.cmux.pane_calls(), [])


class SpendSettleTests(WatcherTestCase):
    """Ruling R25: for 120 s after a switch "can spend paid credits" is unknown."""

    def can_spend(self):
        self.write_claude_json({"oauthAccount": KZ_ID, "cachedExtraUsageDisabledReason": None})

    def switched(self, at):
        self.edit_state(lambda st: setattr(st, "last_switch", {"at": at, "from": "pers", "to": "kz",
                                                               "reason": "manual"}))

    def test_a_reading_30s_after_a_switch_pauses_nothing_and_tells_nothing(self):
        self.switched(NOW - 30)
        self.can_spend()
        self.tick(NOW)
        self.assertEqual((self.paused("kz"), self.live_uuid(), self.cmux.notes()), ("", KZ, []))

    def test_the_same_reading_121s_after_the_switch_pauses_the_account_in_use(self):
        self.switched(NOW - 121)
        self.can_spend()
        self.tick(NOW)
        self.assertEqual((self.paused("kz"), self.live_uuid()), ("paid-usage", PERS))

    def test_with_no_switch_on_record_it_is_believed_at_once(self):
        self.can_spend()
        self.tick(NOW)
        self.assertEqual(self.paused("kz"), "paid-usage")

    def test_the_notice_of_a_locked_account_waits_too(self):
        self.edit_settings(lambda s: setattr(s, "lock", "kz"))
        self.switched(NOW - 30)
        self.can_spend()
        self.tick(NOW)
        self.assertEqual(self.cmux.notes(), [])
        self.tick(NOW + 95)
        self.assertEqual(self.cmux.notes(), ["Locked account kz can spend paid credits"])


class NotifyFailureTests(WatcherTestCase):
    """M9.1: a once-only key is set only after the notification went out."""

    def setUp(self):
        super().setUp()
        self.ends = NOW + 2 * DAY - 10
        self.park("pers", login(PERS, "pers", ends=self.ends), PERS_ID)
        self.notice = "Login of pers ends in 2 days (%s): acct login pers" % time.strftime(
            "%Y-%m-%d %H:%M", time.localtime(self.ends))
        self.broken = FakeCmux(broken=True)

    def test_a_failed_send_is_tried_again_and_sent_once(self):
        lines = self.tick(NOW, cmux=self.broken)
        self.assertIn("notify failed: " + self.notice, lines)
        self.assertNotIn("login2:pers:%d" % self.ends, self.state().notified)
        self.assertNotIn("notify failed: " + self.notice, self.tick(NOW + 5, cmux=self.broken))   # said once
        self.assertEqual(len(self.broken.notes()), 2)                                        # but tried again
        self.assertIn("notify failed: " + self.notice, self.tick(NOW + 300, cmux=self.broken))
        self.tick(NOW + 305)
        self.tick(NOW + 310)
        self.assertEqual(self.cmux.notes(), [self.notice])
        notified = self.state().notified
        self.assertIn("login2:pers:%d" % self.ends, notified)
        self.assertIn("login7:pers:%d" % self.ends, notified)

    def test_three_failed_sends_in_a_row_show_cmux_unreachable_until_one_goes_out(self):
        for at in (NOW, NOW + 5):
            self.tick(at, cmux=self.broken)
        self.assertNotIn("cmux unreachable", self.p.bar_conf.read_text())
        self.tick(NOW + 10, cmux=self.broken)
        self.assertIn("@|cmux unreachable\n", self.p.bar_conf.read_text())
        self.tick(NOW + 15)
        self.assertNotIn("cmux unreachable", self.p.bar_conf.read_text())
        self.assertEqual(self.state().failed_sends, 0)

    def test_the_failed_sends_stop_counting_at_the_threshold_so_the_state_file_is_left_alone(self):
        state_file = self.p.home / store.STATE_FILE
        tried = 0
        with mock.patch.object(store, "save_state", wraps=store.save_state) as save_state:
            for n in range(20):
                self.tick(NOW + 5 * n, cmux=self.broken)
                self.assertGreater(len(self.broken.notes()), tried, "tick %d tried no notice" % (n + 1))
                tried = len(self.broken.notes())
                if n + 1 == store.CMUX_UNREACHABLE_AFTER:
                    self.assertEqual(self.state().failed_sends, store.CMUX_UNREACHABLE_AFTER)
                    saves = save_state.call_count
                    content, mtime = state_file.read_bytes(), os.stat(state_file).st_mtime_ns
            self.assertEqual(save_state.call_count, saves, "the state was saved after the threshold")
        self.assertEqual(self.state().failed_sends, store.CMUX_UNREACHABLE_AFTER)
        self.assertTrue(state_file.read_bytes() == content, "the state file changed after the threshold")
        self.assertEqual(os.stat(state_file).st_mtime_ns, mtime)
        self.assertIn("@|cmux unreachable\n", self.p.bar_conf.read_text())
        self.tick(NOW + 100)                                         # the first send that goes out
        self.assertEqual(self.state().failed_sends, 0)
        self.assertNotIn("cmux unreachable", self.p.bar_conf.read_text())

    def test_a_pane_that_answers_clears_cmux_unreachable(self):
        self.edit_state(lambda st: setattr(st, "failed_sends", 5))
        self.tick(NOW)                                               # the login notice goes out
        self.edit_state(lambda st: setattr(st, "failed_sends", 5))
        self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        self.tick(NOW + 5)                                           # wall switch to pers
        self.edit_state(lambda st: setattr(st, "failed_sends", 5))
        self.tick(NOW + 40)
        self.assertEqual(self.cmux.entered(), [SURF_A])
        self.assertEqual(self.state().failed_sends, 0)

    def test_the_outside_cmux_notice_is_tried_again(self):
        self.park("pers", login(PERS, "pers"), PERS_ID)               # no login notice in the way
        self.add_stalled("s1", surface="")
        self.tick(NOW, cmux=self.broken)
        self.assertNotIn("cont:s1:%d" % STALL_AT, self.state().notified)
        self.tick(NOW + 5)
        self.tick(NOW + 10)
        self.assertEqual(self.cmux.notes(), ["A session outside cmux is waiting: type continue"])

    def test_a_paid_usage_notice_is_tried_again_after_the_switch(self):
        self.park("pers", login(PERS, "pers"), PERS_ID)
        self.write_claude_json({"oauthAccount": KZ_ID, "cachedExtraUsageDisabledReason": None})
        self.tick(NOW, cmux=self.broken)
        self.assertEqual((self.paused("kz"), self.live_uuid()), ("paid-usage", PERS))
        self.tick(NOW + 5)
        self.tick(NOW + 10)
        self.assertEqual(self.cmux.notes(), ["kz can spend paid credits: taken out of automatic use (acct resume kz)"])


class SwitchTimeTests(WatcherTestCase):
    def test_the_wait_before_continue_counts_from_the_end_of_the_swap(self):
        self.add_stalled("s1")
        self.cmux.add_pane(SURF_A)
        clock = [NOW]

        def slow_sleep(seconds):                                     # every wait inside the swap takes 20 s
            self.sleeps.append(seconds)
            clock[0] += 20
        self.tick(NOW, sleep=slow_sleep, clock=lambda: clock[0])
        st = self.state()
        self.assertEqual(st.last_switch["at"], NOW + 20)
        self.assertEqual(st.last_auto_switch_at, NOW + 20)
        self.assertEqual([e["due"] for e in st.continue_queue], [NOW + 55])
        self.tick(NOW + 35)
        self.assertEqual(self.cmux.pane_calls(), [])
        self.tick(NOW + 55)
        self.assertEqual(self.cmux.entered(), [SURF_A])


class IdentityRecheckTests(WatcherTestCase):
    def test_an_identity_written_back_after_a_switch_is_put_right(self):
        self.write_acct("kz@example.com", 96, RESET, 20, WEEK)
        self.tick(NOW)                                               # early move to pers
        self.assertEqual(self.claude_json()["oauthAccount"], PERS_ID)
        self.write_claude_json({"oauthAccount": KZ_ID, "numStartups": 9})   # a session writes its own back
        lines = self.tick(NOW + 5)
        self.assertIn("identity put back for pers", lines)
        self.assertEqual(self.claude_json(), {"oauthAccount": PERS_ID, "numStartups": 9})
        self.assertNotIn("identity put back for pers", self.tick(NOW + 10))

    def test_after_120s_the_identity_is_left_alone(self):
        self.write_acct("kz@example.com", 96, RESET, 20, WEEK)
        self.tick(NOW)
        self.write_claude_json({"oauthAccount": KZ_ID})
        self.assertNotIn("identity put back for pers", self.tick(NOW + 120))
        self.assertEqual(self.claude_json()["oauthAccount"], KZ_ID)


class FailingTickTests(WatcherTestCase):
    def setUp(self):
        super().setUp()
        self.fake_time = NOW

    def advance(self, seconds):
        self.fake_time += seconds

    def run_ticks(self, results, interval=600.0):
        with mock.patch.object(watcher, "tick", side_effect=results):
            watcher.run(self.p, interval, sleep=self.advance, clock=lambda: self.fake_time, max_ticks=len(results),
                        keychain=self.kc, cmux=self.cmux, claude_version=self.claude_version, out=io.StringIO())

    def test_a_tick_that_keeps_raising_is_told_once_per_hour(self):
        failing = "The account watcher is failing: see watcher.log"
        self.run_ticks([RuntimeError("boom")] * 7)                   # NOW .. NOW + 3600, every 10 minutes
        self.assertEqual(self.cmux.notes(), [failing, failing])
        self.run_ticks([["fine"], RuntimeError("boom")])             # a good tick, then a failing one
        self.assertEqual(self.cmux.notes(), [failing] * 3)
        log = (self.p.home / watcher.LOG_FILE).read_text(encoding="utf-8")
        self.assertIn("notified: " + failing, log)


class RenewalTests(WatcherTestCase):
    """When Claude Code renews a login, both tokens change and every older copy is dead."""

    def parked_login(self, uuid):
        return self.kc.items[(PARK_SERVICE, uuid)]["claudeAiOauth"]

    def test_a_renewal_of_the_account_in_use_is_parked_on_the_next_tick(self):
        renewed = login(KZ, "kz-renewed")
        self.kc.items[LIVE] = {"claudeAiOauth": renewed}
        lines = self.tick(NOW)
        self.assertTrue(self.parked_login(KZ) == renewed, "the renewed login was not parked")
        self.assertEqual(self.kc.items[(PARK_SERVICE, KZ)]["oauthAccount"], KZ_ID)
        self.assertIn("parked the renewed login of kz", lines)
        self.assertEqual(self.cmux.notes(), [])
        self.assertEqual(self.state().active, "kz")
        self.assertEqual(self.switches(), [])
        self.assertNoTokens("\n".join(lines))
        self.kc.writes.clear()
        self.assertNotIn("parked the renewed login of kz", self.tick(NOW + 5))
        self.assertEqual(self.kc.writes, [])

    def test_equal_logins_cause_no_keychain_write(self):
        for at in (NOW, NOW + 5, NOW + 60):
            self.tick(at)
        self.assertEqual(self.kc.writes, [])

    def test_the_parked_items_are_read_once_per_tick(self):
        self.tick(NOW)
        self.assertEqual(self.kc.reads.count((PARK_SERVICE, KZ)), 1)
        self.assertEqual(self.kc.reads.count((PARK_SERVICE, PERS)), 1)
        self.assertEqual(self.kc.reads.count(LIVE), 1)

    def test_a_renewal_then_a_hand_login_to_another_account_keeps_the_renewed_tokens(self):
        self.sign_in("pers")
        self.write_acct("kz@example.com", 96, RESET, 20, WEEK)       # no move back to kz: pers stays
        renewed = login(PERS, "pers-renewed")
        self.kc.items[LIVE] = {"claudeAiOauth": renewed}            # pers's session renewed its login
        self.tick(NOW)
        self.assertEqual(self.switches(), [])
        self.kc.items[LIVE] = {"claudeAiOauth": login(KZ, "kz-hand")}   # then a /login to kz by hand
        self.write_claude_json({"oauthAccount": KZ_ID})
        self.tick(NOW + 5)
        self.assertEqual(self.state().active, "kz")
        self.assertTrue(self.parked_login(PERS) == renewed, "the renewed pers login was lost")

    def test_a_login_park_refuses_is_a_log_line_and_the_tick_goes_on(self):
        self.kc.items[LIVE] = {"claudeAiOauth": dict(login(KZ, "kz-renewed"), refreshToken="")}
        lines = self.tick(NOW)
        self.assertIn("the renewed login of kz could not be parked: "
                      "a login without a refresh token or account id is never parked", lines)
        self.assertEqual(self.cmux.notes(), [])
        self.assertEqual(self.kc.writes, [])
        self.assertIn("status bar accounts file updated", lines)

    def test_a_keychain_error_while_parking_is_a_log_line_and_the_tick_goes_on(self):
        self.kc.items[LIVE] = {"claudeAiOauth": login(KZ, "kz-renewed")}
        self.kc.fail_next_write = True
        lines = self.tick(NOW)
        self.assertIn("the renewed login of kz could not be parked: "
                      "writing keychain service 'cc-accounts' failed (simulated)", lines)
        self.assertIn("status bar accounts file updated", lines)
        self.assertIn("parked the renewed login of kz", self.tick(NOW + 5))

    def test_an_ended_live_token_does_not_block_a_switch(self):
        self.sign_in("pers")
        self.kc.items[LIVE]["claudeAiOauth"]["expiresAt"] = (NOW - 3600) * 1000   # idle: never renewed
        self.write_acct("kz@example.com", 5, RESET, 20, WEEK)
        self.write_acct("pers@example.com", 30, RESET + 3000, 5, WEEK + 3000)
        self.tick(NOW)
        self.assertEqual((self.state().active, self.live_uuid()), ("kz", KZ))
        self.assertEqual(self.state().last_switch["reason"], "back-when-free")
        self.assertEqual(self.cmux.notes(), [])

    def test_a_paid_usage_switch_does_not_wait_for_a_renewal(self):
        self.kc.items[LIVE]["claudeAiOauth"]["expiresAt"] = (NOW + 300) * 1000      # due for renewal
        self.write_claude_json({"oauthAccount": KZ_ID, "cachedExtraUsageDisabledReason": None})
        self.tick(NOW)
        self.assertEqual(self.live_uuid(), PERS)
        self.assertEqual(self.state().last_switch["reason"], "paid-usage")

    def test_a_retry_is_logged_once_per_episode(self):
        self.write_acct("kz@example.com", 96, RESET, 20, WEEK)       # an early move is due
        (self.p.claude_dir / swap.REFRESH_LOCK).write_text("")
        lines = []
        for at in range(NOW, NOW + 120, 5):
            lines += self.tick(at)
        said = [l for l in lines if l.startswith("switch to pers not done")]
        self.assertEqual(said, ["switch to pers not done, trying again: "
                                "Claude Code is renewing its login; try again later"])
        self.write_acct("kz@example.com", 50, RESET, 20, WEEK)       # no switch wanted: the episode ends
        self.tick(NOW + 200)
        self.assertFalse([k for k in self.state().notified if k.startswith("retry")])
        self.write_acct("kz@example.com", 96, RESET, 20, WEEK)
        self.assertIn("switch to pers not done, trying again: Claude Code is renewing its login; try again later",
                      self.tick(NOW + 205))


class VersionTests(WatcherTestCase):
    def test_new_claude_version_passing_check(self):
        self.version = "2.1.400"
        self.tick(NOW)
        self.assertEqual(self.cmux.notes(), ["Claude Code 2.1.400: login storage unchanged"])
        self.assertEqual((self.state().verified_version, self.settings().auto), ("2.1.400", True))
        self.tick(NOW + 60)
        self.assertEqual(self.version_calls, 1)
        self.tick(NOW + 1800)
        self.assertEqual((self.version_calls, len(self.cmux.notes())), (2, 1))

    def test_new_claude_version_failing_check_turns_auto_off(self):
        self.version = "2.1.400"
        self.write_claude_json({"numStartups": 3})
        self.write_acct("kz@example.com", 96, RESET, 20, WEEK)       # would move early
        self.tick(NOW)
        self.assertFalse(self.settings().auto)
        self.assertEqual(self.state().verified_version, VERSION)
        self.assertEqual(self.cmux.notes(), [
            "Claude Code updated: automatic switching is off (.claude.json has no oauthAccount.accountUuid)"])
        self.assertEqual(self.live_uuid(), KZ)

    def test_keychain_read_error_during_the_version_check_changes_nothing(self):
        self.version = "2.1.400"

        def unreadable(service, account):
            if (service, account) == LIVE:
                raise KeychainError("reading keychain service %r failed (security exit 36)" % service)
        self.kc.before_read = unreadable
        lines = self.tick(NOW)
        self.assertIn("Claude Code 2.1.400: its keychain item could not be read; storage checked again in 30 min",
                      lines)
        self.assertEqual((self.settings().auto, self.state().verified_version, self.cmux.notes()),
                         (True, VERSION, []))
        self.kc.before_read = None
        self.tick(NOW + 60)
        self.assertEqual(self.version_calls, 1)
        self.tick(NOW + 1800)
        self.assertEqual(self.state().verified_version, "2.1.400")
        self.assertEqual(self.cmux.notes(), ["Claude Code 2.1.400: login storage unchanged"])

    def test_auto_off_notice_is_sent_once_per_version(self):
        self.version = "2.1.400"
        self.write_claude_json({"numStartups": 3})
        self.tick(NOW)
        self.edit_settings(lambda s: setattr(s, "auto", True))      # acct auto on, nothing fixed
        lines = self.tick(NOW + 1800)
        self.assertFalse(self.settings().auto)
        self.assertIn("automatic switching off: Claude Code 2.1.400 stores its login differently "
                      "(.claude.json has no oauthAccount.accountUuid)", lines)
        self.assertEqual(len(self.cmux.notes()), 1)
        self.version = "2.1.401"
        self.tick(NOW + 3600)
        self.assertEqual(self.cmux.notes(), [
            "Claude Code updated: automatic switching is off (.claude.json has no oauthAccount.accountUuid)"] * 2)
        notified = self.state().notified
        self.assertIn("auto-off-version:2.1.400", notified)
        self.assertIn("auto-off-version:2.1.401", notified)

    def test_version_that_cannot_be_read_changes_nothing_and_is_tried_after_1800s(self):
        for failure in ("", None, OSError("no such file")):
            with self.subTest(failure=failure):
                self.version, self.version_calls = failure, 0
                self.edit_state(lambda st: (st.notified.pop("version-check-at", None),
                                            st.notified.pop("version-unreadable", None)))
                before = (self.settings(), self.state().verified_version)
                self.tick(NOW)
                self.tick(NOW + 1799)
                self.assertEqual(self.version_calls, 1)
                self.assertEqual((self.settings(), self.state().verified_version), before)
                self.tick(NOW + 1800)
                self.assertEqual(self.version_calls, 2)

    def test_version_that_cannot_be_read_is_told_once_until_it_reads_again(self):
        unreadable = 'Claude Code\'s version could not be read: run "acct install"'
        self.version = ""
        for at in (NOW, NOW + 1800, NOW + 3600):
            self.tick(at)
        self.assertEqual(self.cmux.notes(), [unreadable])
        self.version = VERSION
        self.tick(NOW + 5400)
        self.assertNotIn("version-unreadable", self.state().notified)
        self.version = ""
        self.tick(NOW + 7200)
        self.assertEqual(self.cmux.notes(), [unreadable, unreadable])

    def test_a_version_notice_that_did_not_go_out_leaves_the_version_unverified(self):
        self.version = "2.1.400"
        self.tick(NOW, cmux=FakeCmux(broken=True))
        self.assertEqual(self.state().verified_version, VERSION)
        self.tick(NOW + 1800)
        self.assertEqual(self.state().verified_version, "2.1.400")
        self.assertEqual(self.cmux.notes(), ["Claude Code 2.1.400: login storage unchanged"])

    def test_storage_is_checked_before_an_automatic_switch(self):
        self.edit_state(lambda st: st.notified.update({"version-check-at": NOW - 100}))
        self.version = "2.1.400"                                     # updated since the last check
        self.write_claude_json({"numStartups": 3})                   # and it stores its login differently
        self.write_acct("kz@example.com", 96, RESET, 20, WEEK)       # an early move is due
        lines = self.tick(NOW)
        self.assertEqual(self.version_calls, 1)
        self.assertEqual(self.live_uuid(), KZ)                       # the switch was called off
        self.assertFalse(self.settings().auto)
        self.assertEqual(self.switches(), [])
        self.assertIn("automatic switching off: Claude Code 2.1.400 stores its login differently "
                      "(.claude.json has no oauthAccount.accountUuid)", lines)

    def test_a_recent_version_check_is_not_repeated_before_a_switch(self):
        self.edit_state(lambda st: st.notified.update({"version-check-at": NOW - 59}))
        self.write_acct("kz@example.com", 96, RESET, 20, WEEK)
        self.tick(NOW)
        self.assertEqual((self.version_calls, self.live_uuid()), (0, PERS))

    def test_an_old_check_runs_again_before_a_switch_and_the_switch_goes_ahead(self):
        self.edit_state(lambda st: st.notified.update({"version-check-at": NOW - 60}))
        self.write_acct("kz@example.com", 96, RESET, 20, WEEK)
        self.tick(NOW)
        self.assertEqual((self.version_calls, self.live_uuid()), (1, PERS))
        self.assertEqual(self.state().notified["version-check-at"], NOW)

    def test_no_check_without_a_switch(self):
        self.edit_state(lambda st: st.notified.update({"version-check-at": NOW - 100}))
        self.tick(NOW)
        self.assertEqual(self.version_calls, 0)


# ------------------------------------------------------------------------------- the rest of a tick

class HousekeepingTests(WatcherTestCase):
    def test_cost_is_logged_ten_minutes_after_a_switch(self):
        self.write_acct("kz@example.com", 96, RESET, 20, WEEK)
        self.tick(NOW)
        self.write_acct("pers@example.com", 17, RESET + 3000, 6, WEEK + 3000)
        self.tick(NOW + 599)
        self.assertEqual(len(self.switch_log()), 1)
        self.tick(NOW + 600)
        self.assertEqual(self.switch_log()[1],
                         {"at": NOW + 600, "cost_of": NOW, "to": "pers", "target_after": {"p5": 17, "p7": 6}})
        self.assertIsNone(self.state().pending_cost)
        self.tick(NOW + 1300)
        self.assertEqual(len(self.switch_log()), 2)

    def test_bar_conf_written_only_on_change(self):
        lines = self.tick(NOW)
        self.assertIn("status bar accounts file updated", lines)
        self.assertEqual(self.p.bar_conf.read_text(), "kz@example.com|kz|Team|\npers@example.com|pers|Max|\n")
        inode = os.stat(self.p.bar_conf).st_ino
        lines = self.tick(NOW + 5)
        self.assertNotIn("status bar accounts file updated", lines)
        self.assertEqual(os.stat(self.p.bar_conf).st_ino, inode)
        self.edit_settings(lambda s: setattr(store.account(s, "pers"), "paused", "manual"))
        self.tick(NOW + 10)
        self.assertEqual(self.p.bar_conf.read_text(), "kz@example.com|kz|Team|\npers@example.com|pers|Max|⏸\n")

    def test_quiet_tick_says_nothing_and_rewrites_nothing(self):
        self.tick(NOW)
        mtimes = [os.stat(self.p.home / name).st_mtime_ns for name in (store.SETTINGS_FILE, store.STATE_FILE)]
        self.assertEqual(self.tick(NOW + 5), [])
        self.assertEqual([os.stat(self.p.home / name).st_mtime_ns
                          for name in (store.SETTINGS_FILE, store.STATE_FILE)], mtimes)

    def test_old_continue_keys_are_pruned_after_a_day(self):
        self.edit_state(lambda st: st.notified.update({"cont:x:1": NOW - DAY - 1, "cont:y:2": NOW - DAY,
                                                       "login7:kz:5": NOW - 9 * DAY}))
        self.tick(NOW)
        notified = self.state().notified
        self.assertNotIn("cont:x:1", notified)
        self.assertIn("cont:y:2", notified)
        self.assertIn("login7:kz:5", notified)

    def test_old_sessions_are_pruned(self):
        self.add_session("ancient", [answer_line(NOW - 2 * DAY)], seen=NOW - 2 * DAY)
        self.tick(NOW)
        self.assertFalse((self.p.bar_dir / "sess" / "ancient").exists())

    def test_damaged_queue_entry_is_dropped(self):
        self.edit_state(lambda st: st.continue_queue.extend(["junk", {"surface": SURF_A, "due": NOW}]))
        lines = self.tick(NOW)
        self.assertEqual(self.state().continue_queue, [])
        self.assertEqual(lines.count("dropped a damaged continue entry"), 2)

    def test_tick_survives_cmux_missing(self):
        broken = FakeCmux(broken=True)
        self.version = "2.1.400"
        self.add_stalled("s1")
        lines = self.tick(NOW, cmux=broken)
        self.assertEqual(self.live_uuid(), PERS)
        self.assertIn("notify failed: Claude Code 2.1.400: login storage unchanged", lines)
        lines = self.tick(NOW + 35, cmux=broken)
        self.assertIn("notify failed: Could not continue a pane: the pane is gone or cmux failed", lines)
        self.assertEqual(self.state().continue_queue, [])

    def test_notify_that_raises_is_a_log_line(self):
        class Raising(FakeCmux):
            def notify(self, title, body):
                raise OSError("cmux socket gone")
        self.version = "2.1.400"
        lines = self.tick(NOW, cmux=Raising())
        self.assertIn("notify failed: Claude Code 2.1.400: login storage unchanged", lines)

    def test_store_busy_skips(self):
        self.write_acct("kz@example.com", 96, RESET, 20, WEEK)
        fd = os.open(str(self.p.home / store.LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with mock.patch.object(watcher, "LOCK_TIMEOUT", 0.05):
            self.assertEqual(self.tick(NOW), ["store busy, skipped"])
        self.assertEqual((self.kc.reads, self.cmux.calls, self.version_calls), ([], [], 0))

    def test_damaged_state_file_notifies_once_per_hour(self):
        (self.p.home / store.STATE_FILE).write_text("{broken")
        expected = "Account files are damaged: %s is damaged (not valid JSON)" % (self.p.home / store.STATE_FILE)
        self.assertEqual(self.tick(NOW), [expected])
        self.assertEqual(self.tick(NOW + 60), [expected])
        self.assertEqual(self.cmux.notes(), [expected])
        self.tick(NOW + 3600)
        self.assertEqual(self.cmux.notes(), [expected, expected])
        self.assertEqual((self.kc.reads, self.kc.writes, self.version_calls), ([], [], 0))
        self.assertEqual((self.p.home / store.STATE_FILE).read_text(), "{broken")

    def test_damaged_settings_file_is_reported_too(self):
        (self.p.home / store.SETTINGS_FILE).write_text("[]")
        (line,) = self.tick(NOW)
        self.assertTrue(line.startswith("Account files are damaged: "))
        self.assertIn("settings.json is damaged", line)


# ------------------------------------------------------------------------------- run

class RunTests(WatcherTestCase):
    def setUp(self):
        super().setUp()
        self.fake_time = NOW
        self.out = io.StringIO()

    def advance(self, seconds):
        self.sleeps.append(seconds)
        self.fake_time += seconds

    def run_watcher(self, **kwargs):
        options = dict(sleep=self.advance, clock=lambda: self.fake_time, keychain=self.kc, cmux=self.cmux,
                       claude_version=self.claude_version, out=self.out)
        options.update(kwargs)
        interval = options.pop("interval", 5.0)
        watcher.run(self.p, interval, **options)

    def log(self):
        return (self.p.home / watcher.LOG_FILE).read_text(encoding="utf-8")

    def test_run_two_ticks_and_log_with_local_timestamps(self):
        self.version = "2.1.400"
        self.run_watcher(interval=1800.0, max_ticks=2)
        self.assertEqual(self.version_calls, 2)
        self.assertEqual(self.sleeps, [1800.0])
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW))
        lines = self.log().splitlines()
        self.assertTrue(lines[0].startswith(stamp + " watcher started"))
        self.assertIn(stamp + " notified: Claude Code 2.1.400: login storage unchanged", lines)
        self.assertTrue(lines[-1].endswith(" watcher stopped"))
        self.assertEqual(stat.S_IMODE(os.stat(self.p.home / watcher.LOG_FILE).st_mode), 0o600)
        self.assertEqual(self.out.getvalue(), "")

    def test_second_instance_prints_one_line_and_returns(self):
        self.p.home.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.p.home / "watcher.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with mock.patch.object(watcher, "tick") as tick:
            self.run_watcher(max_ticks=1)
        tick.assert_not_called()
        self.assertEqual(len(self.out.getvalue().splitlines()), 1)
        self.assertFalse((self.p.home / watcher.LOG_FILE).exists())

    def test_log_is_rotated_past_1mb(self):
        self.p.home.mkdir(parents=True, exist_ok=True)
        big = "x" * (watcher.LOG_LIMIT + 1)
        (self.p.home / watcher.LOG_FILE).write_text(big)
        (self.p.home / (watcher.LOG_FILE + ".1")).write_text("older\n")
        self.run_watcher(max_ticks=1)
        self.assertEqual((self.p.home / (watcher.LOG_FILE + ".1")).read_text(), big)
        log = self.log()
        self.assertLess(len(log), 1000)
        self.assertIn("watcher started", log)
        self.assertEqual(stat.S_IMODE(os.stat(self.p.home / watcher.LOG_FILE).st_mode), 0o600)

    def test_failing_tick_is_one_log_line_and_the_loop_goes_on(self):
        failure = RuntimeError("boom sk-ant-oat01-abcDEF_123 and " + "ab" * 40)
        with mock.patch.object(watcher, "tick", side_effect=[failure, ["second tick"]]):
            self.run_watcher(max_ticks=2)
        log = self.log()
        self.assertIn("tick failed: RuntimeError: boom [hidden] and [hidden]", log)
        self.assertIn("second tick", log)
        self.assertNotIn("abcDEF", log)
        self.assertNotIn("abab", log)

    def test_sigterm_and_sigint_end_the_loop_after_the_tick(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=signum):
                before = signal.getsignal(signum)
                calls = []

                def sleep_then_signal(seconds):
                    if calls:
                        raise AssertionError("the loop went on after the signal")
                    calls.append(seconds)
                    signal.raise_signal(signum)
                with mock.patch.object(watcher, "tick", return_value=["one tick"]) as tick:
                    self.run_watcher(sleep=sleep_then_signal)
                self.assertEqual(tick.call_count, 1)
                self.assertEqual(signal.getsignal(signum), before)
                self.assertTrue(self.log().rstrip("\n").endswith("watcher stopped"))


if __name__ == "__main__":
    unittest.main()
