"""Reading a terminal pane and typing `continue` into it, through the `cmux` CLI.

This module types into a person's terminal, so every guard is on the way in:

- `send_key` only ever sends Enter or Esc; `send_text` refuses any control
  character and any backslash (cmux turns a literal backslash-n into Enter), so
  a text can never submit by itself.
- Esc is the only key sent to Claude Code's limit menu. Enter is never sent while
  that menu is on screen (one of its options spends paid credits), and never onto
  an input line that holds anything but the word just typed.

Nothing here raises: a missing binary, a timeout or a failing command is a
failed call (`""` for a screen, `False` for the rest).
"""
import os
import re
import subprocess
import time
from typing import List, Optional

from ccaccounts.paths import CMUX_BIN

_TIMEOUT = 20
_KEYS = ("enter", "escape")
_PROMPT = "❯"
_RULE = "─"
# The limit menu, by its own lines only: the selector on its first option and its footer, both among
# the last MENU_LINES lines of the screen. The phrase quoted in a conversation is not a menu.
_MENU_SELECTOR = re.compile(r"\s*❯ 1\. Stop and wait for limit to reset\s*")
_MENU_FOOTER = "Enter to confirm · Esc to cancel"
MENU_LINES = 15
_WORKING_MARK = "esc to interrupt"
_WORD = "continue"
# A pane is addressed by its UUID or by a cmux ref. cmux falls back to the pane the
# person is looking at when --surface is empty or blank, so nothing else may reach it.
_SURFACE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
                      r"|surface:[0-9]+")


def _is_surface(surface: str) -> bool:
    return isinstance(surface, str) and _SURFACE.fullmatch(surface) is not None


class Cmux:
    def __init__(self, bin: str = CMUX_BIN, run=subprocess.run):
        self._bin = bin
        self._run = run

    def _call(self, args: List[str]) -> Optional["subprocess.CompletedProcess"]:
        """The finished command when it exited with 0, else None."""
        env = dict(os.environ)
        env["CMUX_QUIET"] = "1"
        try:
            done = self._run([self._bin] + args, capture_output=True, text=True,
                             timeout=_TIMEOUT, env=env)
        except (OSError, subprocess.SubprocessError, ValueError):
            # ValueError: a NUL in an argument, or output that does not decode.
            return None
        return done if done.returncode == 0 else None

    def screen(self, surface: str, lines: int = 40) -> str:
        """The pane's text, or "" when the pane is gone, cmux fails or `surface`
        is not a UUID or a `surface:<n>` ref (cmux is then not called)."""
        if not _is_surface(surface):
            return ""
        done = self._call(["read-screen", "--surface", surface, "--lines", str(lines)])
        return (done.stdout or "") if done is not None else ""

    def send_text(self, surface: str, text: str) -> bool:
        """Types `text` without submitting it. Refuses (False, cmux not called):
        control characters (newline, carriage return, tab, Esc, ...), which a
        terminal takes as keys, and any backslash, because `cmux send` reads
        escape sequences itself: the characters a, backslash, n, b submit "a" as
        a line and leave "b" on the next one. Also refuses (False) a `surface`
        that is not a UUID or a `surface:<n>` ref, so text never goes to a pane
        cmux picks for itself."""
        if not _is_surface(surface):
            return False
        if "\\" in text or any(ord(c) < 32 or ord(c) == 127 for c in text):
            return False
        return self._call(["send", "--surface", surface, text]) is not None

    def send_key(self, surface: str, key: str) -> bool:
        if not _is_surface(surface) or key not in _KEYS:
            return False
        return self._call(["send-key", "--surface", surface, key]) is not None

    def notify(self, title: str, body: str) -> bool:
        return self._call(["notify", "--title", title, "--body", body]) is not None

    def split_below(self, surface: str, command: str) -> bool:
        """Opens a new pane below `surface`, focuses it and runs `command` there (the account picker).
        Refuses (False, cmux not called) a `surface` that is not a UUID or a `surface:<n>` ref, because
        cmux would then split the pane the person is looking at, and a `command` that is empty or holds a
        control character: a newline would end the command line early."""
        if not _is_surface(surface) or not isinstance(command, str) or command == "":
            return False
        if any(ord(c) < 32 or ord(c) == 127 for c in command):
            return False
        return self._call(["new-split", "down", "--surface", surface, "--focus", "true",
                           "--command", command]) is not None


def _last_prompt(lines: List[str]) -> Optional[int]:
    """Index of the last line that starts with `❯`: the input box. Earlier ones
    are the person's earlier messages."""
    found = None
    for i, line in enumerate(lines):
        if line.startswith(_PROMPT):
            found = i
    return found


def input_text(screen: str) -> Optional[str]:
    """What follows the `❯` on the last line that starts with it, stripped (an
    empty prompt gives ""). None when no line starts with `❯`."""
    lines = screen.split("\n")
    at = _last_prompt(lines)
    return None if at is None else lines[at][len(_PROMPT):].strip()


def input_is_empty(screen: str) -> bool:
    """True only when the input box is seen to be empty: nothing after the last
    `❯`, and nothing but blank lines between it and the closing rule (the next
    line that starts with `─`). A draft that goes on below a blank first line
    (Shift+Enter) is therefore not empty. With no `❯` line, or no closing rule
    after it, the end of the box is unseen and the answer is False: not typing
    is the safe side."""
    lines = screen.split("\n")
    at = _last_prompt(lines)
    if at is None or lines[at][len(_PROMPT):].strip() != "":
        return False
    for line in lines[at + 1:]:
        if line.startswith(_RULE):
            return True
        if line.strip() != "":
            return False
    return False


def menu_open(screen: str) -> bool:
    """The limit menu is on screen: its selector line (`❯ 1. Stop and wait for limit to reset`, any
    leading spaces) and its footer line are both among the last MENU_LINES lines (blank lines at the
    very end do not count)."""
    lines = screen.split("\n")
    while lines and lines[-1].strip() == "":
        lines.pop()
    tail = lines[-MENU_LINES:]
    return (any(_MENU_SELECTOR.fullmatch(line) for line in tail)
            and any(line.strip() == _MENU_FOOTER for line in tail))


def is_working(screen: str) -> bool:
    return _WORKING_MARK in screen


def continue_pane(cmux: Cmux, surface: str, sleep=time.sleep) -> str:
    """Types `continue` and Enter into a pane that is stalled on a limit.

    Returns:
      "typed"          Enter was sent: no menu on screen and the input line held
                       exactly the word just typed.
      "skipped-input"  the person's own text is in the input box, or the box
                       cannot be seen to be empty. Also returned when, after the
                       word was typed, the input line holds anything but exactly
                       that word: the typed word stays in the input box (maybe
                       among other text) and no Enter is sent.
      "working"        Claude is busy: seen before anything was sent (no key at
                       all, not even Esc), after Esc, or after the word was
                       typed (then the word stays in the input box, no Enter).
      "menu"           the limit menu would not close, or it appeared after the
                       word was typed. In the second case the word `continue` is
                       left in the input box and no Enter was sent.
      "gone"           no screen (the pane is gone, `surface` is not a valid
                       address, or a cmux call failed), or Enter failed.
    """
    screen = cmux.screen(surface)
    if screen == "":
        return "gone"
    if is_working(screen):
        return "working"

    if menu_open(screen):
        cmux.send_key(surface, "escape")
        sleep(1)
        screen = cmux.screen(surface)
        if screen == "":
            return "gone"
        if menu_open(screen):
            return "menu"
        if is_working(screen):
            return "working"

    if not input_is_empty(screen):
        return "skipped-input"

    if not cmux.send_text(surface, _WORD):
        return "gone"
    sleep(1)
    screen = cmux.screen(surface)
    if screen == "":
        return "gone"
    if menu_open(screen):
        return "menu"
    if is_working(screen):
        return "working"
    if input_text(screen) != _WORD:
        return "skipped-input"
    # Only now: no menu on screen, and the input line holds exactly the typed word.
    return "typed" if cmux.send_key(surface, "enter") else "gone"
