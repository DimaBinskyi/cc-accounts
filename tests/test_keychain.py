import json
import os
import shlex
import subprocess
import unittest
from unittest import mock

from ccaccounts import keychain as kcmod
from ccaccounts.keychain import (
    FakeKeychain,
    KeychainError,
    SecurityKeychain,
    command_line,
)

SECRET = "SECRET-TOKEN-0123456789"


def _option(args, flag):
    return args[args.index(flag) + 1]


class FakeSecurity:
    """Stands in for subprocess.run: behaves like the `security` CLI on a dict.

    `output` picks what `find-generic-password -w` prints: "json" or "hex".
    `read_override` makes every read return that text instead (mismatch tests).
    """

    def __init__(self, output="json"):
        self.items = {}  # (service, account) -> hex string
        self.output = output
        self.read_override = None
        self.exit_code = 0  # forced exit code for every command when non-zero
        self.stderr = ""

    def __call__(self, argv, **kwargs):
        if argv == ["/usr/bin/security", "-i"]:
            assert "stdin" not in kwargs, kwargs
            args = shlex.split(kwargs["input"])
        else:
            assert argv[0] == "/usr/bin/security", argv
            assert kwargs.get("stdin") is subprocess.DEVNULL and "input" not in kwargs, kwargs
            args = argv[1:]
        return self._dispatch(argv, args)

    def _done(self, argv, code=0, out=""):
        return subprocess.CompletedProcess(argv, code, out, self.stderr)

    def _dispatch(self, argv, args):
        if self.exit_code:
            return self._done(argv, self.exit_code)
        verb = args[0]
        key = (_option(args, "-s"), _option(args, "-a"))
        if verb == "add-generic-password":
            self.items[key] = _option(args, "-X")
            return self._done(argv)
        if verb == "find-generic-password":
            if self.read_override is not None:
                return self._done(argv, 0, self.read_override + "\n")
            if key not in self.items:
                return self._done(argv, 44)
            hexdata = self.items[key]
            text = hexdata if self.output == "hex" else bytes.fromhex(hexdata).decode("ascii")
            return self._done(argv, 0, text + "\n")
        if verb == "delete-generic-password":
            if self.items.pop(key, None) is None:
                return self._done(argv, 44)
            return self._done(argv)
        raise AssertionError("unexpected security command: %s" % verb)


class SecurityKeychainTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeSecurity()
        patcher = mock.patch.object(kcmod.subprocess, "run", side_effect=self.fake)
        self.run = patcher.start()
        self.addCleanup(patcher.stop)
        self.kc = SecurityKeychain()

    def test_small_item_goes_through_stdin(self):
        self.kc.write("svc", "acc", {"a": "b"})
        calls = self.run.call_args_list
        self.assertEqual(calls[0].args[0], ["/usr/bin/security", "-i"])
        self.assertEqual(calls[0].kwargs["input"], command_line("svc", "acc", {"a": "b"}))
        self.assertEqual(self.kc.read("svc", "acc"), {"a": "b"})

    def test_large_item_goes_through_argv(self):
        obj = {"k": "x" * 3000}  # hex doubles it: line > 4032
        self.kc.write("svc", "acc", obj)
        argv = self.run.call_args_list[0].args[0]
        self.assertEqual(argv[:2], ["/usr/bin/security", "add-generic-password"])
        self.assertIn("-X", argv)
        self.assertIn("-U", argv)
        self.assertEqual(_option(argv, "-a"), "acc")
        self.assertEqual(_option(argv, "-s"), "svc")
        self.assertEqual(json.loads(bytes.fromhex(_option(argv, "-X"))), obj)
        self.assertIsNone(self.run.call_args_list[0].kwargs.get("input"))
        self.assertEqual(self.kc.read("svc", "acc"), obj)

    def test_boundary_is_4032_characters(self):
        # The line length is overhead + 2 * len(json); pick the account length
        # whose parity lets the line land exactly on 4032, then one more char.
        for account in ("acc", "acct"):
            filler = 4032 - len(command_line("svc", account, {"k": ""}))
            if filler % 2 == 0:
                break
        obj = {"k": "x" * (filler // 2)}
        at_limit = command_line("svc", account, obj)
        over_limit = command_line("svc", account + "x", obj)
        self.assertEqual(len(at_limit), 4032)
        self.assertEqual(len(over_limit), 4033)

        self.kc.write("svc", account, obj)
        self.assertEqual(self.run.call_args_list[0].args[0], ["/usr/bin/security", "-i"])
        self.run.reset_mock()
        self.kc.write("svc", account + "x", obj)
        self.assertEqual(self.run.call_args_list[0].args[0][:2], ["/usr/bin/security", "add-generic-password"])

    def test_read_back_mismatch_raises(self):
        self.fake.read_override = json.dumps({"other": "dict"})
        with self.assertRaises(KeychainError):
            self.kc.write("svc", "acc", {"a": "b"})

    def test_overflow_item_is_refused(self):
        with self.assertRaises(KeychainError):
            self.kc.write("svc", "acc", {"keychainOverflow": {}})
        self.run.assert_not_called()

    def test_read_accepts_json_or_hex(self):
        obj = {"claudeAiOauth": {"n": 1}, "text": "café"}
        self.kc.write("svc", "acc", obj)
        for output in ("json", "hex"):
            self.fake.output = output
            self.assertEqual(self.kc.read("svc", "acc"), obj, output)

    def test_read_asks_for_the_password_text_of_one_item(self):
        self.kc.read("svc", "acc")
        self.assertEqual(
            self.run.call_args_list[0].args[0],
            ["/usr/bin/security", "find-generic-password", "-a", "acc", "-s", "svc", "-w"],
        )

    def test_security_is_called_by_absolute_path_and_reads_no_terminal(self):
        self.kc.write("svc", "acc", {"a": "b"})                  # stdin route, then the read-back
        self.kc.write("svc", "acc", {"k": "x" * 3000})           # argument route
        self.kc.read("svc", "acc")
        self.kc.delete("svc", "acc")
        calls = self.run.call_args_list
        self.assertEqual({c.args[0][0] for c in calls}, {"/usr/bin/security"})
        for call in calls:
            if call.args[0] == ["/usr/bin/security", "-i"]:
                self.assertNotIn("stdin", call.kwargs)
                self.assertIsInstance(call.kwargs["input"], str)
            else:
                self.assertIs(call.kwargs["stdin"], subprocess.DEVNULL)
                self.assertNotIn("input", call.kwargs)

    def test_read_returns_none_when_item_does_not_exist(self):
        self.assertIsNone(self.kc.read("svc", "missing"))

    def test_read_other_failure_is_an_error_not_absence(self):
        self.fake.exit_code = 36  # e.g. keychain locked: must not look like "no item"
        with self.assertRaises(KeychainError):
            self.kc.read("svc", "acc")

    def test_read_of_non_json_item_raises(self):
        self.fake.read_override = "not json and not hex"
        with self.assertRaises(KeychainError):
            self.kc.read("svc", "acc")

    def test_delete_removes_item_and_tolerates_absence(self):
        self.kc.write("svc", "acc", {"a": "b"})
        self.kc.delete("svc", "acc")
        self.assertIsNone(self.kc.read("svc", "acc"))
        self.kc.delete("svc", "acc")  # already gone: no error

    def test_delete_other_failure_raises(self):
        self.fake.exit_code = 36
        with self.assertRaises(KeychainError):
            self.kc.delete("svc", "acc")

    def test_names_that_could_break_the_command_line_are_refused(self):
        for service, account in (('sv"c', "acc"), ("svc", "a\\cc"), ("svc", "a\ncc"), ("", "acc"), ("svc", "")):
            with self.assertRaises(KeychainError):
                self.kc.write(service, account, {"a": "b"})
        self.run.assert_not_called()

    def test_error_text_never_contains_values(self):
        obj = {"claudeAiOauth": {"accessToken": SECRET}}
        secret_hex = SECRET.encode("ascii").hex()
        failures = []

        # security itself fails and its stderr echoes the secret
        self.fake.exit_code, self.fake.stderr = 1, "error with %s" % SECRET
        with self.assertRaises(KeychainError) as ctx:
            self.kc.write("svc-name", "acc", obj)
        failures.append(ctx.exception)
        with self.assertRaises(KeychainError) as ctx:
            self.kc.read("svc-name", "acc")
        failures.append(ctx.exception)
        self.fake.exit_code, self.fake.stderr = 0, ""

        # read-back differs
        self.fake.read_override = json.dumps({"claudeAiOauth": {"accessToken": SECRET + "x"}})
        with self.assertRaises(KeychainError) as ctx:
            self.kc.write("svc-name", "acc", obj)
        failures.append(ctx.exception)

        # item unreadable
        self.fake.read_override = SECRET
        with self.assertRaises(KeychainError) as ctx:
            self.kc.read("svc-name", "acc")
        failures.append(ctx.exception)
        self.fake.read_override = None

        # the process times out: TimeoutExpired carries the whole command line
        timeout = subprocess.TimeoutExpired(["/usr/bin/security", "-X", secret_hex], 20)
        with mock.patch.object(kcmod.subprocess, "run", side_effect=timeout):
            with self.assertRaises(KeychainError) as ctx:
                self.kc.write("svc-name", "acc", obj)
        failures.append(ctx.exception)

        for error in failures:
            text = "%s %r" % (error, error)
            self.assertNotIn(SECRET, text)
            self.assertNotIn(secret_hex, text)
            self.assertIn("svc-name", text)
            self.assertTrue(error.__suppress_context__ or error.__context__ is None)


class FakeKeychainTests(unittest.TestCase):
    def setUp(self):
        self.kc = FakeKeychain()

    def test_write_then_read_returns_an_equal_copy(self):
        obj = {"a": {"b": [1, 2]}}
        self.kc.write("svc", "acc", obj)
        got = self.kc.read("svc", "acc")
        self.assertEqual(got, obj)
        got["a"]["b"].append(3)
        obj["a"]["b"].append(4)
        self.assertEqual(self.kc.read("svc", "acc"), {"a": {"b": [1, 2]}})

    def test_read_of_missing_item_is_none_and_delete_is_quiet(self):
        self.assertIsNone(self.kc.read("svc", "acc"))
        self.kc.delete("svc", "acc")

    def test_delete_removes_only_that_item(self):
        self.kc.write("svc", "one", {"n": 1})
        self.kc.write("svc", "two", {"n": 2})
        self.kc.delete("svc", "one")
        self.assertIsNone(self.kc.read("svc", "one"))
        self.assertEqual(self.kc.read("svc", "two"), {"n": 2})

    def test_fail_next_write_raises_once_and_stores_nothing(self):
        self.kc.write("svc", "acc", {"v": 1})
        self.kc.fail_next_write = True
        with self.assertRaises(KeychainError):
            self.kc.write("svc", "acc", {"v": 2})
        self.assertEqual(self.kc.read("svc", "acc"), {"v": 1})
        self.kc.write("svc", "acc", {"v": 3})  # the switch resets itself
        self.assertEqual(self.kc.read("svc", "acc"), {"v": 3})

    def test_corrupt_next_write_fails_the_read_back_once(self):
        self.kc.corrupt_next_write = True
        with self.assertRaises(KeychainError):
            self.kc.write("svc", "acc", {"v": 1})
        self.assertNotEqual(self.kc.read("svc", "acc"), {"v": 1})
        self.kc.write("svc", "acc", {"v": 1})  # the switch resets itself
        self.assertEqual(self.kc.read("svc", "acc"), {"v": 1})

    def test_overflow_item_is_refused_like_the_real_one(self):
        with self.assertRaises(KeychainError):
            self.kc.write("svc", "acc", {"keychainOverflow": {}})
        self.assertIsNone(self.kc.read("svc", "acc"))

    def test_error_text_never_contains_values(self):
        self.kc.fail_next_write = True
        with self.assertRaises(KeychainError) as ctx:
            self.kc.write("svc-name", "acc", {"accessToken": SECRET})
        self.kc.corrupt_next_write = True
        with self.assertRaises(KeychainError) as ctx2:
            self.kc.write("svc-name", "acc", {"accessToken": SECRET})
        for error in (ctx.exception, ctx2.exception):
            self.assertNotIn(SECRET, str(error))
            self.assertIn("svc-name", str(error))


@unittest.skipUnless(
    os.environ.get("CC_ACCOUNTS_REAL_KEYCHAIN") == "1",
    "opt-in: set CC_ACCOUNTS_REAL_KEYCHAIN=1 to use the real keychain (scratch service only)",
)
class RealKeychain(unittest.TestCase):
    """Writes, reads back and deletes a 7000-byte scratch item. Only ever the
    scratch service below, never Claude Code's or the product's own."""

    SERVICE = "cc-accounts-test"
    ACCOUNT = "scratch"

    def setUp(self):
        self.assertEqual(self.SERVICE, "cc-accounts-test")
        self.kc = SecurityKeychain()
        self.addCleanup(self.kc.delete, self.SERVICE, self.ACCOUNT)

    def test_large_item_round_trip(self):
        obj = {"scratch": "x" * 7000}
        self.kc.write(self.SERVICE, self.ACCOUNT, obj)
        self.assertEqual(self.kc.read(self.SERVICE, self.ACCOUNT), obj)
        self.kc.delete(self.SERVICE, self.ACCOUNT)
        self.assertIsNone(self.kc.read(self.SERVICE, self.ACCOUNT))

    def test_small_item_round_trip(self):
        obj = {"scratch": "café"}
        self.kc.write(self.SERVICE, self.ACCOUNT, obj)
        self.assertEqual(self.kc.read(self.SERVICE, self.ACCOUNT), obj)


if __name__ == "__main__":
    unittest.main()
