import json
import os
import stat
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from ccaccounts import store
from ccaccounts.paths import Paths
from ccaccounts.store import Account, Settings, State


def mode_of(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def epoch_of(year, month, day, hour, minute):
    """Epoch seconds of a local wall-clock time (the bar note shows local time)."""
    return int(datetime(year, month, day, hour, minute).timestamp())


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        env = {
            "HOME": str(self.tmp / "h"),
            "USER": "tester",
            "CC_ACCOUNTS_HOME": str(self.tmp / "home"),
            "STATUSLINE_STATE_DIR": str(self.tmp / "bar"),
            "STATUSLINE_ACCOUNTS_CONF": str(self.tmp / "bar" / "accounts.conf"),
            "CC_ACCOUNTS_CLAUDE_JSON": str(self.tmp / "claude.json"),
            "CC_ACCOUNTS_CLAUDE_DIR": str(self.tmp / "claude"),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.p = Paths.from_env()

    def two_accounts(self):
        return Settings(accounts=[
            Account("kz", "k@x", "u-kz", "Team"),
            Account("pers", "p@x", "u-pers", "Max"),
        ])


class SettingsAndStateTests(StoreTestCase):
    def test_defaults_when_files_missing(self):
        s = store.load_settings(self.p)
        st = store.load_state(self.p)
        self.assertEqual(s, Settings(accounts=[]))
        self.assertEqual((s.auto, s.lock, s.th5, s.th7, s.claude_bin), (True, None, 95, 98, "claude"))
        self.assertEqual(st, State())
        self.assertEqual(
            (st.active, st.hold_back, st.last_auto_switch_at, st.out_until, st.relogin, st.notified),
            (None, False, 0, {}, [], {}),
        )
        self.assertEqual(
            (st.verified_version, st.last_switch, st.pending_cost, st.continue_queue),
            ("", None, None, []),
        )
        self.assertFalse(self.p.home.exists())  # loading never creates anything

    def test_defaults_are_not_shared_between_loads(self):
        a, b = store.load_state(self.p), store.load_state(self.p)
        a.relogin.append("kz")
        a.out_until["kz"] = 5
        self.assertEqual((b.relogin, b.out_until), ([], {}))

    def test_round_trip(self):
        s = self.two_accounts()
        s.accounts[1].paused = "manual"
        s.auto, s.lock, s.th5, s.th7, s.claude_bin = False, "kz", 90, 97, "/x/claude"
        st = State(
            active="kz", hold_back=True, last_auto_switch_at=123, out_until={"pers": 456},
            relogin=["kz"], notified={"all-out": 7}, verified_version="2.1.337",
            last_switch={"at": 1, "from": "kz", "to": "pers", "reason": "manual"},
            pending_cost={"at": 1, "to": "pers"}, continue_queue=[{"surface": "s1", "due": 9}],
        )
        store.save_settings(self.p, s)
        store.save_state(self.p, st)
        self.assertEqual(store.load_settings(self.p), s)
        self.assertEqual(store.load_state(self.p), st)

    def test_round_trip_keeps_unknown_keys(self):
        self.p.home.mkdir(parents=True)
        (self.p.home / "settings.json").write_text(json.dumps({
            "accounts": [{"name": "kz", "email": "k@x", "uuid": "u", "label": "Team", "color": "red"}],
            "auto": True, "future_setting": {"a": [1, 2]},
        }))
        (self.p.home / "state.json").write_text(json.dumps({"active": "kz", "future_state": 5}))
        s = store.load_settings(self.p)
        st = store.load_state(self.p)
        s.auto = False
        st.active = "kz2"
        store.save_settings(self.p, s)
        store.save_state(self.p, st)
        on_disk = json.loads((self.p.home / "settings.json").read_text())
        self.assertEqual(on_disk["future_setting"], {"a": [1, 2]})
        self.assertEqual(on_disk["accounts"][0]["color"], "red")
        self.assertIs(on_disk["auto"], False)
        on_disk = json.loads((self.p.home / "state.json").read_text())
        self.assertEqual((on_disk["future_state"], on_disk["active"]), (5, "kz2"))

    def test_files_are_0600_and_home_0700(self):
        self.assertFalse(self.p.home.exists())
        store.save_settings(self.p, self.two_accounts())
        store.save_state(self.p, State())
        store.append_switch(self.p, {"at": 1})
        with store.locked(self.p):
            pass
        self.assertEqual(mode_of(self.p.home), 0o700)
        for name in ("settings.json", "state.json", "switches.jsonl", "lock"):
            self.assertEqual(mode_of(self.p.home / name), 0o600, name)

    def test_saving_tightens_a_loose_home_and_leaves_no_temp_files(self):
        self.p.home.mkdir(parents=True)
        os.chmod(self.p.home, 0o755)
        store.save_state(self.p, State())
        store.save_state(self.p, State(active="kz"))
        self.assertEqual(mode_of(self.p.home), 0o700)
        self.assertEqual([x.name for x in self.p.home.iterdir()], ["state.json"])

    def test_failed_write_keeps_the_old_file_and_cleans_up(self):
        store.save_state(self.p, State(active="kz"))
        with mock.patch("ccaccounts.store.os.replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                store.save_state(self.p, State(active="pers"))
        self.assertEqual(store.load_state(self.p).active, "kz")
        self.assertEqual([x.name for x in self.p.home.iterdir()], ["state.json"])

    def test_broken_file_raises_value_error_naming_the_file(self):
        self.p.home.mkdir(parents=True)
        (self.p.home / "settings.json").write_text("{not json")
        with self.assertRaisesRegex(ValueError, "settings.json"):
            store.load_settings(self.p)


class AccountEditTests(StoreTestCase):
    def test_account_lookup(self):
        s = self.two_accounts()
        self.assertEqual(store.account(s, "pers").email, "p@x")
        with self.assertRaises(store.UnknownAccount):
            store.account(s, "nope")

    def test_set_order_reorders(self):
        s = self.two_accounts()
        store.set_order(s, ["pers", "kz"])
        self.assertEqual([a.name for a in s.accounts], ["pers", "kz"])
        self.assertEqual(s.accounts[0].email, "p@x")

    def test_set_order_rejects_missing_or_extra_names(self):
        s = self.two_accounts()
        for bad in (["kz"], ["kz", "pers", "other"], ["kz", "kz"], ["kz", "other"], []):
            with self.assertRaises(ValueError, msg=str(bad)):
                store.set_order(s, bad)
        self.assertEqual([a.name for a in s.accounts], ["kz", "pers"])  # untouched on failure

    def test_rename_follows_everywhere(self):
        s = self.two_accounts()
        s.lock = "kz"
        st = State(
            active="kz", out_until={"kz": 99, "pers": 5}, relogin=["pers", "kz"],
            pending_cost={"at": 1, "to": "kz"},
        )
        store.rename(s, st, "kz", "work")
        self.assertEqual([a.name for a in s.accounts], ["work", "pers"])
        self.assertEqual(s.lock, "work")
        self.assertEqual(st.active, "work")
        self.assertEqual(st.out_until, {"work": 99, "pers": 5})
        self.assertEqual(st.relogin, ["pers", "work"])
        self.assertEqual(st.pending_cost, {"at": 1, "to": "work"})

    def test_rename_leaves_unrelated_references_alone(self):
        s = self.two_accounts()
        s.lock = "pers"
        st = State(active="pers", out_until={"pers": 5}, relogin=["pers"], pending_cost={"at": 1, "to": "pers"})
        store.rename(s, st, "kz", "work")
        self.assertEqual((s.lock, st.active, st.out_until, st.relogin), ("pers", "pers", {"pers": 5}, ["pers"]))
        self.assertEqual(st.pending_cost, {"at": 1, "to": "pers"})

    def test_rename_rejects_bad_or_taken_name(self):
        s = self.two_accounts()
        st = State(active="kz")
        for bad in ("Work!", "", "a" * 13, "-lead", "_lead", "has space", "two\nlines", "work\n", "ünï"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                store.rename(s, st, "kz", bad)
        with self.assertRaises(ValueError):
            store.rename(s, st, "kz", "pers")
        self.assertEqual([a.name for a in s.accounts], ["kz", "pers"])
        self.assertEqual(st.active, "kz")

    def test_rename_accepts_the_edge_names(self):
        s = self.two_accounts()
        st = State()
        store.rename(s, st, "kz", "a" * 12)
        store.rename(s, st, "pers", "0_a-b")
        self.assertEqual([a.name for a in s.accounts], ["a" * 12, "0_a-b"])

    def test_rename_messages_are_one_line(self):
        s = self.two_accounts()
        for new in ("Work!", "pers"):
            with self.assertRaises(ValueError) as caught:
                store.rename(s, State(), "kz", new)
            self.assertNotIn("\n", str(caught.exception))

    def test_rename_of_unknown_account_raises(self):
        with self.assertRaises(store.UnknownAccount):
            store.rename(self.two_accounts(), State(), "nope", "fine")

    def test_rename_to_the_same_name_changes_nothing(self):
        s = self.two_accounts()
        store.rename(s, State(), "kz", "kz")
        self.assertEqual([a.name for a in s.accounts], ["kz", "pers"])


class LockTests(StoreTestCase):
    def test_locked_times_out(self):
        with store.locked(self.p):
            with self.assertRaises(store.StoreBusy):
                with store.locked(self.p, timeout=0.2):
                    pass

    def test_busy_message_is_one_line(self):
        with store.locked(self.p):
            with self.assertRaises(store.StoreBusy) as caught:
                with store.locked(self.p, timeout=0):
                    pass
        self.assertNotIn("\n", str(caught.exception))

    def test_lock_is_released_on_exit_and_on_error(self):
        with store.locked(self.p):
            pass
        with store.locked(self.p, timeout=0.2):
            pass
        with self.assertRaises(RuntimeError):
            with store.locked(self.p):
                raise RuntimeError("inside")
        with store.locked(self.p, timeout=0.2):
            pass

    def test_waits_for_a_lock_that_is_released_in_time(self):
        import threading
        import time

        started = threading.Event()

        def hold():
            with store.locked(self.p):
                started.set()
                time.sleep(0.3)

        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(started.wait(5))
        with store.locked(self.p, timeout=5):
            pass
        thread.join()


class SwitchLogTests(StoreTestCase):
    def test_last_switches_returns_newest_first_max_n(self):
        entries = [{"at": i, "to": "kz"} for i in range(1, 8)]
        for entry in entries:
            store.append_switch(self.p, entry)
        self.assertEqual(store.last_switches(self.p), list(reversed(entries))[:5])
        self.assertEqual(store.last_switches(self.p, 2), [entries[6], entries[5]])
        self.assertEqual(store.last_switches(self.p, 50), list(reversed(entries)))
        self.assertEqual(store.last_switches(self.p, 0), [])

    def test_no_log_gives_an_empty_list(self):
        self.assertEqual(store.last_switches(self.p), [])

    def test_order_is_file_order_not_the_at_field(self):
        store.append_switch(self.p, {"at": 50, "to": "a"})
        store.append_switch(self.p, {"at": 10, "to": "b"})
        self.assertEqual([e["to"] for e in store.last_switches(self.p)], ["b", "a"])

    def test_one_json_line_per_entry_and_damaged_lines_are_skipped(self):
        store.append_switch(self.p, {"at": 1, "to": "kz", "note": "ü → x"})
        with open(self.p.home / "switches.jsonl", "a", encoding="utf-8") as f:
            f.write('{"at": 2, "to": "tor')  # torn write, no newline
        raw = (self.p.home / "switches.jsonl").read_text(encoding="utf-8")
        self.assertEqual(raw.count("\n"), 1)
        self.assertEqual(store.last_switches(self.p), [{"at": 1, "to": "kz", "note": "ü → x"}])
        store.append_switch(self.p, {"at": 3, "to": "pers"})  # a torn tail must not swallow the next entry
        self.assertEqual([e["at"] for e in store.last_switches(self.p)], [3, 1])


class BarConfTests(StoreTestCase):
    def test_bar_conf_marks(self):
        # kz: re-login needed and the login ends in 6 days; pers: paused for paid usage and locked;
        # automatic off; last switch at 18:35 today.
        now = epoch_of(2026, 12, 9, 20, 0)
        s = self.two_accounts()
        s.accounts[1].paused = "paid-usage"
        s.lock = "pers"
        s.auto = False
        st = State(relogin=["kz"], last_switch={"at": epoch_of(2026, 12, 9, 18, 35), "to": "pers"})
        text = store.bar_conf(s, st, {"kz": now + 6 * 86400 + 3600}, now)
        self.assertEqual(text, "k@x|kz|Team|🔑 re-login 🔑 6d\np@x|pers|Max|⏸ paid 🔒\n@|auto off · ⇄ 18:35\n")

    def test_bar_conf_plain(self):
        self.assertEqual(store.bar_conf(self.two_accounts(), State(), {}, 1000), "k@x|kz|Team|\np@x|pers|Max|\n")

    def test_bar_conf_without_accounts_is_empty(self):
        self.assertEqual(store.bar_conf(Settings(accounts=[]), State(), {}, 1000), "")

    def test_pause_marks(self):
        s = Settings(accounts=[
            Account("a", "a@x", "u1", "A", paused="manual"),
            Account("b", "b@x", "u2", "B", paused="paid-usage"),
            Account("c", "c@x", "u3", "C", paused="failing"),
        ])
        self.assertEqual(store.bar_conf(s, State(), {}, 0), "a@x|a|A|⏸\nb@x|b|B|⏸ paid\nc@x|c|C|⏸ failing\n")

    def test_all_marks_come_in_the_documented_order(self):
        now = 1_000_000
        s = Settings(accounts=[Account("a", "a@x", "u1", "A", paused="failing")], lock="a")
        text = store.bar_conf(s, State(relogin=["a"]), {"a": now + 2 * 86400}, now)
        self.assertEqual(text, "a@x|a|A|🔑 re-login ⏸ failing 🔒 🔑 2d\n")

    def test_login_end_mark_boundaries(self):
        now = 1_000_000
        s = Settings(accounts=[Account("a", "a@x", "u1", "A")])

        def mark(ends):
            return store.bar_conf(s, State(), {} if ends is None else {"a": ends}, now)

        self.assertEqual(mark(None), "a@x|a|A|\n")                            # unknown: no mark
        self.assertEqual(mark(now + 10 * 86400), "a@x|a|A|\n")                # 10 whole days: not yet
        self.assertEqual(mark(now + 10 * 86400 - 1), "a@x|a|A|🔑 9d\n")       # just under 10 days
        self.assertEqual(mark(now + 86400), "a@x|a|A|🔑 1d\n")
        self.assertEqual(mark(now + 3600), "a@x|a|A|🔑 0d\n")                 # ends in the future, under a day
        self.assertEqual(mark(now), "a@x|a|A|\n")                             # already ended: re-login mark's job
        self.assertEqual(mark(now - 5), "a@x|a|A|\n")

    def test_note_pieces(self):
        now = epoch_of(2026, 12, 9, 20, 0)
        s = self.two_accounts()
        recent = State(last_switch={"at": epoch_of(2026, 12, 9, 7, 5)})
        self.assertEqual(store.bar_conf(s, recent, {}, now).splitlines()[-1], "@|⇄ 07:05")
        s.auto = False
        self.assertEqual(store.bar_conf(s, State(), {}, now).splitlines()[-1], "@|auto off")
        # a switch 24 h or more ago is not shown
        old = State(last_switch={"at": now - 86400})
        self.assertEqual(store.bar_conf(s, old, {}, now).splitlines()[-1], "@|auto off")
        s.auto = True
        self.assertEqual(store.bar_conf(s, old, {}, now), "k@x|kz|Team|\np@x|pers|Max|\n")
        almost = State(last_switch={"at": now - 86399})
        self.assertTrue(store.bar_conf(s, almost, {}, now).splitlines()[-1].startswith("@|⇄ "))

    def test_note_without_an_at_time_is_ignored(self):
        self.assertEqual(
            store.bar_conf(self.two_accounts(), State(last_switch={"to": "kz"}), {}, 5),
            "k@x|kz|Team|\np@x|pers|Max|\n",
        )

    def test_separators_in_a_label_cannot_break_the_line_format(self):
        s = Settings(accounts=[Account("a", "a@x", "u1", "Te|am\nB\r")])
        self.assertEqual(store.bar_conf(s, State(), {}, 0), "a@x|a|Te am B |\n")

    def test_write_bar_conf_writes_only_when_changed(self):
        self.assertFalse(self.p.bar_conf.parent.exists())
        self.assertTrue(store.write_bar_conf(self.p, "k@x|kz|Team|\n"))
        self.assertEqual(self.p.bar_conf.read_text(encoding="utf-8"), "k@x|kz|Team|\n")
        before = os.stat(self.p.bar_conf)
        self.assertFalse(store.write_bar_conf(self.p, "k@x|kz|Team|\n"))
        after = os.stat(self.p.bar_conf)
        self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))
        self.assertTrue(store.write_bar_conf(self.p, "k@x|kz|Team|⏸\n"))
        self.assertEqual(self.p.bar_conf.read_text(encoding="utf-8"), "k@x|kz|Team|⏸\n")
        self.assertEqual([x.name for x in self.p.bar_conf.parent.iterdir()], [self.p.bar_conf.name])


if __name__ == "__main__":
    unittest.main()
