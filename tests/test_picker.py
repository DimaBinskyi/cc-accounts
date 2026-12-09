import calendar
import curses
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from ccaccounts import cli, picker, store
from ccaccounts.keychain import FakeKeychain
from ccaccounts.paths import PARK_SERVICE, Paths
from ccaccounts.picker import PickerModel
from ccaccounts.store import Account, Settings, State

NOW = calendar.timegm((2026, 12, 9, 20, 0, 0))
HELP_1 = "↑↓ move · Enter use · Space pause/resume · [ ] priority"
HELP_2 = "l lock/unlock · r rename · a add · q/Esc close"
ROWS = ["▶ 1 kz    Team", "  2 pers  Max", "  3 wk    Max"]
NAMES = ["kz", "pers", "wk"]


def model(names=NAMES, active=None, **kwargs):
    rows = [("▶ " if n == active else "  ") + "%d %s" % (i, n) for i, n in enumerate(names, 1)]
    return PickerModel(rows, list(names), active, **kwargs)


def press(m, *keys):
    """Every key in turn; what the last one returned."""
    result = None
    for key in keys:
        result = m.key(key)
    return result


# ------------------------------------------------------------------------------- the model

class ModelKeyTests(unittest.TestCase):
    def test_arrows_clamp(self):
        m = model(active="kz")
        self.assertEqual(m.cursor, 0)
        self.assertIsNone(m.key("UP"))
        self.assertEqual(m.cursor, 0)
        self.assertIsNone(m.key("DOWN"))
        self.assertEqual(m.cursor, 1)
        for _ in range(5):
            self.assertIsNone(m.key("DOWN"))
        self.assertEqual(m.cursor, 2)
        self.assertIsNone(m.key("UP"))
        self.assertEqual(m.cursor, 1)

    def test_the_cursor_starts_on_the_account_in_use(self):
        self.assertEqual(model(active="pers").cursor, 1)
        self.assertEqual(model(active="wk").cursor, 2)

    def test_the_cursor_starts_on_the_first_row_when_no_account_is_in_use(self):
        self.assertEqual(model(active=None).cursor, 0)
        self.assertEqual(model(active="gone").cursor, 0)

    def test_enter_uses_row(self):
        m = model(active="kz")
        self.assertEqual(m.key("ENTER"), ["use", "kz"])
        m.key("DOWN")
        self.assertEqual(m.key("ENTER"), ["use", "pers"])
        self.assertFalse(m.done)

    def test_space_toggles_pause(self):
        m = model(active="kz", paused=["pers"])
        self.assertEqual(m.key("SPACE"), ["pause", "kz"])
        m.key("DOWN")
        self.assertEqual(m.key("SPACE"), ["resume", "pers"])
        m.key("DOWN")
        self.assertEqual(m.key("SPACE"), ["pause", "wk"])

    def test_brackets_reorder(self):
        m = model(["kz", "pers"], active="kz")
        self.assertIsNone(m.key("["))                       # the first row cannot go up
        m.key("DOWN")
        self.assertEqual(m.key("["), ["order", "pers", "kz"])

    def test_the_bracket_down_moves_a_row_one_place_and_stops_at_the_last_row(self):
        m = model(active="kz")
        self.assertEqual(m.key("]"), ["order", "pers", "kz", "wk"])
        m.key("DOWN")
        self.assertEqual(m.key("]"), ["order", "kz", "wk", "pers"])
        self.assertEqual(m.key("["), ["order", "pers", "kz", "wk"])
        m.key("DOWN")
        self.assertIsNone(m.key("]"))                       # the last row cannot go down
        self.assertEqual(m.names, NAMES)                    # the model's own list is not reordered

    def test_reordering_leaves_the_cursor_to_the_screen_loop(self):
        m = model(active="pers")
        m.key("[")
        m.key("]")
        self.assertEqual(m.cursor, 1)

    def test_lock_and_unlock(self):
        m = model(active="kz", locked="pers")
        self.assertEqual(m.key("l"), ["lock", "kz"])        # another account is locked: lock this one
        m.key("DOWN")
        self.assertEqual(m.key("l"), ["unlock"])            # the locked row
        m = model(active="kz")
        self.assertEqual(m.key("l"), ["lock", "kz"])

    def test_quit_keys(self):
        for key in ("q", "ESC"):
            m = model(active="kz")
            self.assertFalse(m.done)
            self.assertIsNone(m.key(key))
            self.assertTrue(m.done, key)

    def test_unknown_keys_do_nothing(self):
        m = model(active="pers", paused=["kz"], locked="wk")
        for key in ("x", "Q", "k", "j", "", "up", "enter", "TAB", "KEY_UP", "\n", " ", None, 7):
            self.assertIsNone(m.key(key), repr(key))
        self.assertEqual((m.cursor, m.done), (1, False))

    def test_rename_asks_for_the_new_name(self):
        asked = []
        m = model(active="pers", prompt=lambda question: asked.append(question) or "work")
        self.assertEqual(m.key("r"), ["rename", "pers", "work"])
        self.assertEqual(len(asked), 1)
        self.assertIn("pers", asked[0])

    def test_add_asks_for_the_name(self):
        asked = []
        m = model(active="pers", prompt=lambda question: asked.append(question) or "work")
        self.assertEqual(m.key("a"), ["add", "work"])
        self.assertEqual(len(asked), 1)

    def test_a_cancelled_prompt_runs_nothing(self):
        for answer in (None, ""):
            m = model(active="pers", prompt=lambda question, a=answer: a)
            self.assertIsNone(m.key("r"), repr(answer))
            self.assertIsNone(m.key("a"), repr(answer))
        m = model(active="pers")                            # no prompt at all
        self.assertIsNone(m.key("r"))
        self.assertIsNone(m.key("a"))

    def test_the_model_does_not_judge_a_new_name(self):
        m = model(active="pers", prompt=lambda question: "Not A Name!")
        self.assertEqual(m.key("r"), ["rename", "pers", "Not A Name!"])   # the command refuses it, not the model
        self.assertEqual(m.key("a"), ["add", "Not A Name!"])


class EmptyListTests(unittest.TestCase):
    def test_only_add_and_quit_do_anything(self):
        asked = []
        m = model([], prompt=lambda question: asked.append(question) or "first")
        for key in ("UP", "DOWN", "ENTER", "SPACE", "[", "]", "l", "r", "x"):
            self.assertIsNone(m.key(key), key)
        self.assertEqual((m.cursor, m.done, asked), (0, False, []))
        self.assertEqual(m.key("a"), ["add", "first"])
        self.assertIsNone(m.key("ESC"))
        self.assertTrue(m.done)

    def test_q_closes_an_empty_list(self):
        m = model([])
        m.key("q")
        self.assertTrue(m.done)


# ------------------------------------------------------------------------------- the helpers

class ResultLineTests(unittest.TestCase):
    def test_the_last_line_of_out(self):
        self.assertEqual(picker.result_line("new account jo added last: ...\nnow on jo\n", ""), "now on jo")

    def test_blank_lines_do_not_count(self):
        self.assertEqual(picker.result_line("paused kz\n\n  \n", ""), "paused kz")

    def test_the_err_line(self):
        self.assertEqual(picker.result_line("", "no account named zz\n"), "no account named zz")

    def test_an_error_wins_over_what_was_printed_before_it(self):
        self.assertEqual(picker.result_line("now on jo\n", "that login is already account kz\n"),
                         "that login is already account kz")

    def test_both_empty(self):
        self.assertEqual(picker.result_line("", ""), "")
        self.assertEqual(picker.result_line("\n", " \n"), "")


class CursorAfterTests(unittest.TestCase):
    def test_the_cursor_follows_the_account_that_moved(self):
        self.assertEqual(picker.cursor_after(NAMES, 1, ["pers", "kz", "wk"], ["order", "pers", "kz", "wk"]), 0)
        self.assertEqual(picker.cursor_after(NAMES, 1, ["kz", "wk", "pers"], ["order", "kz", "wk", "pers"]), 2)

    def test_it_stays_on_the_same_account_when_nothing_moved(self):
        self.assertEqual(picker.cursor_after(NAMES, 2, NAMES, ["pause", "wk"]), 2)

    def test_it_follows_a_renamed_account(self):
        self.assertEqual(picker.cursor_after(NAMES, 1, ["kz", "work", "wk"], ["rename", "pers", "work"]), 1)
        self.assertEqual(picker.cursor_after(NAMES, 2, ["kz", "pers", "zz"], ["rename", "wk", "zz"]), 2)

    def test_a_refused_rename_does_not_move_it(self):
        # `rename pers kz` failed: both names still exist, the cursor must not jump to kz.
        self.assertEqual(picker.cursor_after(NAMES, 1, NAMES, ["rename", "pers", "kz"]), 1)

    def test_it_is_clamped_when_the_account_is_gone(self):
        self.assertEqual(picker.cursor_after(NAMES, 2, ["kz", "pers"], ["remove", "wk"]), 1)
        self.assertEqual(picker.cursor_after(NAMES, 0, ["pers", "wk"], ["remove", "kz"]), 0)

    def test_an_empty_list_has_the_cursor_at_zero(self):
        self.assertEqual(picker.cursor_after(NAMES, 1, [], ["remove", "pers"]), 0)
        self.assertEqual(picker.cursor_after([], 0, ["first"], ["add", "first"]), 0)


class PickedTests(unittest.TestCase):
    def test_only_a_successful_use_closes_the_picker(self):
        self.assertTrue(picker.picked(["use", "kz"], 0))
        self.assertFalse(picker.picked(["use", "kz"], 1))
        for args in (["pause", "kz"], ["lock", "kz"], ["unlock"], ["order", "a", "b"], ["add", "x"]):
            self.assertFalse(picker.picked(args, 0), args)


class SwitchingLineTests(unittest.TestCase):
    def test_use_and_lock_say_which_account_they_switch_to(self):
        self.assertEqual(picker.switching_line(["use", "pers"]), "switching to pers…")
        self.assertEqual(picker.switching_line(["lock", "kz"]), "switching to kz…")

    def test_other_commands_have_no_such_line(self):
        for args in (["unlock"], ["pause", "kz"], ["resume", "kz"], ["order", "kz", "pers"],
                     ["rename", "kz", "work"], ["add", "jo"], [], ["use"]):
            self.assertIsNone(picker.switching_line(args), args)


class FitTests(unittest.TestCase):
    def test_a_line_is_cut_to_one_less_than_the_window_never_wrapped(self):
        self.assertEqual(picker.fit("abcdefghij", 6), "abcde")
        self.assertEqual(picker.fit("abc", 80), "abc")
        self.assertEqual(picker.fit("abc", 1), "")
        self.assertEqual(picker.fit("abc", 0), "")

    def test_control_characters_cannot_reach_the_screen(self):
        self.assertEqual(picker.fit("a\x1b[2Jb\tc\x7fd\x85e", 80), "a [2Jb c d e")


class ScreenLinesTests(unittest.TestCase):
    def test_the_layout(self):
        m = model(["kz", "pers"], active="kz")
        m.key("DOWN")
        lines = picker.screen_lines(m, "automatic: on · lock: none · last switch: none", "paused kz", 200)
        self.assertEqual(lines, [
            "Claude accounts",
            "  ▶ 1 kz",
            "→   2 pers",
            "",
            "automatic: on · lock: none · last switch: none",
            "paused kz",
            HELP_1,
            HELP_2,
        ])

    def test_the_result_line_is_empty_at_first(self):
        lines = picker.screen_lines(model(["kz"], active="kz"), "summary", "", 200)
        self.assertEqual(lines[2:5], ["", "summary", ""])
        self.assertEqual(lines[-2:], [HELP_1, HELP_2])

    def test_long_lines_are_cut_and_the_screen_has_the_same_lines(self):
        wide = picker.screen_lines(model(["kz"], active="kz"), "s", "", 200)
        narrow = picker.screen_lines(model(["kz"], active="kz"), "s", "", 20)
        self.assertEqual(len(narrow), len(wide))
        self.assertTrue(all(len(line) <= 19 for line in narrow))
        self.assertEqual(narrow[-2], HELP_1[:19])

    def test_no_accounts(self):
        lines = picker.screen_lines(model([]), "automatic: on · lock: none · last switch: none", "", 200)
        self.assertEqual(lines[1], "  no accounts yet; press a to add one")
        self.assertEqual(lines[-2:], [HELP_1, HELP_2])
        self.assertNotIn("→", "".join(lines[1:-2]))


class KeyNameTests(unittest.TestCase):
    def test_keys_the_model_knows(self):
        names = {curses.KEY_UP: "UP", ord("k"): "UP", curses.KEY_DOWN: "DOWN", ord("j"): "DOWN",
                 10: "ENTER", 13: "ENTER", curses.KEY_ENTER: "ENTER", 32: "SPACE", 27: "ESC",
                 ord("["): "[", ord("]"): "]", ord("l"): "l", ord("r"): "r", ord("a"): "a", ord("q"): "q"}
        for code, name in names.items():
            self.assertEqual(picker.key_name(code), name, code)

    def test_other_keys_are_nothing(self):
        for code in (-1, 0, ord("x"), ord("Q"), ord("A"), 9, 127, 195, curses.KEY_RESIZE, curses.KEY_LEFT, 10 ** 6):
            self.assertIsNone(picker.key_name(code), code)


class EditLineTests(unittest.TestCase):
    def test_typing_backspace_enter_and_escape(self):
        self.assertEqual(picker.edit_line("wo", ord("r")), ("wor", None))
        self.assertEqual(picker.edit_line("wor", 127), ("wo", None))
        self.assertEqual(picker.edit_line("wor", curses.KEY_BACKSPACE), ("wo", None))
        self.assertEqual(picker.edit_line("wor", 8), ("wo", None))
        self.assertEqual(picker.edit_line("", 127), ("", None))
        self.assertEqual(picker.edit_line("wor", 10), ("wor", "done"))
        self.assertEqual(picker.edit_line("wor", 13), ("wor", "done"))
        self.assertEqual(picker.edit_line("wor", curses.KEY_ENTER), ("wor", "done"))
        self.assertEqual(picker.edit_line("wor", 27), ("wor", "cancel"))

    def test_keys_that_are_not_text_change_nothing(self):
        for code in (curses.KEY_UP, curses.KEY_RESIZE, 9, 3, 195, 128, -1):
            self.assertEqual(picker.edit_line("ab", code), ("ab", None), code)
        self.assertEqual(picker.edit_line("a", ord(" ")), ("a ", None))


# ------------------------------------------------------------------------------- the store and the commands

class StoreTestCase(unittest.TestCase):
    """The same world as tests/test_cli.py, a little smaller: two accounts, kz in use, pers paused."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        env = {"HOME": str(root / "h"), "USER": "tester", "TZ": "UTC", "CC_ACCOUNTS_HOME": str(root / "home"),
               "STATUSLINE_STATE_DIR": str(root / "bar"), "STATUSLINE_ACCOUNTS_CONF": str(root / "bar" / "a.conf"),
               "CC_ACCOUNTS_CLAUDE_JSON": str(root / "cj" / "claude.json"),
               "CC_ACCOUNTS_CLAUDE_DIR": str(root / "claude")}
        self.addCleanup(time.tzset)
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        time.tzset()
        self.p = Paths.from_env()
        self.kc = FakeKeychain()
        for uuid, tag in (("uuid-kz-0001", "kz"), ("uuid-pers-0002", "pers")):
            self.kc.items[(PARK_SERVICE, uuid)] = {"claudeAiOauth": {
                "accessToken": "tok-secret-a-" + tag, "refreshToken": "tok-secret-r-" + tag,
                "refreshTokenExpiresAt": calendar.timegm((2027, 1, 7, 12, 0, 0)) * 1000, "accountUuid": uuid}}
        store.save_settings(self.p, Settings(accounts=[
            Account("kz", "kz@example.com", "uuid-kz-0001", "Team"),
            Account("pers", "pers@example.com", "uuid-pers-0002", "Max", paused="paid-usage"),
        ], lock="pers"))
        store.save_state(self.p, State(active="kz"))


class LoadModelTests(StoreTestCase):
    def test_the_rows_are_the_status_lines_and_the_summary_is_the_status_summary(self):
        s, st = store.load_settings(self.p), store.load_state(self.p)
        lines, summary = cli.status_view(self.p, self.kc, s, st, NOW)
        m, shown = picker.load_model(self.p, self.kc, NOW, prompt=None)
        self.assertEqual((m.rows, shown), (lines, summary))
        self.assertEqual(len(lines), 2)

    def test_names_paused_locked_active_and_the_cursor_come_from_the_store(self):
        m, _ = picker.load_model(self.p, self.kc, NOW, prompt=None)
        self.assertEqual(m.names, ["kz", "pers"])
        self.assertEqual(sorted(m.paused), ["pers"])
        self.assertEqual((m.locked, m.active, m.cursor), ("pers", "kz", 0))

    def test_the_prompt_is_handed_on(self):
        m, _ = picker.load_model(self.p, self.kc, NOW, prompt=lambda question: "new")
        self.assertEqual(m.key("a"), ["add", "new"])

    def test_a_store_with_no_accounts(self):
        store.save_settings(self.p, Settings(accounts=[]))
        m, summary = picker.load_model(self.p, self.kc, NOW, prompt=None)
        self.assertEqual((m.rows, m.names, m.cursor), ([], [], 0))
        self.assertTrue(summary.startswith("automatic: on"))

    def test_a_damaged_file_raises_for_the_caller_to_show(self):
        self.p.home.joinpath(store.SETTINGS_FILE).write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            picker.load_model(self.p, self.kc, NOW, prompt=None)


class ExecuteTests(StoreTestCase):
    def runner(self, argv, out, err):
        return cli.main(argv, out=out, err=err, paths=self.p, keychain=self.kc, cmux=object(), now=lambda: NOW)

    def test_a_command_goes_through_the_command_line_and_its_result_is_one_line(self):
        code, out, err = picker.execute(["resume", "pers"], self.runner)
        self.assertEqual(code, 0)
        self.assertEqual(picker.result_line(out, err), "resumed pers")
        m, _ = picker.load_model(self.p, self.kc, NOW, prompt=None)
        self.assertEqual(sorted(m.paused), [])             # the picker's list is rebuilt from the store

    def test_a_refused_command_gives_its_error_line(self):
        code, out, err = picker.execute(["rename", "pers", "Bad Name"], self.runner)
        self.assertEqual(code, 1)
        self.assertEqual(picker.result_line(out, err), err.strip())
        self.assertNotEqual(err.strip(), "")

    def test_a_busy_store_is_a_line_not_a_traceback(self):
        with store.locked(self.p, timeout=1.0):
            with mock.patch.object(cli, "LOCK_TIMEOUT", 0.05):
                code, out, err = picker.execute(["pause", "kz"], self.runner)
        self.assertEqual(code, 1)
        self.assertEqual(picker.result_line(out, err), "another acct command or the watcher is busy; try again")

    def test_a_runner_that_raises_is_a_line_too(self):
        def broken(argv, out, err):
            raise RuntimeError("boom")
        code, out, err = picker.execute(["pause", "kz"], broken)
        self.assertEqual(code, 1)
        self.assertEqual(picker.result_line(out, err), "unexpected error: RuntimeError")

    def test_the_picker_keys_drive_the_commands(self):
        m, _ = picker.load_model(self.p, self.kc, NOW, prompt=lambda question: "work")
        m.key("DOWN")
        for key, expected in (("SPACE", "resumed pers"), ("[", "order: pers, kz"), ("r", "renamed pers to work")):
            args = m.key(key)
            code, out, err = picker.execute(args, self.runner)
            self.assertEqual((code, picker.result_line(out, err)), (0, expected), key)
            names_before, cursor = m.names, m.cursor
            fresh, _ = picker.load_model(self.p, self.kc, NOW, prompt=lambda question: "work")
            fresh.cursor = picker.cursor_after(names_before, cursor, fresh.names, args)
            m = fresh
        self.assertEqual(m.names, ["work", "kz"])
        self.assertEqual(m.cursor, 0)                      # the cursor stayed on the account it was on


class FakeScreen:
    """Just enough of a curses window for `_session`: keys to hand out, and every screen shown."""

    def __init__(self, keys):
        self.keys = list(keys)
        self.lines = {}
        self.shown = []

    def keypad(self, flag):
        pass

    def erase(self):
        self.lines = {}

    def getmaxyx(self):
        return 24, 100

    def addstr(self, row, column, text):
        self.lines[row] = text

    def refresh(self):
        self.shown.append([self.lines[row] for row in sorted(self.lines)])

    def getch(self):
        return self.keys.pop(0) if self.keys else ord("q")


class SessionTests(StoreTestCase):
    def test_the_screen_says_switching_before_use_runs_and_not_before_other_commands(self):
        screen = FakeScreen([32, 10])                  # Space (pause kz), then Enter (use kz)
        seen = []

        def runner(argv, out, err):
            seen.append((list(argv), screen.shown[-1]))
            out.write("paused kz\n" if argv[0] == "pause" else "now on kz\n")
            return 0

        with mock.patch.object(picker.curses, "napms"):
            self.assertEqual(picker._session(screen, self.p, self.kc, runner, lambda: NOW), 0)
        (pause, pause_screen), (use, use_screen) = seen
        self.assertEqual((pause, use), (["pause", "kz"], ["use", "kz"]))
        self.assertFalse(any("switching to" in line for line in pause_screen))
        self.assertIn("switching to kz…", use_screen)
        self.assertIn("now on kz", screen.shown[-1])


if __name__ == "__main__":
    unittest.main()
