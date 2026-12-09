"""Keychain access through the macOS `security` CLI, and an in-memory fake for tests.

Writes follow Claude Code's own two routes: `security -i` on stdin while the
command line fits its 4032-character limit, plain arguments otherwise. Every
write is read back and compared.

Error messages name the service only. They never carry an account, a value,
`security`'s own output or the command line (it holds the item as hex).
"""
import json
import subprocess
from typing import Dict, Optional, Tuple

STDIN_LIMIT = 4032      # longest command line Claude Code sends through `security -i`
_NOT_FOUND = 44         # `security` exit code: the item does not exist
_TIMEOUT = 20
SECURITY = "/usr/bin/security"   # by absolute path: never whatever `security` the PATH finds first


class KeychainError(Exception):
    pass


def _check_name(service: str, account: str) -> None:
    """Names go inside double quotes on the `security -i` line: refuse anything
    that could end the quote or the line."""
    for name in (service, account):
        if not name or any(c in '"\\' or not " " <= c <= "~" for c in name):
            raise KeychainError("keychain service or account name has unsupported characters")


def _encode(obj: dict) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=True).encode("ascii").hex()


def _line(service: str, account: str, hexdata: str) -> str:
    return 'add-generic-password -U -a "%s" -s "%s" -X "%s"\n' % (account, service, hexdata)


def command_line(service: str, account: str, obj: dict) -> str:
    """The line `security -i` would read for this write, newline included.
    Its length decides stdin (<= 4032) or arguments (> 4032)."""
    _check_name(service, account)
    return _line(service, account, _encode(obj))


def _run(argv: list, service: str, stdin: Optional[str] = None) -> "subprocess.CompletedProcess":
    """Run `security` (argv[0] is SECURITY, by absolute path). Without `stdin` the command reads
    nothing: its standard input is /dev/null, never the caller's terminal."""
    try:
        if stdin is None:
            return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=_TIMEOUT)
        return subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        # TimeoutExpired carries the command line, i.e. the item as hex.
        raise KeychainError("the security command could not run for keychain service %r" % service) from None


def _parse(raw: str, service: str) -> dict:
    """`security -w` prints the stored text, or its hex when it is not printable."""
    raw = raw.strip()
    try:
        value = json.loads(raw)
        if isinstance(value, dict):
            return value
    except ValueError:
        pass
    try:
        value = json.loads(bytes.fromhex(raw).decode("utf-8"))
        if isinstance(value, dict):
            return value
    except ValueError:
        pass
    raise KeychainError("keychain service %r holds an item that is not a JSON object" % service)


def _not_written(service: str) -> KeychainError:
    return KeychainError("keychain service %r did not read back identically after writing" % service)


class SecurityKeychain:
    """The real Keychain, through `/usr/bin/security`."""

    def read(self, service: str, account: str) -> Optional[dict]:
        """The item as a dict, or None when it does not exist. Any other
        failure (locked keychain, access denied) is an error, not absence."""
        _check_name(service, account)
        p = _run([SECURITY, "find-generic-password", "-a", account, "-s", service, "-w"], service)
        if p.returncode == _NOT_FOUND:
            return None
        if p.returncode != 0:
            raise KeychainError("reading keychain service %r failed (security exit %d)" % (service, p.returncode))
        return _parse(p.stdout, service)

    def write(self, service: str, account: str, obj: dict) -> None:
        if "keychainOverflow" in obj:
            raise KeychainError("keychain service %r uses sealed overflow sections; refusing to write it" % service)
        _check_name(service, account)
        hexdata = _encode(obj)
        line = _line(service, account, hexdata)
        if len(line) <= STDIN_LIMIT:
            p = _run([SECURITY, "-i"], service, stdin=line)
        else:
            p = _run([SECURITY, "add-generic-password", "-U", "-a", account, "-s", service, "-X", hexdata], service)
        if p.returncode != 0:
            raise KeychainError("writing keychain service %r failed (security exit %d)" % (service, p.returncode))
        if self.read(service, account) != obj:
            raise _not_written(service)

    def delete(self, service: str, account: str) -> None:
        """Removes the item; no error when it is already absent."""
        _check_name(service, account)
        p = _run([SECURITY, "delete-generic-password", "-a", account, "-s", service], service)
        if p.returncode not in (0, _NOT_FOUND):
            raise KeychainError("deleting keychain service %r failed (security exit %d)" % (service, p.returncode))


def _clone(obj: dict) -> dict:
    """What a trip through the real keychain does to a value: JSON in, JSON out."""
    return json.loads(json.dumps(obj, separators=(",", ":"), ensure_ascii=True))


class FakeKeychain:
    """The same three methods on a dict, for tests."""

    def __init__(self) -> None:
        self.items = {}  # type: Dict[Tuple[str, str], dict]
        self.fail_next_write = False     # next write raises KeychainError and stores nothing
        self.corrupt_next_write = False  # next write stores a different value, so read-back fails

    def read(self, service: str, account: str) -> Optional[dict]:
        _check_name(service, account)
        item = self.items.get((service, account))
        return None if item is None else _clone(item)

    def write(self, service: str, account: str, obj: dict) -> None:
        if "keychainOverflow" in obj:
            raise KeychainError("keychain service %r uses sealed overflow sections; refusing to write it" % service)
        _check_name(service, account)
        if self.fail_next_write:
            self.fail_next_write = False
            raise KeychainError("writing keychain service %r failed (simulated)" % service)
        stored = _clone(obj)
        if self.corrupt_next_write:
            self.corrupt_next_write = False
            stored["_corrupted"] = True
        self.items[(service, account)] = stored
        if self.read(service, account) != obj:
            raise _not_written(service)

    def delete(self, service: str, account: str) -> None:
        _check_name(service, account)
        self.items.pop((service, account), None)
