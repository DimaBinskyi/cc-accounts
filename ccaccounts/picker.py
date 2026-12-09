"""The picker: what `acct` with no arguments shows on a terminal. A small full-screen list of the Claude
accounts; the arrow keys move, Enter switches to the marked account, and a few keys do the rest.

Everything that can be decided is decided without curses: `PickerModel` (what each key means, as the
`acct` arguments to run), `load_model` (the rows come from the same `cli.status_view` as `acct status`),
and the small helpers `screen_lines`, `result_line`, `switching_line`, `cursor_after`, `key_name`,
`edit_line`, `picked` and `fit`. The curses loop (`run`) only reads keys, draws those lines and hands the
commands to `cli.main`, so the picker has no second implementation of anything. It never exits with a
traceback.

Nothing here prints a token: the screen shows `status` lines and one-line command results.
"""
import contextlib
import curses
import io
import locale
import os
import re
import sys
import time
from typing import Any, Callable, List, Optional, Sequence, Tuple

from ccaccounts import cli, store
from ccaccounts.paths import Paths

TITLE = "Claude accounts"
HELP_LINES = ("↑↓ move · Enter use · Space pause/resume · [ ] priority",
              "l lock/unlock · r rename · a add · q/Esc close")
NO_ACCOUNTS = "no accounts yet; press a to add one"
CLOSE_DELAY_MS = 800        # how long the result of a successful Enter stays on screen before the picker closes
ESC_DELAY = "25"            # milliseconds curses waits after Esc for the rest of a key sequence
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_CHAR_KEYS = {"[": "[", "]": "]", "l": "l", "r": "r", "a": "a", "q": "q"}

Prompt = Callable[[str], Optional[str]]
Runner = Callable[[List[str], Any, Any], int]       # (argv, out, err) -> exit code, like cli.main


class PickerModel:
    """The list and the cursor, and what each key means. No curses and no I/O.

    `rows` are the display lines (one per account, as `status` prints them), `names` the account names in
    the same order, `active` the account in use (the cursor starts on it), `paused` the names that are
    paused, `locked` the locked name and `prompt` the function `r` and `a` ask their question with (it
    returns the answer, or None or "" when the person cancelled).
    """

    def __init__(self, rows: Sequence[str], names: Sequence[str], active: Optional[str], *,
                 paused: Sequence[str] = (), locked: Optional[str] = None, prompt: Optional[Prompt] = None):
        self.rows = list(rows)
        self.names = list(names)
        self.active = active
        self.paused = frozenset(paused)
        self.locked = locked
        self.prompt = prompt
        self.cursor = self.names.index(active) if active in self.names else 0
        self.done = False

    def key(self, k: str) -> Optional[List[str]]:
        """Handle one key: `UP DOWN ENTER SPACE [ ] l r a q ESC`. Returns the `acct` arguments to run, or
        None when there is nothing to run (a move, a closed prompt, an impossible or unknown key)."""
        if k in ("q", "ESC"):
            self.done = True
            return None
        if k == "a":
            answer = self._ask("Name for the new account:")
            return ["add", answer] if answer else None
        if not self.names:
            return None
        name = self.names[self.cursor]
        if k == "UP":
            self.cursor = max(self.cursor - 1, 0)
        elif k == "DOWN":
            self.cursor = min(self.cursor + 1, len(self.names) - 1)
        elif k == "ENTER":
            return ["use", name]
        elif k == "SPACE":
            return ["resume" if name in self.paused else "pause", name]
        elif k == "[":
            return self._moved(-1)
        elif k == "]":
            return self._moved(1)
        elif k == "l":
            return ["unlock"] if name == self.locked else ["lock", name]
        elif k == "r":
            answer = self._ask("New name for %s:" % name)
            return ["rename", name, answer] if answer else None
        return None

    def _moved(self, step: int) -> Optional[List[str]]:
        """`order` with the marked row one place up (-1) or down (1); None at the end of the list. The
        cursor is left alone: the screen loop puts it back on the account after the list is rebuilt."""
        other = self.cursor + step
        if not 0 <= other < len(self.names):
            return None
        order = list(self.names)
        order[self.cursor], order[other] = order[other], order[self.cursor]
        return ["order"] + order

    def _ask(self, question: str) -> Optional[str]:
        """The answer as typed (the command judges a name, not the model), None when cancelled."""
        answer = self.prompt(question) if self.prompt is not None else None
        return answer or None


# --------------------------------------------------------------------------- pure helpers

def load_model(p: Paths, kc, now: int, prompt: Optional[Prompt]) -> Tuple[PickerModel, str]:
    """A fresh model from the store, and the `status` summary line. Raises what loading raises."""
    s, st = store.load_settings(p), store.load_state(p)
    rows, summary = cli.status_view(p, kc, s, st, now)
    model = PickerModel(rows, [a.name for a in s.accounts], st.active,
                        paused=[a.name for a in s.accounts if a.paused], locked=s.lock, prompt=prompt)
    return model, summary


def result_line(out: str, err: str) -> str:
    """The one line to show for a finished command: its error line when it wrote one (a failure says
    why, whatever it printed before), else the last non-empty line it printed, else nothing."""
    for text in (err, out):
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if lines:
            return lines[-1]
    return ""


def cursor_after(names_before: Sequence[str], cursor: int, names_after: Sequence[str], args: Sequence[str]) -> int:
    """Where the cursor goes when the list is rebuilt after `args` ran: on the same account (found by name,
    so a reorder carries it along, and a rename that worked carries it to the new name), else where it
    was, kept inside the list."""
    if not names_after:
        return 0
    name = names_before[cursor] if 0 <= cursor < len(names_before) else None
    if (len(args) == 3 and args[0] == "rename" and args[1] == name
            and args[1] not in names_after and args[2] in names_after):
        name = args[2]
    if name in names_after:
        return list(names_after).index(name)
    return min(max(cursor, 0), len(names_after) - 1)


def switching_line(args: Sequence[str]) -> Optional[str]:
    """What the result line says while `use` or `lock` runs (a swap takes a few seconds): `switching to
    <name>…`. None for every other command."""
    if len(args) == 2 and args[0] in ("use", "lock"):
        return "switching to %s…" % args[1]
    return None


def picked(args: Sequence[str], code: int) -> bool:
    """True when the person has chosen an account and is done: `use` worked. The picker then closes."""
    return list(args[:1]) == ["use"] and code == 0


def fit(text: str, width: int) -> str:
    """`text` as one screen line of a window `width` wide: control characters become spaces (a label
    must not move the cursor or clear the screen) and the line is cut, never wrapped. One column stays
    free: writing into the last column of a window raises in curses."""
    return _CONTROL.sub(" ", text)[:max(width - 1, 0)]


def screen_lines(model: PickerModel, summary: str, result: str, width: int) -> List[str]:
    """Every line of the screen, top to bottom, cut to `width`: the title, the rows (`→ ` at the
    cursor), a blank line, the `status` summary, the last command's result and the two help lines."""
    lines = [TITLE]
    for number, row in enumerate(model.rows):
        lines.append(("→ " if number == model.cursor else "  ") + row)
    if not model.rows:
        lines.append("  " + NO_ACCOUNTS)
    lines += ["", summary, result, HELP_LINES[0], HELP_LINES[1]]
    return [fit(line, width) for line in lines]


def key_name(code: int) -> Optional[str]:
    """The model's name for a curses key code (`k` and `j` also move); None for a key it does not know."""
    if code in (curses.KEY_UP, ord("k")):
        return "UP"
    if code in (curses.KEY_DOWN, ord("j")):
        return "DOWN"
    if code in (10, 13, curses.KEY_ENTER):
        return "ENTER"
    if code == 32:
        return "SPACE"
    if code == 27:
        return "ESC"
    return _CHAR_KEYS.get(chr(code)) if 0 <= code < 128 else None


def edit_line(text: str, code: int) -> Tuple[str, Optional[str]]:
    """One key typed at a one-line prompt: the new text and how it ended (None while typing, "done" on
    Enter, "cancel" on Esc). Only printable ASCII is taken: an account name is nothing else."""
    if code in (10, 13, curses.KEY_ENTER):
        return text, "done"
    if code == 27:
        return text, "cancel"
    if code in (8, 127, curses.KEY_BACKSPACE):
        return text[:-1], None
    if 32 <= code < 127:
        return text + chr(code), None
    return text, None


def execute(args: List[str], runner: Runner) -> Tuple[int, str, str]:
    """Run one `acct` command through `runner`: (exit code, what it printed, what it complained of).
    An error that escapes the runner is a line too."""
    out, err = io.StringIO(), io.StringIO()
    try:
        code = runner(args, out, err)
    except Exception as error:                        # main never raises; a runner of another kind might
        return 1, out.getvalue(), cli._error_line(error) + "\n"
    return code, out.getvalue(), err.getvalue()


# --------------------------------------------------------------------------- the curses loop

def run(p: Paths, kc, *, runner: Optional[Runner] = None, now: Optional[Callable[[], float]] = None) -> int:
    """Show the picker until the person leaves; the exit code of `acct`. `runner(argv, out, err)` runs one
    command (by default `cli.main` on `p` and `kc`) and `now` is the clock; both are seams for tests."""
    clock = time.time if now is None else now
    run_command = runner if runner is not None else (
        lambda argv, out, err: cli.main(argv, out, err, paths=p, keychain=kc, now=clock))
    os.environ.setdefault("ESCDELAY", ESC_DELAY)       # Esc closes at once, not after a second
    with contextlib.suppress(locale.Error):
        locale.setlocale(locale.LC_ALL, "")            # so curses can draw → ▶ ↻
    try:
        return curses.wrapper(_session, p, kc, run_command, clock)
    except KeyboardInterrupt:
        return 0
    except curses.error as error:
        print("cannot open the account picker: %s" % error, file=sys.stderr)
        return 1
    except Exception as error:
        print(" ".join(_CONTROL.sub(" ", cli._error_line(error)).split()), file=sys.stderr)
        return 1


def _session(screen, p: Paths, kc, run_command: Runner, clock: Callable[[], float]) -> int:
    screen.keypad(True)
    _cursor(0)
    ask = _prompter(screen)
    model, summary = load_model(p, kc, int(clock()), ask)
    result = ""
    while not model.done:
        _draw(screen, model, summary, result)
        name = key_name(screen.getch())
        args = model.key(name) if name else None
        if args is None:
            continue
        if args[0] == "add":
            code, out, err = _execute_on_terminal(screen, args, run_command)
        else:
            waiting = switching_line(args)
            if waiting is not None:
                _draw(screen, model, summary, waiting)          # drawn and refreshed before the swap starts
            code, out, err = execute(args, run_command)
        result = result_line(out, err)
        try:
            fresh, fresh_summary = load_model(p, kc, int(clock()), ask)
        except Exception as error:                     # keep the list on screen and say what went wrong
            result = cli._error_line(error)
        else:
            fresh.cursor = cursor_after(model.names, model.cursor, fresh.names, args)
            model, summary = fresh, fresh_summary
        if picked(args, code):
            _draw(screen, model, summary, result)
            curses.napms(CLOSE_DELAY_MS)
            return 0
    return 0


def _cursor(visible: int) -> None:
    with contextlib.suppress(curses.error):
        curses.curs_set(visible)


def _draw(screen, model: PickerModel, summary: str, result: str) -> None:
    screen.erase()
    height, width = screen.getmaxyx()
    for row, line in enumerate(screen_lines(model, summary, result, width)):
        if row >= height:
            break
        with contextlib.suppress(curses.error):        # a window too small for the screen is not an error
            screen.addstr(row, 0, line)
    with contextlib.suppress(curses.error):
        screen.refresh()


def _prompter(screen) -> Prompt:
    """The `prompt` of a model: the question and what is typed, on the bottom line, echoed as typed."""

    def ask(question: str) -> Optional[str]:
        text, outcome = "", None
        _cursor(1)
        try:
            while outcome is None:
                height, width = screen.getmaxyx()
                with contextlib.suppress(curses.error):
                    screen.move(height - 1, 0)
                    screen.clrtoeol()
                    screen.addstr(height - 1, 0, fit(question + " " + text, width))
                    screen.refresh()
                text, outcome = edit_line(text, screen.getch())
        finally:
            _cursor(0)
        return text.strip() if outcome == "done" else None

    return ask


def _execute_on_terminal(screen, args: List[str], run_command: Runner) -> Tuple[int, str, str]:
    """`add` signs in through the browser and prints while it waits: curses steps aside, the command runs
    with the real terminal, its outcome is printed and the person presses Enter to come back."""
    curses.def_prog_mode()
    curses.endwin()
    try:
        code, out, err = execute(args, run_command)
        sys.stdout.write(out)
        sys.stdout.write(err)
        sys.stdout.flush()
        with contextlib.suppress(EOFError):
            input("Press Enter to return ")
    finally:
        curses.reset_prog_mode()
        screen.clear()                                 # the next draw repaints everything
    return code, out, err
