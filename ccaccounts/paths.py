"""Where everything lives. Read from the environment at call time, so tests can
point every location at a temporary directory."""
import getpass
import os
from dataclasses import dataclass
from pathlib import Path

LIVE_SERVICE = "Claude Code-credentials"
PARK_SERVICE = "cc-accounts"
CMUX_BIN = "/Applications/cmux.app/Contents/Resources/bin/cmux"


def _location(variable: str, default: Path) -> Path:
    value = os.environ.get(variable)
    return Path(value).expanduser() if value else default


@dataclass(frozen=True)
class Paths:
    home: Path          # $CC_ACCOUNTS_HOME or ~/.claude/accounts
    bar_dir: Path       # $STATUSLINE_STATE_DIR or ~/.claude/cache/statusline
    bar_conf: Path      # $STATUSLINE_ACCOUNTS_CONF or ~/.claude/statusline-accounts.conf
    claude_json: Path   # $CC_ACCOUNTS_CLAUDE_JSON or ~/.claude.json
    claude_dir: Path    # $CC_ACCOUNTS_CLAUDE_DIR or ~/.claude
    user: str           # $USER

    @staticmethod
    def from_env() -> "Paths":
        user_home = Path(os.path.expanduser("~"))
        return Paths(
            home=_location("CC_ACCOUNTS_HOME", user_home / ".claude" / "accounts"),
            bar_dir=_location("STATUSLINE_STATE_DIR", user_home / ".claude" / "cache" / "statusline"),
            bar_conf=_location("STATUSLINE_ACCOUNTS_CONF", user_home / ".claude" / "statusline-accounts.conf"),
            claude_json=_location("CC_ACCOUNTS_CLAUDE_JSON", user_home / ".claude.json"),
            claude_dir=_location("CC_ACCOUNTS_CLAUDE_DIR", user_home / ".claude"),
            user=os.environ.get("USER") or getpass.getuser(),
        )
