import dataclasses
import os
import unittest
from pathlib import Path
from unittest import mock

from ccaccounts.paths import CMUX_BIN, LIVE_SERVICE, PARK_SERVICE, Paths

OVERRIDES = (
    "CC_ACCOUNTS_HOME",
    "STATUSLINE_STATE_DIR",
    "STATUSLINE_ACCOUNTS_CONF",
    "CC_ACCOUNTS_CLAUDE_JSON",
    "CC_ACCOUNTS_CLAUDE_DIR",
)


class PathsTests(unittest.TestCase):
    def env(self, **extra):
        base = {k: v for k, v in os.environ.items() if k not in OVERRIDES}
        base.update(extra)
        patcher = mock.patch.dict(os.environ, base, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_defaults_live_under_the_users_home(self):
        self.env(HOME="/h", USER="dima")
        p = Paths.from_env()
        self.assertEqual(p.home, Path("/h/.claude/accounts"))
        self.assertEqual(p.bar_dir, Path("/h/.claude/cache/statusline"))
        self.assertEqual(p.bar_conf, Path("/h/.claude/statusline-accounts.conf"))
        self.assertEqual(p.claude_json, Path("/h/.claude.json"))
        self.assertEqual(p.claude_dir, Path("/h/.claude"))
        self.assertEqual(p.user, "dima")

    def test_environment_overrides_every_location(self):
        self.env(
            HOME="/h",
            USER="dima",
            CC_ACCOUNTS_HOME="/t/home",
            STATUSLINE_STATE_DIR="/t/bar",
            STATUSLINE_ACCOUNTS_CONF="/t/bar.conf",
            CC_ACCOUNTS_CLAUDE_JSON="/t/claude.json",
            CC_ACCOUNTS_CLAUDE_DIR="/t/claude",
        )
        p = Paths.from_env()
        self.assertEqual(
            (p.home, p.bar_dir, p.bar_conf, p.claude_json, p.claude_dir),
            (Path("/t/home"), Path("/t/bar"), Path("/t/bar.conf"), Path("/t/claude.json"), Path("/t/claude")),
        )

    def test_environment_is_read_at_call_time(self):
        self.env(HOME="/h")
        before = Paths.from_env()
        self.env(CC_ACCOUNTS_HOME="/t/later")
        after = Paths.from_env()
        self.assertEqual(before.home, Path("/h/.claude/accounts"))
        self.assertEqual(after.home, Path("/t/later"))

    def test_empty_override_counts_as_unset(self):
        self.env(HOME="/h", CC_ACCOUNTS_HOME="")
        self.assertEqual(Paths.from_env().home, Path("/h/.claude/accounts"))

    def test_paths_are_immutable(self):
        self.env(HOME="/h")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            Paths.from_env().home = Path("/x")

    def test_constants(self):
        self.assertEqual(LIVE_SERVICE, "Claude Code-credentials")
        self.assertEqual(PARK_SERVICE, "cc-accounts")
        self.assertEqual(CMUX_BIN, "/Applications/cmux.app/Contents/Resources/bin/cmux")


if __name__ == "__main__":
    unittest.main()
