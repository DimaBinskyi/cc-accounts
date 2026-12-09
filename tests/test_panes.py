import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from ccaccounts.panes import (
    Cmux,
    continue_pane,
    input_is_empty,
    input_text,
    is_working,
    menu_open,
)
from ccaccounts.paths import CMUX_BIN

FIXTURES = Path(__file__).parent / "fixtures"
SURFACE = "11111111-2222-3333-4444-555555555555"


def _fixture(name):
    return (FIXTURES / ("screen_%s.txt" % name)).read_text(encoding="utf-8")


IDLE = _fixture("idle")
TYPED = _fixture("typed")
MENU = _fixture("menu")
WORKING = _fixture("working")


def _with_input(screen, text):
    """The screen with the content of its last `❯` line replaced by `text`."""
    lines = screen.split("\n")
    last = max(i for i, line in enumerate(lines) if line.startswith("❯"))
    lines[last] = "❯ " + text
    return "\n".join(lines)


CONTINUE_TYPED = _with_input(IDLE, "continue")
# The menu is up and an input box below it already reads "continue".
MENU_OVER_TYPED = MENU + "──────\n❯ continue\n──────\n  spike-session\n"


class FakeRun:
    """Stands in for subprocess.run. `read-screen` answers the scripted screens
    in order (the last one repeats); every other command succeeds unless its
    subcommand is in `fail`. Records every call. `raises` makes every call raise."""

    def __init__(self, screens=(), fail=(), raises=None):
        self.screens = list(screens)
        self.fail = set(fail)
        self.raises = raises
        self.calls = []
        self.kwargs = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        self.kwargs.append(kwargs)
        if self.raises is not None:
            raise self.raises
        sub = argv[1]
        if sub in self.fail:
            return subprocess.CompletedProcess(argv, 1, "", "failed")
        if sub == "read-screen":
            screen = self.screens.pop(0) if len(self.screens) > 1 else (self.screens[0] if self.screens else "")
            return subprocess.CompletedProcess(argv, 0, screen, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def steps(self):
        """What happened, in order: read, text:<t>, key:<k>, notify."""
        out = []
        for argv in self.calls:
            sub = argv[1]
            if sub == "read-screen":
                out.append("read")
            elif sub == "send":
                out.append("text:" + argv[-1])
            elif sub == "send-key":
                out.append("key:" + argv[-1])
            else:
                out.append(sub)
        return out


def _cmux(**kwargs):
    run = FakeRun(**kwargs)
    return Cmux(bin="/fake/cmux", run=run), run


class DetectionTests(unittest.TestCase):
    def test_input_empty_and_typed(self):
        self.assertTrue(input_is_empty(IDLE))
        self.assertFalse(input_is_empty(TYPED))
        self.assertEqual(input_text(IDLE), "")
        self.assertEqual(input_text(TYPED), "half a sentence")

    def test_last_prompt_line_wins_over_earlier_messages(self):
        # IDLE holds "❯ some old message" higher up; the input line is the last one.
        self.assertIn("❯ some old message", IDLE)
        self.assertEqual(input_text(IDLE), "")
        old_last = "❯ \n  status line\n❯ old message that scrolled\n"
        self.assertEqual(input_text(old_last), "old message that scrolled")

    def test_no_prompt_line_is_not_empty(self):
        self.assertFalse(input_is_empty(""))
        self.assertFalse(input_is_empty("just output\nno prompt here\n"))
        self.assertIsNone(input_text(""))
        self.assertIsNone(input_text("just output\n"))
        # a prompt sign that is not at the start of the line does not count
        self.assertIsNone(input_text("  ❯ indented\n"))

    def test_no_break_space_and_bare_prompt_count_as_empty(self):
        for tail in (" ", "\u00a0", "", "\u00a0 \u00a0", "   \t", "\u00a0\u00a0"):
            screen = "⏺ DONE\n──────\n❯" + tail + "\n──────\n  status\n"
            self.assertTrue(input_is_empty(screen), repr(tail))
            self.assertEqual(input_text(screen), "", repr(tail))
        self.assertFalse(input_is_empty("❯"))  # no closing rule after it: the box's end is unseen
        self.assertTrue(input_is_empty("❯\n──────"))
        self.assertFalse(input_is_empty("❯ hello"))
        self.assertEqual(input_text("❯ hello\u00a0"), "hello")

    def test_blank_prompt_line_with_a_draft_below_is_not_empty(self):
        # Shift+Enter: the first `❯` line is blank, the draft sits on a continuation line.
        draft = IDLE.replace("\n❯ \n──", "\n❯ \n  my draft on line two\n──")
        self.assertIn("my draft on line two", draft)
        self.assertEqual(input_text(draft), "")  # input_text itself only reads the `❯` line
        self.assertFalse(input_is_empty(draft))
        two_lines = IDLE.replace("\n❯ \n──", "\n❯ \n  \n  second\n  third\n──")
        self.assertFalse(input_is_empty(two_lines))
        # a draft that starts on the `❯` line is not empty either
        self.assertFalse(input_is_empty(TYPED))

    def test_blank_lines_between_prompt_and_closing_rule_are_still_empty(self):
        rule = "─" * 10
        for between in ("", "\n", "\n   \n", "\n\u00a0\n\n  \t\n"):
            screen = "⏺ DONE\n" + rule + "\n❯ \n" + between + rule + "\n  status\n"
            self.assertTrue(input_is_empty(screen), repr(between))
        self.assertTrue(input_is_empty(IDLE))

    def test_blank_prompt_line_without_a_closing_rule_is_not_empty(self):
        rule = "─" * 10
        self.assertFalse(input_is_empty("⏺ DONE\n" + rule + "\n❯ \n"))
        self.assertFalse(input_is_empty("⏺ DONE\n" + rule + "\n❯ "))
        self.assertFalse(input_is_empty("⏺ DONE\n" + rule + "\n❯ \n  spike-session\n  ⏵⏵ auto mode on\n"))
        self.assertFalse(input_is_empty("❯ \n\n\n"))
        # a rule ABOVE the prompt line is the opening rule, not the closing one
        self.assertFalse(input_is_empty(IDLE.split("\n──")[0] + "\n──────────\n❯ \n  status\n"))
        # an indented rule-like line is not a rule (a line must start with `─`)
        self.assertFalse(input_is_empty("❯ \n  ──────\n  status\n"))

    def test_menu_and_working_detection(self):
        self.assertTrue(menu_open(MENU))
        self.assertFalse(menu_open(IDLE))
        self.assertFalse(menu_open(WORKING))
        self.assertFalse(menu_open(""))
        self.assertTrue(is_working(WORKING))
        self.assertFalse(is_working(IDLE))
        self.assertFalse(is_working(MENU))
        self.assertFalse(is_working(""))
        for line in ("1. Stop and wait for limit to reset", "2. Don\u2019t continue automatically",
                     "3. Switch to usage credits", "4. Upgrade your plan"):
            self.assertIn(line, MENU)


    def test_the_phrase_quoted_in_a_conversation_is_not_a_menu(self):
        above = IDLE.split("\n")
        quoted = [
            "⏺ The menu said: Stop and wait for limit to reset",
            "⏺ It showed\n  ❯ 1. Stop and wait for limit to reset\n  and I picked it",         # no footer
            "⏺ Footer only:\n  Enter to confirm · Esc to cancel",                                  # no selector
        ]
        for text in quoted:
            screen = "\n".join(above[:2] + text.split("\n") + above[2:])
            with self.subTest(text):
                self.assertFalse(menu_open(screen))
        # the whole menu, quoted further up than the last 15 lines
        far = MENU + "\n".join("⏺ line %d" % n for n in range(15)) + "\n" + IDLE
        self.assertFalse(menu_open(far))

    def test_the_menu_is_its_selector_and_footer_near_the_bottom(self):
        self.assertTrue(menu_open(MENU))
        self.assertTrue(menu_open(MENU + "\n\n\n\n"))                   # blank lines at the end do not count
        self.assertTrue(menu_open(MENU.replace("  ❯ 1.", "❯ 1.")))       # any leading spaces, or none
        self.assertFalse(menu_open(MENU.replace("❯ 1.", "  1.")))        # the selector is on another option

    def test_real_menu_screen_is_a_menu_and_never_an_empty_input(self):
        # Captured from a real limit menu: the selector `❯` is indented, and the menu
        # takes the place of the input box (no input line, no rules below it).
        self.assertTrue(menu_open(MENU))
        self.assertFalse(input_is_empty(MENU))
        self.assertFalse(is_working(MENU))
        self.assertIn("  ❯ 1. Stop and wait for limit to reset", MENU)
        self.assertIn("\u2019", MENU)
        self.assertIn("▔▔▔▔▔", MENU)
        self.assertIsNone(input_text(MENU))  # the indented selector is not an input line
        # with earlier messages above it, the screen is still not an empty input
        self.assertFalse(input_is_empty("❯ some old message\n" + MENU))


class CmuxCallTests(unittest.TestCase):
    def test_argv_for_each_command(self):
        cmux, run = _cmux(screens=["hello\n"])
        self.assertEqual(cmux.screen(SURFACE), "hello\n")
        self.assertEqual(cmux.screen(SURFACE, lines=7), "hello\n")
        self.assertTrue(cmux.send_text(SURFACE, "continue"))
        self.assertTrue(cmux.send_key(SURFACE, "enter"))
        self.assertTrue(cmux.send_key(SURFACE, "escape"))
        self.assertTrue(cmux.notify("Title", "Body text"))
        self.assertEqual(run.calls, [
            ["/fake/cmux", "read-screen", "--surface", SURFACE, "--lines", "40"],
            ["/fake/cmux", "read-screen", "--surface", SURFACE, "--lines", "7"],
            ["/fake/cmux", "send", "--surface", SURFACE, "continue"],
            ["/fake/cmux", "send-key", "--surface", SURFACE, "enter"],
            ["/fake/cmux", "send-key", "--surface", SURFACE, "escape"],
            ["/fake/cmux", "notify", "--title", "Title", "--body", "Body text"],
        ])

    def test_default_binary_is_the_app_bundle_one(self):
        run = FakeRun(screens=["x"])
        Cmux(run=run).screen(SURFACE)
        self.assertEqual(run.calls[0][0], CMUX_BIN)

    def test_every_call_is_quiet_with_a_20_second_timeout(self):
        cmux, run = _cmux(screens=["x"])
        with mock.patch.dict(os.environ, {"CMUX_QUIET": "0", "CC_TEST_MARKER": "kept"}):
            cmux.screen(SURFACE)
            cmux.send_text(SURFACE, "continue")
            cmux.send_key(SURFACE, "enter")
            cmux.notify("t", "b")
        self.assertEqual(len(run.kwargs), 4)
        for kwargs in run.kwargs:
            self.assertEqual(kwargs["env"]["CMUX_QUIET"], "1")
            self.assertEqual(kwargs["env"]["CC_TEST_MARKER"], "kept")  # the rest of the environment is kept
            self.assertEqual(kwargs["timeout"], 20)
            self.assertTrue(kwargs["capture_output"])
            self.assertTrue(kwargs["text"])

    def test_failed_exit_code_is_failure(self):
        cmux, run = _cmux(screens=["x"], fail={"read-screen", "send", "send-key", "notify"})
        self.assertEqual(cmux.screen(SURFACE), "")
        self.assertFalse(cmux.send_text(SURFACE, "continue"))
        self.assertFalse(cmux.send_key(SURFACE, "enter"))
        self.assertFalse(cmux.notify("t", "b"))

    def test_timeout_and_missing_binary_never_raise(self):
        for error in (subprocess.TimeoutExpired(["cmux"], 20), FileNotFoundError("cmux"),
                      PermissionError("cmux"), subprocess.SubprocessError("boom")):
            cmux, run = _cmux(raises=error)
            self.assertEqual(cmux.screen(SURFACE), "", repr(error))
            self.assertFalse(cmux.send_text(SURFACE, "continue"), repr(error))
            self.assertFalse(cmux.send_key(SURFACE, "enter"), repr(error))
            self.assertFalse(cmux.send_key(SURFACE, "escape"), repr(error))
            self.assertFalse(cmux.notify("t", "b"), repr(error))
            self.assertEqual(len(run.calls), 5)

    def test_value_error_and_undecodable_output_never_raise(self):
        embedded_nul = ValueError("embedded null byte")
        undecodable = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        self.assertIsInstance(undecodable, ValueError)
        for error in (embedded_nul, undecodable):
            cmux, run = _cmux(raises=error)
            self.assertEqual(cmux.screen(SURFACE), "", repr(error))
            self.assertFalse(cmux.send_text(SURFACE, "continue"), repr(error))
            self.assertFalse(cmux.send_key(SURFACE, "enter"), repr(error))
            self.assertFalse(cmux.notify("title", "body"), repr(error))
            self.assertFalse(cmux.notify("ti\x00tle", "bo\x00dy"), repr(error))
            self.assertEqual(len(run.calls), 5)

    def test_surface_must_be_a_uuid_or_a_surface_ref(self):
        # `cmux ... --surface ""` falls back to the FOCUSED pane, so anything that is not
        # a real address must be refused here, before cmux is called.
        refused = [
            "", " ", "   ", "\t", "\n", "-x", "--help", "-", "--surface",
            SURFACE + " ", " " + SURFACE, SURFACE + "\n", SURFACE + "\x00", SURFACE[:8] + "\x00" + SURFACE[9:],
            "\x00", SURFACE[:-1], SURFACE + "0", SURFACE.replace("-", ""), "{" + SURFACE + "}",
            SURFACE.replace("1", "g", 1), "0" * 36, "１１１１１１１１" + SURFACE[8:],  # fullwidth digits
            "surface:", "surface:abc", "surface:12 ", " surface:12", "surface:12\n", "surface:-1",
            "surface:1\x00", "Surface:1", "surface 1", "surface:\u0661\u0662", "pane:1", "workspace:1", None,
        ]
        cmux, run = _cmux(screens=["live screen"])
        for surface in refused:
            self.assertEqual(cmux.screen(surface), "", repr(surface))
            self.assertFalse(cmux.send_text(surface, "continue"), repr(surface))
            self.assertFalse(cmux.send_key(surface, "enter"), repr(surface))
            self.assertFalse(cmux.send_key(surface, "escape"), repr(surface))
        self.assertEqual(run.calls, [])

    def test_a_uuid_and_a_surface_ref_are_accepted(self):
        accepted = [SURFACE, SURFACE.upper(), "AbCdEf01-2345-6789-aBcD-eF0123456789",
                    "surface:1000050020", "surface:1", "surface:0042"]
        for surface in accepted:
            cmux, run = _cmux(screens=["live screen"])
            self.assertEqual(cmux.screen(surface), "live screen", surface)
            self.assertTrue(cmux.send_text(surface, "continue"), surface)
            self.assertTrue(cmux.send_key(surface, "enter"), surface)
            self.assertEqual([c[3] for c in run.calls], [surface] * 3, surface)  # passed through unchanged

    def test_split_below_argv_and_the_usual_call_settings(self):
        cmux, run = _cmux()
        with mock.patch.dict(os.environ, {"CMUX_QUIET": "0"}):
            self.assertTrue(cmux.split_below(SURFACE, "'/repo/acct'; exit"))
        self.assertEqual(run.calls, [["/fake/cmux", "new-split", "down", "--surface", SURFACE, "--focus", "true",
                                      "--command", "'/repo/acct'; exit"]])
        self.assertEqual(run.kwargs[0]["env"]["CMUX_QUIET"], "1")
        self.assertEqual(run.kwargs[0]["timeout"], 20)

    def test_split_below_accepts_a_surface_ref(self):
        cmux, run = _cmux()
        self.assertTrue(cmux.split_below("surface:7", "acct; exit"))
        self.assertEqual(run.calls[0][4], "surface:7")

    def test_split_below_refuses_a_surface_that_is_not_an_address(self):
        # Without --surface cmux splits the FOCUSED pane, so an empty or odd value must never get through.
        cmux, run = _cmux()
        for surface in ("", " ", "-x", "--focus", SURFACE + " ", SURFACE + "\n", SURFACE[:-1], "surface:",
                        "surface:abc", "pane:1", None):
            self.assertFalse(cmux.split_below(surface, "acct; exit"), repr(surface))
        self.assertEqual(run.calls, [])

    def test_split_below_refuses_a_command_with_a_newline_or_other_control_character(self):
        cmux, run = _cmux()
        for command in ("acct; exit\n", "\nacct", "acct\nrm x", "acct\r", "a\r\nb", "acct\x00", "\x1b[A", "a\tb",
                        "\x7f", "", None):
            self.assertFalse(cmux.split_below(SURFACE, command), repr(command))
        self.assertEqual(run.calls, [])

    def test_split_below_is_false_when_cmux_fails_and_never_raises(self):
        cmux, run = _cmux(fail={"new-split"})
        self.assertFalse(cmux.split_below(SURFACE, "acct; exit"))
        for error in (subprocess.TimeoutExpired(["cmux"], 20), FileNotFoundError("cmux"), ValueError("nul")):
            cmux, run = _cmux(raises=error)
            self.assertFalse(cmux.split_below(SURFACE, "acct; exit"), repr(error))

    def test_send_key_rejects_other_keys(self):
        cmux, run = _cmux()
        for key in ("down", "up", "tab", "Enter", "ENTER", "ctrl+c", "", "enter ", "enter\n", "escape enter"):
            self.assertFalse(cmux.send_key(SURFACE, key), repr(key))
        self.assertEqual(run.calls, [])

    def test_send_text_refuses_newline_so_it_cannot_submit(self):
        cmux, run = _cmux()
        for text in ("continue\n", "\ncontinue", "con\ntinue", "continue\r", "continue\r\n", "a\rb"):
            self.assertFalse(cmux.send_text(SURFACE, text), repr(text))
        self.assertEqual(run.calls, [])

    def test_send_text_refuses_a_backslash_because_cmux_reads_escape_sequences(self):
        # `cmux send` turns a literal backslash-n into Enter: "a\\nb" submits "a".
        cmux, run = _cmux()
        for text in ("a\\nb", "\\n", "continue\\n", "a\\rb", "a\\tb", "\\", "C:\\dir"):
            self.assertIn("\\", text)
            self.assertFalse(cmux.send_text(SURFACE, text), repr(text))
        self.assertEqual(run.calls, [])
        self.assertTrue(cmux.send_text(SURFACE, "continue"))  # plain text still goes through
        self.assertEqual(len(run.calls), 1)

    def test_send_text_refuses_other_control_characters(self):
        cmux, run = _cmux()
        for text in ("continue\x00", "\x1b", "a\tb", "\x03", "\x7f"):
            self.assertFalse(cmux.send_text(SURFACE, text), repr(text))
        self.assertEqual(run.calls, [])


class ContinuePaneTests(unittest.TestCase):
    def setUp(self):
        self.sleeps = []

    def _continue(self, cmux):
        return continue_pane(cmux, SURFACE, sleep=self.sleeps.append)

    def test_continue_types_then_enter(self):
        cmux, run = _cmux(screens=[IDLE, CONTINUE_TYPED])
        self.assertEqual(self._continue(cmux), "typed")
        self.assertEqual(run.steps(), ["read", "text:continue", "read", "key:enter"])
        self.assertEqual(self.sleeps, [1])  # one second after typing, before the check

    def test_continue_closes_menu_with_escape_only(self):
        cmux, run = _cmux(screens=[MENU, IDLE, CONTINUE_TYPED])
        self.assertEqual(self._continue(cmux), "typed")
        steps = run.steps()
        self.assertEqual(steps, ["read", "key:escape", "read", "text:continue", "read", "key:enter"])
        self.assertEqual(steps.count("key:escape"), 1)
        self.assertEqual(steps.count("key:enter"), 1)
        # Enter comes only after the text, and nothing but a read sits between Esc and the text.
        self.assertGreater(steps.index("key:enter"), steps.index("text:continue"))
        self.assertEqual(steps[steps.index("key:escape") + 1], "read")
        self.assertEqual(self.sleeps, [1, 1])  # after Esc, after typing

    def test_menu_still_open_after_escape_sends_nothing_more(self):
        cmux, run = _cmux(screens=[MENU, MENU])
        self.assertEqual(self._continue(cmux), "menu")
        self.assertEqual(run.steps(), ["read", "key:escape", "read"])
        self.assertEqual(self.sleeps, [1])

    def test_pane_vanishes_after_escape(self):
        cmux, run = _cmux(screens=[MENU, ""])
        self.assertEqual(self._continue(cmux), "gone")
        self.assertEqual(run.steps(), ["read", "key:escape", "read"])

    def test_continue_skips_when_user_typed(self):
        cmux, run = _cmux(screens=[TYPED])
        self.assertEqual(self._continue(cmux), "skipped-input")
        self.assertEqual(run.steps(), ["read"])
        self.assertEqual(self.sleeps, [])

    def test_continue_skips_when_working(self):
        cmux, run = _cmux(screens=[WORKING])
        self.assertEqual(self._continue(cmux), "working")
        self.assertEqual(run.steps(), ["read"])

    def test_an_idle_pane_quoting_the_phrase_is_typed_into_without_esc(self):
        quoting = IDLE.replace("\n❯ \n", "\n⏺ The menu said: Stop and wait for limit to reset\n❯ \n", 1)
        self.assertNotEqual(quoting, IDLE)
        cmux, run = _cmux(screens=[quoting, _with_input(quoting, "continue")])
        self.assertEqual(self._continue(cmux), "typed")
        self.assertEqual(run.steps(), ["read", "text:continue", "read", "key:enter"])

    def test_a_working_pane_that_shows_the_menu_gets_no_key_at_all(self):
        for screen in (WORKING + MENU, MENU + WORKING.split("\n", 1)[1]):
            cmux, run = _cmux(screens=[screen])
            self.assertEqual(self._continue(cmux), "working")
            self.assertEqual(run.steps(), ["read"])
        self.assertEqual(self.sleeps, [])

    def test_working_after_escape_is_working(self):
        cmux, run = _cmux(screens=[MENU, WORKING])
        self.assertEqual(self._continue(cmux), "working")
        self.assertEqual(run.steps(), ["read", "key:escape", "read"])

    def test_working_after_typing_gets_no_enter(self):
        working_typed = _with_input(WORKING, "continue")
        self.assertEqual(input_text(working_typed), "continue")
        cmux, run = _cmux(screens=[IDLE, working_typed])
        self.assertEqual(self._continue(cmux), "working")
        self.assertEqual(run.steps(), ["read", "text:continue", "read"])
        self.assertNotIn("key:enter", run.steps())

    def test_blank_prompt_line_with_a_draft_below_is_skipped_and_nothing_is_sent(self):
        draft = IDLE.replace("\n❯ \n──", "\n❯ \n  my draft on line two\n──")
        cmux, run = _cmux(screens=[draft])
        self.assertEqual(self._continue(cmux), "skipped-input")
        self.assertEqual(run.steps(), ["read"])
        self.assertEqual(self.sleeps, [])

    def test_blank_prompt_line_without_a_closing_rule_is_skipped_and_nothing_is_sent(self):
        cut = IDLE.split("\n❯ \n")[0] + "\n❯ \n"  # the screen ends right after the `❯` line
        self.assertTrue(cut.endswith("❯ \n"))
        cmux, run = _cmux(screens=[cut])
        self.assertEqual(self._continue(cmux), "skipped-input")
        self.assertEqual(run.steps(), ["read"])

    def test_draft_below_a_blank_prompt_line_after_escape_is_skipped(self):
        draft = IDLE.replace("\n❯ \n──", "\n❯ \n  my draft on line two\n──")
        cmux, run = _cmux(screens=[MENU, draft])
        self.assertEqual(self._continue(cmux), "skipped-input")
        self.assertEqual(run.steps(), ["read", "key:escape", "read"])

    def test_pane_without_prompt_line_is_skipped(self):
        cmux, run = _cmux(screens=["some output\nno input box here\n"])
        self.assertEqual(self._continue(cmux), "skipped-input")
        self.assertEqual(run.steps(), ["read"])

    def test_menu_closed_by_escape_then_user_input_present(self):
        cmux, run = _cmux(screens=[MENU, TYPED])
        self.assertEqual(self._continue(cmux), "skipped-input")
        self.assertEqual(run.steps(), ["read", "key:escape", "read"])

    def test_continue_pane_with_an_empty_or_odd_surface_is_gone_and_sends_nothing(self):
        for surface in ("", "   ", "-x", SURFACE + " ", "surface:", None):
            cmux, run = _cmux(screens=[IDLE])
            self.assertEqual(continue_pane(cmux, surface, sleep=self.sleeps.append), "gone", repr(surface))
            self.assertEqual(run.calls, [], repr(surface))
        self.assertEqual(self.sleeps, [])

    def test_continue_pane_gone(self):
        # Review Focus 4: the binary is missing / the call fails -> "gone"
        cmux, run = _cmux(raises=FileNotFoundError("cmux"))
        self.assertEqual(self._continue(cmux), "gone")
        self.assertEqual(len(run.calls), 1)
        cmux, run = _cmux(raises=subprocess.TimeoutExpired(["cmux"], 20))
        self.assertEqual(self._continue(cmux), "gone")
        cmux, run = _cmux(screens=[""])
        self.assertEqual(self._continue(cmux), "gone")
        self.assertEqual(run.steps(), ["read"])

    def test_failed_send_text_means_gone_and_no_enter(self):
        cmux, run = _cmux(screens=[IDLE, CONTINUE_TYPED], fail={"send"})
        self.assertEqual(self._continue(cmux), "gone")
        self.assertEqual(run.steps(), ["read", "text:continue"])

    def test_menu_appearing_after_typing_gets_no_enter(self):
        self.assertTrue(menu_open(MENU_OVER_TYPED))
        self.assertEqual(input_text(MENU_OVER_TYPED), "continue")
        cmux, run = _cmux(screens=[IDLE, MENU_OVER_TYPED])
        self.assertEqual(self._continue(cmux), "menu")
        self.assertEqual(run.steps(), ["read", "text:continue", "read"])

    def test_other_text_on_the_input_line_after_typing_gets_no_enter(self):
        for after in (_with_input(IDLE, "continue please"), _with_input(IDLE, "xcontinue"),
                      _with_input(IDLE, "Continue"), TYPED, IDLE):
            cmux, run = _cmux(screens=[IDLE, after])
            self.assertEqual(self._continue(cmux), "skipped-input", after)
            self.assertEqual(run.steps(), ["read", "text:continue", "read"])
            self.assertNotIn("key:enter", run.steps())

    def test_pane_vanishes_after_typing_gets_no_enter(self):
        cmux, run = _cmux(screens=[IDLE, ""])
        self.assertEqual(self._continue(cmux), "gone")
        self.assertEqual(run.steps(), ["read", "text:continue", "read"])

    def test_no_prompt_line_after_typing_gets_no_enter(self):
        cmux, run = _cmux(screens=[IDLE, "some output\n"])
        self.assertEqual(self._continue(cmux), "skipped-input")
        self.assertNotIn("key:enter", run.steps())

    def test_no_break_space_before_the_typed_word_still_matches(self):
        screen = IDLE.replace("\n❯ \n", "\n❯\u00a0continue\n")
        self.assertIn("❯\u00a0continue", screen)
        self.assertEqual(input_text(screen), "continue")
        cmux, run = _cmux(screens=[IDLE, screen])
        self.assertEqual(self._continue(cmux), "typed")
        self.assertEqual(run.steps(), ["read", "text:continue", "read", "key:enter"])

    def test_failed_enter_is_not_reported_as_typed(self):
        cmux, run = _cmux(screens=[IDLE, CONTINUE_TYPED], fail={"send-key"})
        self.assertEqual(self._continue(cmux), "gone")
        self.assertEqual(run.steps(), ["read", "text:continue", "read", "key:enter"])

    def test_enter_is_never_sent_while_a_menu_is_on_screen(self):
        # Every shape of screen that shows the menu, at any of the three reads.
        shapes = [
            [MENU, MENU],
            [IDLE, MENU],
            [IDLE, MENU_OVER_TYPED],
            [MENU, IDLE, MENU],
            [MENU, IDLE, MENU_OVER_TYPED],
        ]
        for screens in shapes:
            cmux, run = _cmux(screens=screens)
            result = self._continue(cmux)
            self.assertEqual(result, "menu", screens)
            self.assertNotIn("key:enter", run.steps(), screens)


if __name__ == "__main__":
    unittest.main()
