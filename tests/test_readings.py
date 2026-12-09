import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from ccaccounts import readings
from ccaccounts.paths import Paths
from ccaccounts.readings import Limits, Session, Stall

FIXTURES = Path(__file__).resolve().parent / "fixtures"
STALLED = str(FIXTURES / "transcript_stalled.jsonl")
OK = str(FIXTURES / "transcript_ok.jsonl")

NOW = 1796830000   # a little after the stall in the fixture (at=1796829878), before its reset (1796836200)

NORMAL_ANSWER = {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]},
                 "timestamp": "2026-12-09T16:00:00.000Z"}
RATE_LIMIT = {"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit",
              "quotaLimits": {"resetsAt": 1796836200, "rateLimitType": "five_hour", "isUsingOverage": False},
              "timestamp": "2026-12-09T15:24:38.799Z"}


def jsonl(*objects):
    return "".join(json.dumps(o) + "\n" for o in objects)


class ReadingsTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        env = {
            "HOME": str(self.tmp / "h"),
            "USER": "tester",
            "CC_ACCOUNTS_HOME": str(self.tmp / "home"),
            "STATUSLINE_STATE_DIR": str(self.tmp / "bar"),
            "STATUSLINE_ACCOUNTS_CONF": str(self.tmp / "bar" / "accounts.conf"),
            "CC_ACCOUNTS_CLAUDE_JSON": str(self.tmp / "claude.json"),
            "CC_ACCOUNTS_CLAUDE_DIR": str(self.tmp / "claude"),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.p = Paths.from_env()

    def write_acct(self, email, content):
        path = self.p.bar_dir / "acct" / email
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def write_sess(self, session_id, surface="surf-1", cache=0, seen=NOW, transcript="/t/x.jsonl",
                   reading="45 1796850000 8 1797000000"):
        path = self.p.bar_dir / "sess" / session_id
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("%s\t%s\t%s\t%s\n%s\n" % (surface, cache, seen, transcript, reading))
        return path

    def write_transcript(self, text, name="t.jsonl"):
        path = self.tmp / name
        path.write_text(text)
        return str(path)

    def session(self, transcript, session_id="s1", surface="surf-1"):
        return Session(session_id, surface, transcript, 0, NOW)


class LimitsTests(ReadingsTestCase):
    def test_limits_normal(self):
        self.write_acct("a@example.com", "45 %d 8 %d\n" % (NOW + 9600, NOW + 352800))
        self.assertEqual(readings.read_limits(self.p, "a@example.com", NOW),
                         Limits(45, NOW + 9600, 8, NOW + 352800))

    def test_limits_window_passed_reads_zero(self):
        self.write_acct("a@example.com", "45 %d 8 %d\n" % (NOW - 60, NOW + 352800))
        self.assertEqual(readings.read_limits(self.p, "a@example.com", NOW),
                         Limits(0, 0, 8, NOW + 352800))

    def test_limits_window_ending_exactly_now_reads_zero(self):
        self.write_acct("a@example.com", "45 %d 8 %d\n" % (NOW, NOW))
        self.assertEqual(readings.read_limits(self.p, "a@example.com", NOW), Limits(0, 0, 0, 0))

    def test_limits_week_window_passed_reads_zero_too(self):
        self.write_acct("a@example.com", "45 %d 80 %d\n" % (NOW + 100, NOW - 1))
        self.assertEqual(readings.read_limits(self.p, "a@example.com", NOW), Limits(45, NOW + 100, 0, 0))

    def test_limits_tolerates_garbage(self):
        cases = [
            ("", Limits(None, 0, None, 0)),
            ("\n", Limits(None, 0, None, 0)),
            ("2 1796854200 - 0", Limits(2, 1796854200, None, 0)),
            ("x y", Limits(None, 0, None, 0)),
            ("- - - -", Limits(None, 0, None, 0)),
            ("-5 1796854200 1.5 1796854200", Limits(None, 1796854200, None, 1796854200)),
            ("45 1796854200", Limits(45, 1796854200, None, 0)),
            ("45", Limits(45, 0, None, 0)),
            ("1" * 40 + " " + "9" * 40 + " 3 1796854200", Limits(None, 0, 3, 1796854200)),
        ]
        for content, expected in cases:
            with self.subTest(content=content):
                self.write_acct("g@example.com", content)
                self.assertEqual(readings.read_limits(self.p, "g@example.com", NOW), expected)

    def test_limits_missing_file(self):
        self.assertEqual(readings.read_limits(self.p, "none@example.com", NOW), Limits(None, 0, None, 0))

    def test_limits_binary_content_does_not_raise(self):
        path = self.p.bar_dir / "acct" / "b@example.com"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"\xff\xfe\x00\x80\xc3")
        self.assertEqual(readings.read_limits(self.p, "b@example.com", NOW), Limits(None, 0, None, 0))

    def test_limits_reset_not_digits_keeps_percent_and_reads_zero_reset(self):
        self.write_acct("a@example.com", "45 soon 8 %d\n" % (NOW + 100))
        self.assertEqual(readings.read_limits(self.p, "a@example.com", NOW), Limits(45, 0, 8, NOW + 100))

    def test_limits_unknown_percent_is_none_whatever_the_reset_says(self):
        self.write_acct("a@example.com", "- %d x %d\n" % (NOW + 100, NOW - 100))
        self.assertEqual(readings.read_limits(self.p, "a@example.com", NOW),
                         Limits(None, NOW + 100, None, NOW - 100))

    def test_limits_only_first_line_counts(self):
        self.write_acct("a@example.com", "45 %d 8 %d\n99 1 99 1\n" % (NOW + 100, NOW + 200))
        self.assertEqual(readings.read_limits(self.p, "a@example.com", NOW),
                         Limits(45, NOW + 100, 8, NOW + 200))


class ForgetLimitsTests(ReadingsTestCase):
    def test_forget_limits_removes_the_accounts_numbers_only(self):
        self.write_acct("a@example.com", "100 %d 100 %d\n" % (NOW + 100, NOW + 200))
        self.write_acct("b@example.com", "45 %d 8 %d\n" % (NOW + 100, NOW + 200))
        readings.forget_limits(self.p, "a@example.com")
        self.assertEqual(readings.read_limits(self.p, "a@example.com", NOW), Limits(None, 0, None, 0))
        self.assertEqual(readings.read_limits(self.p, "b@example.com", NOW), Limits(45, NOW + 100, 8, NOW + 200))

    def test_forget_limits_missing_file_or_directory_is_fine(self):
        readings.forget_limits(self.p, "none@example.com")              # no acct/ directory at all
        self.write_acct("b@example.com", "45 1 8 2\n")
        readings.forget_limits(self.p, "none@example.com")
        self.assertTrue((self.p.bar_dir / "acct" / "b@example.com").exists())

    def test_forget_limits_leaves_anything_that_is_not_a_plain_account_file_alone(self):
        self.write_acct("b@example.com", "45 1 8 2\n")
        outside = self.p.bar_dir / "keep"
        outside.write_text("x")
        (self.p.bar_dir / "acct" / ".tmp.123").write_text("1 2 3 4\n")
        (self.p.bar_dir / "acct" / "dir@example.com").mkdir()
        for name in ("", ".", "..", "../keep", ".tmp.123", "a\0b", "dir@example.com"):
            with self.subTest(name=name):
                readings.forget_limits(self.p, name)
        self.assertTrue(outside.exists())
        self.assertTrue((self.p.bar_dir / "acct" / ".tmp.123").exists())
        self.assertTrue((self.p.bar_dir / "acct" / "b@example.com").exists())


class LimitsFileNameTests(ReadingsTestCase):
    def test_the_name_is_the_address_as_the_status_bar_cleans_it(self):
        cases = (("a@example.com", "a@example.com"), ("dima+work@example.com", "dima_work@example.com"),
                 ("Jo.Doe-1_x@Example.COM", "Jo.Doe-1_x@Example.COM"), ("a b/c'd@x.y", "a_b_c_d@x.y"))
        for email, name in cases:
            with self.subTest(email):
                self.assertEqual(readings.limits_file_name(email), name)

    def test_read_and_forget_use_the_cleaned_name(self):
        self.write_acct("dima_work@example.com", "45 %d 8 %d\n" % (NOW + 100, NOW + 200))
        self.assertEqual(readings.read_limits(self.p, "dima+work@example.com", NOW),
                         Limits(45, NOW + 100, 8, NOW + 200))
        readings.forget_limits(self.p, "dima+work@example.com")
        self.assertFalse((self.p.bar_dir / "acct" / "dima_work@example.com").exists())

    def test_the_real_status_bar_writes_the_file_read_limits_reads(self):
        jq = shutil.which("jq") or ("/usr/bin/jq" if os.access("/usr/bin/jq", os.X_OK) else None)
        if jq is None:
            self.skipTest("jq is not installed: the status bar script needs it")
        script = Path(__file__).resolve().parent.parent / "statusline" / "statusline.sh"
        email = "dima+work@example.com"
        identity = self.tmp / "id.json"
        identity.write_text(json.dumps({"oauthAccount": {"emailAddress": email}}, indent=2), encoding="utf-8")
        self.p.bar_conf.parent.mkdir(parents=True, exist_ok=True)
        self.p.bar_conf.write_text("%s|dima|Max\n" % email, encoding="utf-8")
        now = int(time.time())
        stdin = json.dumps({"session_id": "s-1", "rate_limits": {
            "five_hour": {"used_percentage": 42, "resets_at": now + 9000},
            "seven_day": {"used_percentage": 18, "resets_at": now + 300000}}})
        env = {"HOME": str(self.tmp / "h"), "PATH": os.path.dirname(jq) + ":/usr/bin:/bin", "COLUMNS": "120",
               "STATUSLINE_STATE_DIR": str(self.p.bar_dir), "STATUSLINE_ACCOUNTS_CONF": str(self.p.bar_conf),
               "STATUSLINE_IDENTITY_FILE": str(identity), "LANG": "en_US.UTF-8"}
        done = subprocess.run(["/bin/bash", str(script)], input=stdin, env=env, capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(os.listdir(str(self.p.bar_dir / "acct")), ["dima_work@example.com"])
        self.assertEqual(readings.read_limits(self.p, email, now), Limits(42, now + 9000, 18, now + 300000))


class SessionsTests(ReadingsTestCase):
    def test_sessions_skip_old_and_malformed(self):
        self.write_sess("fresh", surface="surf-A", cache=NOW + 300, seen=NOW - 10, transcript="/t/a.jsonl")
        self.write_sess("edge", seen=NOW - 7200)                 # exactly max_age old: kept
        self.write_sess("old", seen=NOW - 7201)
        sess_dir = self.p.bar_dir / "sess"
        (sess_dir / "fresh.stale").write_text("45 1796850000 8 1797000000\n")
        (sess_dir / "three-fields").write_text("surf\t0\t%d\n1 2 3 4\n" % NOW)
        (sess_dir / "bad-cache").write_text("surf\tx\t%d\t/t/x\n1 2 3 4\n" % NOW)
        (sess_dir / "bad-seen").write_text("surf\t0\tyesterday\t/t/x\n1 2 3 4\n")
        (sess_dir / "empty").write_text("")
        (sess_dir / "subdir").mkdir()
        (sess_dir / "binary").write_bytes(b"\xff\xfe\x00\t\x00\t\x00\t\x80\n")

        got = readings.read_sessions(self.p, NOW)

        self.assertEqual(got, [
            Session("edge", "surf-1", "/t/x.jsonl", 0, NOW - 7200),
            Session("fresh", "surf-A", "/t/a.jsonl", NOW + 300, NOW - 10),
        ])

    def test_sessions_missing_directory(self):
        self.assertEqual(readings.read_sessions(self.p, NOW), [])

    def test_sessions_surface_may_be_empty(self):
        self.write_sess("outside", surface="")
        self.assertEqual(readings.read_sessions(self.p, NOW),
                         [Session("outside", "", "/t/x.jsonl", 0, NOW)])

    def test_sessions_ignore_dot_prefixed_temp_files(self):
        self.write_sess("real")
        temp = self.write_sess(".tmp.123")     # a complete two-line record, still a temp file
        self.assertTrue(temp.read_text().count("\n") == 2)
        self.assertEqual([s.session_id for s in readings.read_sessions(self.p, NOW)], ["real"])

    def test_sessions_max_age_is_a_parameter(self):
        self.write_sess("s", seen=NOW - 500)
        self.assertEqual(readings.read_sessions(self.p, NOW, max_age=499), [])
        self.assertEqual(len(readings.read_sessions(self.p, NOW, max_age=500)), 1)


class StallTests(ReadingsTestCase):
    def test_find_stalls_reads_reset_time(self):
        s = Session("s1", "surf-1", STALLED, 0, NOW)
        self.assertEqual(readings.find_stalls([s], 1796830000), [
            Stall("s1", "surf-1", STALLED, at=1796829878, resets_at=1796836200,
                  limit_type="five_hour", using_overage=False),
        ])

    def test_stall_whose_reset_passed_is_dropped(self):
        s = Session("s1", "surf-1", STALLED, 0, NOW)
        self.assertEqual(readings.find_stalls([s], 1796836201), [])

    def test_stall_whose_reset_passed_is_kept_with_include_passed(self):
        s = self.session(STALLED)
        self.assertEqual(readings.find_stalls([s], 1796836201, include_passed=True), [
            Stall("s1", "surf-1", STALLED, 1796829878, 1796836200, "five_hour", False),
        ])
        self.assertEqual(readings.find_stalls([s], 1796830000, include_passed=True),
                         readings.find_stalls([s], 1796830000))
        self.assertEqual(readings.find_stalls([self.session(OK)], 1796836201, include_passed=True), [])

    def test_stall_whose_reset_is_exactly_now_is_dropped(self):
        s = Session("s1", "surf-1", STALLED, 0, NOW)
        self.assertEqual(readings.find_stalls([s], 1796836200), [])
        self.assertEqual(len(readings.find_stalls([s], 1796836199)), 1)

    def test_error_followed_by_answer_is_not_a_stall(self):
        s = Session("s1", "surf-1", OK, 0, NOW)
        self.assertEqual(readings.find_stalls([s], NOW), [])

    def test_sidechain_error_is_ignored(self):
        sidechain_error = dict(RATE_LIMIT, isSidechain=True)
        only_side = self.write_transcript(jsonl(NORMAL_ANSWER, sidechain_error), "a.jsonl")
        self.assertEqual(readings.find_stalls([self.session(only_side)], NOW), [])

    def test_sidechain_answer_does_not_hide_a_stall(self):
        sidechain_answer = dict(NORMAL_ANSWER, isSidechain=True)
        path = self.write_transcript(jsonl(NORMAL_ANSWER, RATE_LIMIT, sidechain_answer), "b.jsonl")
        self.assertEqual(len(readings.find_stalls([self.session(path)], NOW)), 1)

    def test_tail_only(self):
        # One 2 MB line, so the 256 KB tail starts in the middle of it; the stall lines follow.
        padding = json.dumps({"type": "user", "message": {"content": "x" * (2 * 1024 * 1024)}}) + "\n"
        path = self.write_transcript(padding + Path(STALLED).read_text(), "big.jsonl")
        self.assertGreater(os.path.getsize(path), 2 * 1024 * 1024)
        self.assertEqual(readings.find_stalls([self.session(path)], 1796830000), [
            Stall("s1", "surf-1", path, 1796829878, 1796836200, "five_hour", False),
        ])

    def test_lines_older_than_the_tail_are_not_read(self):
        filler = jsonl({"type": "user", "message": {"content": "y" * 1000}}) * 1000   # about 1 MB
        path = self.write_transcript(jsonl(RATE_LIMIT) + filler, "old.jsonl")
        self.assertEqual(readings.find_stalls([self.session(path)], NOW), [])

    def test_missing_unreadable_or_empty_transcript_is_not_a_stall(self):
        empty = self.write_transcript("", "empty.jsonl")
        sessions = [
            self.session(str(self.tmp / "nope.jsonl"), "a"),
            self.session("", "b"),
            self.session(str(self.tmp), "c"),   # a directory
            self.session(empty, "d"),
        ]
        self.assertEqual(readings.find_stalls(sessions, NOW), [])

    def test_garbage_lines_are_skipped(self):
        text = "not json\n[1, 2]\n\"string\"\n" + json.dumps(RATE_LIMIT) + "\n{broken\n\n"
        path = self.write_transcript(text, "g.jsonl")
        self.assertEqual(len(readings.find_stalls([self.session(path)], NOW)), 1)

    def test_deeply_nested_json_line_does_not_raise(self):
        path = self.write_transcript("[" * 200000 + "\n" + json.dumps(RATE_LIMIT) + "\n", "deep.jsonl")
        self.assertEqual(len(readings.find_stalls([self.session(path)], NOW)), 1)
        self.p.claude_json.write_text("[" * 200000)
        self.assertIsNone(readings.can_spend(self.p))

    def test_other_api_errors_are_not_stalls(self):
        overloaded = dict(RATE_LIMIT, error="overloaded")
        not_error = {k: v for k, v in RATE_LIMIT.items() if k != "isApiErrorMessage"}
        for line in (overloaded, not_error):
            with self.subTest(line=line):
                path = self.write_transcript(jsonl(line), "o.jsonl")
                self.assertEqual(readings.find_stalls([self.session(path)], NOW), [])

    def test_missing_reset_time_is_zero_and_kept(self):
        line = {"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit",
                "timestamp": "2026-12-09T15:24:38.799Z"}
        path = self.write_transcript(jsonl(line), "n.jsonl")
        self.assertEqual(readings.find_stalls([self.session(path)], NOW), [
            Stall("s1", "surf-1", path, 1796829878, 0, "", False),
        ])

    def test_overage_flag_and_week_limit_are_read(self):
        line = dict(RATE_LIMIT, quotaLimits={"resetsAt": 1797000000, "rateLimitType": "seven_day",
                                             "isUsingOverage": True})
        path = self.write_transcript(jsonl(line), "w.jsonl")
        (stall,) = readings.find_stalls([self.session(path)], NOW)
        self.assertEqual((stall.resets_at, stall.limit_type, stall.using_overage),
                         (1797000000, "seven_day", True))

    def test_odd_field_types_do_not_raise(self):
        line = dict(RATE_LIMIT, quotaLimits={"resetsAt": "soon", "rateLimitType": 5, "isUsingOverage": "yes"},
                    timestamp="yesterday")
        path = self.write_transcript(jsonl(line), "odd.jsonl")
        (stall,) = readings.find_stalls([self.session(path)], NOW)
        self.assertEqual((stall.at, stall.resets_at, stall.limit_type, stall.using_overage), (0, 0, "", False))
        for quota in (None, [], "x", {"resetsAt": float("nan")}, {"resetsAt": True}):
            with self.subTest(quota=quota):
                path = self.write_transcript(jsonl(dict(RATE_LIMIT, quotaLimits=quota)), "odd2.jsonl")
                (stall,) = readings.find_stalls([self.session(path)], NOW)
                self.assertEqual(stall.resets_at, 0)

    def test_one_stall_per_stalled_session(self):
        sessions = [
            Session("a", "surf-a", STALLED, 0, NOW),
            Session("b", "surf-b", OK, 0, NOW),
            Session("c", "", STALLED, 0, NOW),
        ]
        got = readings.find_stalls(sessions, NOW)
        self.assertEqual([(s.session_id, s.surface, s.transcript) for s in got],
                         [("a", "surf-a", STALLED), ("c", "", STALLED)])


class LastAnswerTests(ReadingsTestCase):
    def test_answer_after_error_is_ok(self):
        self.assertTrue(readings.last_answer_ok(OK))

    def test_error_last_is_not_ok(self):
        self.assertFalse(readings.last_answer_ok(STALLED))

    def test_missing_file_or_no_assistant_line_is_not_ok(self):
        user_only = self.write_transcript(jsonl({"type": "user", "message": {"content": "hi"}}), "u.jsonl")
        for path in (str(self.tmp / "nope.jsonl"), "", user_only):
            with self.subTest(path=path):
                self.assertFalse(readings.last_answer_ok(path))

    def test_sidechain_lines_do_not_count(self):
        only_side = self.write_transcript(jsonl(dict(NORMAL_ANSWER, isSidechain=True)), "s1.jsonl")
        self.assertFalse(readings.last_answer_ok(only_side))
        error_then_side_answer = self.write_transcript(
            jsonl(RATE_LIMIT, dict(NORMAL_ANSWER, isSidechain=True)), "s2.jsonl")
        self.assertFalse(readings.last_answer_ok(error_then_side_answer))
        answer_then_side_error = self.write_transcript(
            jsonl(NORMAL_ANSWER, dict(RATE_LIMIT, isSidechain=True)), "s3.jsonl")
        self.assertTrue(readings.last_answer_ok(answer_then_side_error))


class CanSpendTests(ReadingsTestCase):
    def test_can_spend_three_states(self):
        cases = [
            ({"other": 1}, None),
            ({"cachedExtraUsageDisabledReason": None}, True),
            ({"cachedExtraUsageDisabledReason": "out_of_credits"}, False),
        ]
        for content, expected in cases:
            with self.subTest(content=content):
                self.p.claude_json.write_text(json.dumps(content))
                self.assertIs(readings.can_spend(self.p), expected)

    def test_can_spend_unknown_when_file_missing_or_unreadable(self):
        self.assertIsNone(readings.can_spend(self.p))
        for content in ("", "{broken", "[]", "null", '"x"'):
            with self.subTest(content=content):
                self.p.claude_json.write_text(content)
                self.assertIsNone(readings.can_spend(self.p))

    def test_can_spend_unknown_for_a_value_that_is_neither_null_nor_string(self):
        self.p.claude_json.write_text(json.dumps({"cachedExtraUsageDisabledReason": False}))
        self.assertIsNone(readings.can_spend(self.p))


class MarkStaleTests(ReadingsTestCase):
    def test_mark_stale_copies_readings(self):
        self.write_sess("s1", reading="45 1796850000 8 1797000000")
        self.write_sess("s2", reading="- 0 - 0")
        readings.mark_stale(self.p)
        sess_dir = self.p.bar_dir / "sess"
        self.assertEqual((sess_dir / "s1.stale").read_text().strip(), "45 1796850000 8 1797000000")
        self.assertEqual((sess_dir / "s2.stale").read_text().strip(), "- 0 - 0")
        self.assertEqual(sorted(os.listdir(sess_dir)), ["s1", "s1.stale", "s2", "s2.stale"])

    def test_mark_stale_leaves_the_session_files_alone(self):
        path = self.write_sess("s1")
        before = path.read_text()
        readings.mark_stale(self.p)
        self.assertEqual(path.read_text(), before)

    def test_mark_stale_replaces_an_older_mark(self):
        self.write_sess("s1", reading="10 1 20 2")
        (self.p.bar_dir / "sess" / "s1.stale").write_text("old old old old\n")
        readings.mark_stale(self.p)
        self.assertEqual((self.p.bar_dir / "sess" / "s1.stale").read_text().strip(), "10 1 20 2")

    def test_mark_stale_skips_files_without_line_two_and_stale_files(self):
        sess_dir = self.p.bar_dir / "sess"
        sess_dir.mkdir(parents=True)
        (sess_dir / "short").write_text("surf\t0\t%d\t/t/x\n" % NOW)
        (sess_dir / "empty").write_text("")
        (sess_dir / "orphan.stale").write_text("1 2 3 4\n")
        readings.mark_stale(self.p)
        self.assertEqual(sorted(os.listdir(sess_dir)), ["empty", "orphan.stale", "short"])

    def test_mark_stale_ignores_dot_prefixed_temp_files(self):
        self.write_sess("s1")
        self.write_sess(".tmp.123")
        readings.mark_stale(self.p)
        self.assertEqual(sorted(os.listdir(self.p.bar_dir / "sess")), [".tmp.123", "s1", "s1.stale"])

    def test_mark_stale_without_sess_directory_does_nothing(self):
        readings.mark_stale(self.p)
        self.assertFalse((self.p.bar_dir / "sess").exists())


class PruneTests(ReadingsTestCase):
    def test_prune_removes_old_sessions_with_their_marks(self):
        day = 86400
        self.write_sess("old", seen=NOW - day - 1)
        self.write_sess("fresh", seen=NOW - day)       # exactly max_age old: kept
        self.write_sess("new", seen=NOW)
        sess_dir = self.p.bar_dir / "sess"
        (sess_dir / "old.stale").write_text("1 2 3 4\n")
        (sess_dir / "fresh.stale").write_text("1 2 3 4\n")
        readings.prune_sessions(self.p, NOW)
        self.assertEqual(sorted(os.listdir(sess_dir)), ["fresh", "fresh.stale", "new"])

    def test_prune_removes_old_malformed_files_by_modification_time(self):
        sess_dir = self.p.bar_dir / "sess"
        sess_dir.mkdir(parents=True)
        old_junk = sess_dir / "old-junk"
        new_junk = sess_dir / "new-junk"
        old_junk.write_text("garbage\n")
        new_junk.write_text("garbage\n")
        os.utime(old_junk, (NOW - 86400 - 5, NOW - 86400 - 5))
        os.utime(new_junk, (NOW - 100, NOW - 100))
        readings.prune_sessions(self.p, NOW)
        self.assertEqual(os.listdir(sess_dir), ["new-junk"])

    def test_prune_removes_old_temp_files_and_keeps_fresh_ones(self):
        day = 86400
        sess_dir = self.p.bar_dir / "sess"
        self.write_sess("session")
        old = self.write_sess(".tmp.123")
        edge = self.write_sess(".tmp.124")                    # exactly max_age old: kept
        fresh = self.write_sess(".tmp.456", seen=NOW - 10 * day)   # old content, new file: kept
        os.utime(old, (NOW - day - 1, NOW - day - 1))
        os.utime(edge, (NOW - day, NOW - day))
        os.utime(fresh, (NOW - 100, NOW - 100))
        readings.prune_sessions(self.p, NOW)
        self.assertEqual(sorted(os.listdir(sess_dir)), [".tmp.124", ".tmp.456", "session"])

    def test_prune_max_age_is_a_parameter(self):
        self.write_sess("s", seen=NOW - 500)
        readings.prune_sessions(self.p, NOW, max_age=500)
        self.assertEqual(len(os.listdir(self.p.bar_dir / "sess")), 1)
        readings.prune_sessions(self.p, NOW, max_age=499)
        self.assertEqual(os.listdir(self.p.bar_dir / "sess"), [])

    def test_prune_without_sess_directory_does_nothing(self):
        readings.prune_sessions(self.p, NOW)

    def test_prune_survives_files_vanishing_meanwhile(self):
        survivor = self.write_sess("old", seen=NOW - 86400 * 2)
        vanished = self.p.bar_dir / "sess" / "vanished"
        with mock.patch.object(readings, "_session_files", return_value=[vanished, survivor]):
            readings.prune_sessions(self.p, NOW)
        self.assertFalse(survivor.exists())


if __name__ == "__main__":
    unittest.main()
