"""Signing in to one more account through a temporary configuration folder.

`claude auth login` stores its login under the folder named by `CLAUDE_CONFIG_DIR`: in a keychain item
whose service is `Claude Code-credentials-<first 8 hex of sha256(folder path)>` (account: the user), and
the identity in `<folder>/.claude.json`. Running it with a folder of our own therefore signs in without
touching the login Claude Code is using. `sign_in` reads both, deletes the temporary item and folder
(whatever happened) and returns the login and the identity; only that one copy exists afterwards. A
sign-in that is killed cannot clean up: the next one removes such leftovers once they are an hour old.

Every error here is a fixed one-line text: nothing from the keychain item or the file is ever shown.
"""
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import time
import unicodedata
from pathlib import Path
from typing import Optional, Tuple

from ccaccounts.keychain import KeychainError
from ccaccounts.paths import LIVE_SERVICE, Paths

FOLDER_PREFIX = "signin-"
_FOLDER_NAME = re.compile(re.escape(FOLDER_PREFIX) + r"[0-9a-f]{8}")     # what `_make_folder` names
LEFTOVER_AGE = 3600          # a `signin-*` folder older than this is what a killed sign-in left behind


class SignInError(Exception):
    """The sign-in produced no usable login. The message is a fixed one-line text."""


def service_for(config_dir: str) -> str:
    """The keychain service Claude Code uses for the login of a configuration folder (the proven
    prototype's rule): the live service, `-`, the first 8 hex digits of sha256 of the NFC-normalised path."""
    path = unicodedata.normalize("NFC", config_dir)
    return LIVE_SERVICE + "-" + hashlib.sha256(path.encode("utf-8")).hexdigest()[:8]


def _make_folder(p: Paths) -> Path:
    p.home.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = p.home / (FOLDER_PREFIX + secrets.token_hex(4))
    os.mkdir(str(folder), 0o700)
    os.chmod(str(folder), 0o700)
    return folder


def _usable(login) -> bool:
    return isinstance(login, dict) and bool(login.get("refreshToken")) and bool(login.get("accountUuid"))


def _identity_of(folder: Path, login: dict) -> dict:
    """`oauthAccount` from the folder's `.claude.json`, when it belongs to `login`."""
    try:
        data = json.loads((folder / ".claude.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    identity = data.get("oauthAccount") if isinstance(data, dict) else None
    if not isinstance(identity, dict) or identity.get("accountUuid") != login["accountUuid"]:
        raise SignInError("the sign-in produced no matching account identity; nothing was changed")
    return identity


def _read_back(p: Paths, kc, service: str, folder: Path) -> Tuple[dict, dict]:
    item = kc.read(service, p.user)
    if not isinstance(item, dict):
        raise SignInError("the sign-in left no login in the keychain; nothing was changed")
    login = item.get("claudeAiOauth")
    if not _usable(login):
        raise SignInError("the sign-in produced no usable login; nothing was changed")
    return login, _identity_of(folder, login)


def _remove(kc, service: str, account: str, folder: Path) -> bool:
    """Delete the temporary keychain item and folder; True when both are gone."""
    gone = True
    try:
        kc.delete(service, account)
    except KeychainError:
        gone = False
    try:
        shutil.rmtree(str(folder))
    except FileNotFoundError:
        pass
    except OSError:
        gone = False
    return gone


def _sweep(p: Paths, kc, now: float) -> None:
    """Remove what a sign-in that was killed left behind: every `signin-*` folder in `Paths.home` not
    changed for LEFTOVER_AGE seconds, and the temporary keychain item its path names. A younger folder
    may belong to a sign-in that is still waiting at the browser and stays. When the item cannot be
    deleted the folder stays too (it is what names the item), and the next sign-in tries again; nothing
    here stops this sign-in."""
    try:
        entries = list(p.home.iterdir())
    except OSError:
        return
    for folder in entries:
        try:
            if (not _FOLDER_NAME.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir()
                    or folder.stat().st_mtime > now - LEFTOVER_AGE):
                continue
            kc.delete(service_for(str(folder)), p.user)
            shutil.rmtree(str(folder))
        except (KeychainError, OSError, ValueError):
            continue


def sign_in(p: Paths, kc, claude_bin: str, email: Optional[str], sso: bool, *,
            run=subprocess.run, clock=time.time) -> Tuple[dict, dict]:
    """Run `claude auth login --claudeai [--email ADDR] [--sso]` with the terminal attached, in a new
    folder `Paths.home/signin-<8 hex>` (0700). Returns (login, identity): the `claudeAiOauth` dict and the
    `oauthAccount` dict, with the same `accountUuid`. Raises SignInError, KeychainError (the temporary
    item could not be read) or whatever `run` raises, after removing the folder and the item. Leftovers
    of earlier sign-ins older than an hour are removed first (`_sweep`, `clock` gives the time)."""
    _sweep(p, kc, clock())
    folder = _make_folder(p)
    config_dir = str(folder)
    service = service_for(config_dir)
    argv = [claude_bin, "auth", "login", "--claudeai"]
    if email:
        argv += ["--email", email]
    if sso:
        argv.append("--sso")
    env = dict(os.environ)
    env["CLAUDE_CONFIG_DIR"] = config_dir
    try:
        try:
            done = run(argv, env=env)
        except OSError:
            raise SignInError("could not start claude; nothing was changed") from None
        if done.returncode != 0:
            raise SignInError("claude did not complete the sign-in; nothing was changed")
        result = _read_back(p, kc, service, folder)
    except BaseException:
        _remove(kc, service, p.user, folder)       # best effort: the first failure is the one to report
        raise
    if not _remove(kc, service, p.user, folder):
        raise SignInError("the temporary login could not be removed from the keychain or the disk; "
                          "remove %s and the folder %s by hand" % (service, folder.name))
    return result
