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
import subprocess
import time
from typing import List, Optional

from ccaccounts.paths import CMUX_BIN

_TIMEOUT = 20
_KEYS = ("enter", "escape")
_PROMPT = "❯"
_RULE = "─"
_MENU_MARK = "Stop and wait for limit to reset"
_WORKING_MARK = "esc to interrupt"
_WORD = "continue"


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
        except (OSError, subprocess.SubprocessError):
            return None
        return done if done.returncode == 0 else None

    def screen(self, surface: str, lines: int = 40) -> str:
        """The pane's text, or "" when the pane is gone or cmux fails."""
        done = self._call(["read-screen", "--surface", surface, "--lines", str(lines)])
        return (done.stdout or "") if done is not None else ""

    def send_text(self, surface: str, text: str) -> bool:
        """Types `text` without submitting it. Refuses (False, cmux not called):
        control characters (newline, carriage return, tab, Esc, ...), which a
        terminal takes as keys, and any backslash, because `cmux send` reads
        escape sequences itself: the characters a, backslash, n, b submit "a" as
        a line and leave "b" on the next one."""
        if "\\" in text or any(ord(c) < 32 or ord(c) == 127 for c in text):
            return False
        return self._call(["send", "--surface", surface, text]) is not None

    def send_key(self, surface: str, key: str) -> bool:
        if key not in _KEYS:
            return False
        return self._call(["send-key", "--surface", surface, key]) is not None

    def notify(self, title: str, body: str) -> bool:
        return self._call(["notify", "--title", title, "--body", body]) is not None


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
    return _MENU_MARK in screen


def is_working(screen: str) -> bool:
    return _WORKING_MARK in screen


def continue_pane(cmux: Cmux, surface: str, sleep=time.sleep) -> str:
    """Types `continue` and Enter into a pane that is stalled on a limit.

    Returns "typed", "skipped-input" (the person's own text is in the input box,
    or the box cannot be seen to be empty), "working", "menu" (the limit menu would not close) or "gone" (no
    screen, or a cmux call failed)."""
    screen = cmux.screen(surface)
    if screen == "":
        return "gone"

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
    if input_text(screen) != _WORD:
        return "skipped-input"
    # Only now: no menu on screen, and the input line holds exactly the typed word.
    return "typed" if cmux.send_key(surface, "enter") else "gone"
