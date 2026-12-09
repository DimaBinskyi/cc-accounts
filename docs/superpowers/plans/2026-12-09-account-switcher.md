# Claude Code Account Switcher Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use the subagent-driven-development skill (recommended) or execute it inline in this session to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A command `acct` plus a background watcher that keep several of Dima's claude.ai logins parked in the macOS Keychain and swap the one Claude Code uses, in place, by the rules of the spec.

**Architecture:** One Python package, `ccaccounts`. A pure rules function turns a snapshot (limit numbers, stalled panes, settings) into one action. One swap routine performs every switch under a file lock. A launchd agent calls `tick()` every 5 seconds; the CLI and the picker call the same store and swap code. Limit numbers come from files the status bar script already writes; stalled panes are found by reading the tail of each open session's transcript (no hook is installed).

**Tech Stack:** Python 3.9.6 standard library (`/usr/bin/python3`), `unittest`, `curses`, macOS `security`, `launchctl`, the cmux CLI, bash 3.2 for the status bar script.

**Spec:** `docs/superpowers/specs/2026-12-09-account-switcher-design.md` (approved by Dima on 2026-12-09). Proven keychain code to port: `~/Documents/dev/cc-accounts-spike/acctspike.py`. Status bar prototype to move in: `~/Documents/dev/cc-accounts-spike/statusbar/`.

## Global Constraints

- Python standard library only; must run on `/usr/bin/python3` 3.9.6 (no `match`, no `X | Y` annotations; use `typing.Optional`).
- Token values (`accessToken`, `refreshToken`) never reach stdout, stderr, a log or a file outside the Keychain.
- In Claude Code's keychain item (service `Claude Code-credentials`, account `$USER`) only the `claudeAiOauth` key is ever replaced. An item that contains `keychainOverflow` is refused.
- Keychain writes use `security add-generic-password -U -a <account> -s <service> -X <hex of compact ASCII JSON>`: through `security -i` on stdin only when that command line is at most 4032 characters, otherwise as arguments. Every write is read back and compared.
- A parked login is replaced only by a login that was just read successfully. Only one copy of a login is ever in use.
- The only key sent to Claude Code's limit menu is Esc. Never Enter there.
- Text is typed only into cmux panes, only into a session that is stalled on a limit, never when its input line already holds text.
- Thresholds: 95 (5-hour %), 98 (week %). At least 600 s between automatic switches, except at a wall. Wait 35 s after a swap before typing `continue`.
- Files under `~/.claude/accounts/` are mode 0600, the directory 0700.
- Parked logins: keychain service `cc-accounts`, account = the login's `accountUuid`, value = `{"claudeAiOauth": …, "oauthAccount": …, "parkedAt": "<YYYY-MM-DD HH:MM:SS>"}`.
- Account short names match `^[a-z0-9][a-z0-9_-]{0,11}$` and are unique.
- Tests never touch the real Keychain, `~/.claude.json` or `~/.claude/`: every path comes from `Paths.from_env()` and tests set the environment to a temporary directory. Run all tests with `/usr/bin/python3 -m unittest discover -s tests -v` from the repository root.
- Commit after every task; end each commit message with `Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>`.

## Review Focus

1. A running Claude session rewrites `~/.claude.json` right after the identity was written and puts the old `oauthAccount` back. Expected: the swap notices and writes it again (Task 6, `test_identity_rewritten_by_session_is_reapplied`).
2. The watcher starts (or the Mac wakes) and the live login is not the account `state.active` names, for example after a hand `/login`. Expected: state follows the live login, nothing is swapped (Task 6, `test_adopt_known_account_updates_state_without_swap`).
3. A status bar store file is empty, half written or holds `-` placeholders (a real record today was `2 1796854200 - 0`). Expected: missing numbers read as unknown, no exception (Task 4, `test_limits_tolerates_garbage`).
4. The pane of a stalled session was closed, or cmux is not running, when `continue` is due. Expected: result `gone`, one notification attempt, no exception, the stall is dropped (Task 8, `test_continue_pane_gone`).
5. The watcher and an `acct use` run at the same moment. Expected: the second waits up to 10 s for the lock, then fails with a clear message and changes nothing (Task 3, `test_locked_times_out`).

---

### Task 1: Run the three open checks and record them

Run by the session that owns the spike, not by an implementer subagent. No code.

- [ ] **Step 1:** After 20:20 on 2026-12-09, with other Claude panes quiet for 90 s, run `/usr/bin/python3 -I ~/Documents/dev/cc-accounts-spike/part_b.py t4`, then `t5`, then `resume`.
- [ ] **Step 2:** Write each result under section 9 of the spec.
- [ ] **Step 3 (gate):** If `t4` shows that Claude Code did **not** renew the expired login ("access token changed=False" and no answer), stop: tell Dima and add a renewal task before Task 6. Otherwise continue; the plan assumes Claude Code renews an expired swapped-in login by itself.

### Task 2: Package skeleton, paths, keychain layer

**Files:**
- Create: `acct` (executable), `ccaccounts/__init__.py`, `ccaccounts/paths.py`, `ccaccounts/keychain.py`, `tests/__init__.py`, `tests/test_keychain.py`, `.gitignore`
- Run `git init -b main` in `~/Documents/dev/cc-accounts` first; the spec and this plan go into the first commit.

**Interfaces — Produces:**
```python
# paths.py
@dataclass(frozen=True)
class Paths:
    home: Path          # $CC_ACCOUNTS_HOME or ~/.claude/accounts
    bar_dir: Path       # $STATUSLINE_STATE_DIR or ~/.claude/cache/statusline
    bar_conf: Path      # $STATUSLINE_ACCOUNTS_CONF or ~/.claude/statusline-accounts.conf
    claude_json: Path   # $CC_ACCOUNTS_CLAUDE_JSON or ~/.claude.json
    claude_dir: Path    # $CC_ACCOUNTS_CLAUDE_DIR or ~/.claude
    user: str           # $USER
    @staticmethod
    def from_env() -> "Paths": ...
LIVE_SERVICE = "Claude Code-credentials"; PARK_SERVICE = "cc-accounts"
CMUX_BIN = "/Applications/cmux.app/Contents/Resources/bin/cmux"

# keychain.py
class KeychainError(Exception): ...
class SecurityKeychain:              # macOS `security` CLI
    def read(self, service: str, account: str) -> Optional[dict]: ...   # None when the item does not exist
    def write(self, service: str, account: str, obj: dict) -> None: ... # raises KeychainError; verifies by read-back
    def delete(self, service: str, account: str) -> None: ...           # no error when absent
class FakeKeychain:                  # same three methods on a dict; test switches:
    fail_next_write: bool            # next write raises KeychainError and stores nothing
    corrupt_next_write: bool         # next write stores a different value, so read-back must fail
def command_line(service: str, account: str, obj: dict) -> str   # the `security -i` line, for the 4032 rule
```
`acct` resolves its own real path (it is installed as a symlink), puts that directory first on `sys.path` and calls `ccaccounts.cli.main(sys.argv[1:])`.

- [ ] **Step 1: Write the failing tests** in `tests/test_keychain.py`:
```python
def test_small_item_goes_through_stdin(self):      # patch subprocess.run
    kc.write("svc", "acc", {"a": "b"})
    self.assertEqual(calls[0].args[0], ["security", "-i"])
def test_large_item_goes_through_argv(self):
    kc.write("svc", "acc", {"k": "x" * 3000})      # hex doubles it: line > 4032
    self.assertEqual(calls[0].args[0][:2], ["security", "add-generic-password"])
    self.assertIn("-X", calls[0].args[0])
def test_boundary_is_4032_characters(self):         # command_line() of length 4032 -> stdin, 4033 -> argv
def test_read_back_mismatch_raises(self):           # read returns another dict -> KeychainError
def test_overflow_item_is_refused(self):            # {"keychainOverflow": {}} -> KeychainError, security never called
def test_read_accepts_json_or_hex(self):            # `security -w` may print either
def test_error_text_never_contains_values(self):    # KeychainError message has service name only
```
- [ ] **Step 2:** Run the tests; expect import errors.
- [ ] **Step 3:** Implement `paths.py` and `keychain.py`, porting `kc_read`/`kc_write` from the spike.
- [ ] **Step 4:** Run the tests; expect PASS. Then the opt-in real check: `CC_ACCOUNTS_REAL_KEYCHAIN=1 /usr/bin/python3 -m unittest tests.test_keychain.RealKeychain -v` writes, reads back and deletes a 7000-byte scratch item in service `cc-accounts-test`; expect PASS and `security find-generic-password -s cc-accounts-test` to fail afterwards.
- [ ] **Step 5:** Commit: `feat: paths and keychain layer`.

### Task 3: Settings, state, lock, bar file

**Files:** Create `ccaccounts/store.py`, `tests/test_store.py`.

**Interfaces — Consumes:** `Paths`. **Produces:**
```python
@dataclass
class Account: name: str; email: str; uuid: str; label: str; paused: str = ""   # "" | "manual" | "paid-usage" | "failing"
@dataclass
class Settings:
    accounts: List[Account]          # priority order
    auto: bool = True
    lock: Optional[str] = None       # account name
    th5: int = 95; th7: int = 98
    claude_bin: str = "claude"
@dataclass
class State:
    active: Optional[str] = None; hold_back: bool = False; last_auto_switch_at: int = 0
    out_until: Dict[str, int] = field(default_factory=dict)      # name -> epoch
    relogin: List[str] = field(default_factory=list)
    notified: Dict[str, int] = field(default_factory=dict)       # key -> epoch
    verified_version: str = ""; last_switch: Optional[dict] = None
    pending_cost: Optional[dict] = None; continue_queue: List[dict] = field(default_factory=list)
def load_settings(p: Paths) -> Settings; def save_settings(p: Paths, s: Settings) -> None
def load_state(p: Paths) -> State;       def save_state(p: Paths, st: State) -> None
def locked(p: Paths, timeout: float = 10.0)        # context manager, flock on home/"lock"; raises StoreBusy
def account(s: Settings, name: str) -> Account     # raises UnknownAccount
def set_order(s: Settings, names: List[str]) -> None   # must name every account exactly once
def rename(s: Settings, st: State, old: str, new: str) -> None  # follows lock, active, out_until, relogin
def append_switch(p: Paths, entry: dict) -> None; def last_switches(p: Paths, n: int = 5) -> List[dict]
def bar_conf(s: Settings, st: State, login_ends: Dict[str, int], now: int) -> str
```
Missing files load as defaults; unknown keys are kept on save; writes are atomic (`tmp` + `os.replace`, mode 0600).

`bar_conf` text: one line per account in order, `email|name|label|marks`, then an optional last line `@|note`. Marks, joined by a space, in this order: `🔑 re-login` (name in `relogin`), `⏸` (paused manual), `⏸ paid` (paid-usage), `⏸ failing`, `🔒` (the locked account), `🔑 Nd` when the login ends in under 10 days (N = whole days left). Note: `auto off` when `auto` is false, then `⇄ HH:MM` of `last_switch["at"]` when it is under 24 h old, joined by ` · `.

- [ ] **Step 1: Failing tests:**
```python
def test_defaults_when_files_missing(self)
def test_round_trip_keeps_unknown_keys(self)
def test_files_are_0600_and_home_0700(self)
def test_set_order_rejects_missing_or_extra_names(self)
def test_rename_follows_everywhere(self)            # lock, active, out_until key, relogin entry
def test_rename_rejects_bad_or_taken_name(self)     # "Work!", "", 13 characters, existing name
def test_locked_times_out(self):                    # Review Focus 5
    with store.locked(p):
        with self.assertRaises(store.StoreBusy):
            with store.locked(p, timeout=0.2): pass
def test_bar_conf_marks(self):
    # kz: relogin + login ends in 6 days; pers: paused "paid-usage" and locked; auto off; last switch 18:35 today
    self.assertEqual(text, "k@x|kz|Team|🔑 re-login 🔑 6d\np@x|pers|Max|⏸ paid 🔒\n@|auto off · ⇄ 18:35\n")
def test_bar_conf_plain(self):                      # no marks, no note: "k@x|kz|Team|\np@x|pers|Max|\n"
def test_last_switches_returns_newest_first_max_n(self)
```
- [ ] **Step 2:** Run; expect FAIL. **Step 3:** Implement. **Step 4:** Run; expect PASS. **Step 5:** Commit `feat: settings, state and bar file`.

### Task 4: Readings from the status bar store and transcripts

**Files:** Create `ccaccounts/readings.py`, `tests/test_readings.py`, `tests/fixtures/transcript_stalled.jsonl`, `tests/fixtures/transcript_ok.jsonl`.

**Interfaces — Produces:**
```python
@dataclass
class Limits: p5: Optional[int]; t5: int; p7: Optional[int]; t7: int
def read_limits(p: Paths, email: str, now: int) -> Limits
@dataclass
class Session: session_id: str; surface: str; transcript: str; cache_expires_at: int; seen_at: int
def read_sessions(p: Paths, now: int, max_age: int = 7200) -> List[Session]
@dataclass
class Stall: session_id: str; surface: str; transcript: str; at: int; resets_at: int; limit_type: str; using_overage: bool
def find_stalls(sessions: List[Session], now: int) -> List[Stall]
def last_answer_ok(transcript: str) -> bool
def can_spend(p: Paths) -> Optional[bool]
def mark_stale(p: Paths) -> None        # called by the swap
def prune_sessions(p: Paths, now: int, max_age: int = 86400) -> None
```
File formats (written by the status bar script, Task 7):
- `bar_dir/acct/<email>`: one line `p5 t5 p7 t7`; a field that is not all digits means unknown. `read_limits`: a window whose reset time is at or before `now` reads as `0` with reset `0`; a missing file gives `Limits(None, 0, None, 0)`.
- `bar_dir/sess/<session_id>`: line 1 `surface<TAB>cache_expires_at<TAB>seen_at<TAB>transcript_path`, line 2 `r5_pct r5_reset r7_pct r7_reset`. `mark_stale` copies line 2 of every session file to `bar_dir/sess/<session_id>.stale`.
- Transcript: read only the last 256 KB. The session is stalled when its last line with `"type": "assistant"` and without `"isSidechain": true` has `isApiErrorMessage` true and `error == "rate_limit"`. Take `resets_at`, `limit_type`, `using_overage` from that line's `quotaLimits` (`resetsAt`, `rateLimitType`, `isUsingOverage`); a missing `resetsAt` gives `0`. `at` is the line's `timestamp` (ISO, UTC) as epoch seconds. `find_stalls` returns only stalls whose `resets_at` is `0` or later than `now`.
- `can_spend`: read `cachedExtraUsageDisabledReason` from `claude_json`: key absent → `None`; JSON `null` → `True`; any string → `False`.

Fixture `transcript_stalled.jsonl` ends with this line (real shape, 2026-12-09):
```json
{"type":"assistant","isApiErrorMessage":true,"error":"rate_limit","apiErrorStatus":429,"quotaLimits":{"status":"rejected","resetsAt":1796836200,"rateLimitType":"five_hour","overageDisabledReason":"org_level_disabled","isUsingOverage":false},"message":{"content":[{"type":"text","text":"You've hit your 5-hour limit · resets 6:10pm (Europe/Madrid)"}]},"timestamp":"2026-12-09T15:24:38.799Z"}
```

- [ ] **Step 1: Failing tests:**
```python
def test_limits_normal(self)                 # "45 <now+9600> 8 <now+352800>" -> Limits(45, now+9600, 8, now+352800)
def test_limits_window_passed_reads_zero(self)   # t5 = now-60 -> p5 == 0, t5 == 0
def test_limits_tolerates_garbage(self)      # Review Focus 3: "", "2 1796854200 - 0", "x y", missing file -> no exception; unknown -> None
def test_sessions_skip_old_and_malformed(self)
def test_find_stalls_reads_reset_time(self)  # fixture, now=1796830000 -> one Stall(at=1796829878, resets_at=1796836200, limit_type="five_hour")
def test_stall_whose_reset_passed_is_dropped(self)   # now=1796836201 -> []
def test_error_followed_by_answer_is_not_a_stall(self)
def test_sidechain_error_is_ignored(self)
def test_tail_only(self)                     # 2 MB of padding before the last lines still works
def test_can_spend_three_states(self)        # absent -> None, null -> True, "out_of_credits" -> False
def test_mark_stale_copies_readings(self)
```
- [ ] **Steps 2–5:** Run (FAIL), implement, run (PASS), commit `feat: readings from bar store and transcripts`.

### Task 5: The rules

**Files:** Create `ccaccounts/rules.py`, `tests/test_rules.py`.

**Interfaces — Produces:**
```python
@dataclass
class AccountView: name: str; eligible: bool; out_until: int; p5: int; p7: int   # unknown numbers arrive as 0
@dataclass
class Snapshot:
    now: int; accounts: List[AccountView]; active: str
    auto: bool = True; lock: Optional[str] = None; hold_back: bool = False
    last_auto_switch_at: int = 0; active_stalled: bool = False
    active_can_spend: bool = False; any_warm_cache: bool = False
    th5: int = 95; th7: int = 98
@dataclass
class Action: kind: str; target: Optional[str] = None; reason: str = ""; continue_panes: bool = False; pause_active: str = ""
def decide(s: Snapshot) -> Action       # kind: "stay" | "switch" | "wait"
```
Definitions: *out* = `out_until > now` or `p5 >= 100` or `p7 >= 100`. *candidate* = not the active account, `eligible`, not out. *below* = `p5 < th5 and p7 < th7`. *paced* = `now - last_auto_switch_at >= 600`.

Order of rules (first match wins):
1. `lock` set → stay. 2. `auto` false → stay.
3. `active_can_spend` → target = first below candidate, else the candidate with the lowest `p5`, else the eligible other account with the earliest `out_until`; with a target: `switch`, reason `paid-usage`, `pause_active="paid-usage"`; without: `stay` with `pause_active="paid-usage"`.
4. Active is out or `active_stalled` → first below candidate, else the candidate with the lowest `p5` (ties: priority order): `switch`, reason `wall`, `continue_panes=True`. No candidate → `wait`.
5. Active at or above a threshold → if a below candidate exists and paced: `switch`, reason `early-5h` (or `early-week` when only the week threshold is reached). Otherwise stay.
6. A candidate earlier in the order than the active account is below, and not `hold_back`, not `any_warm_cache`, paced → `switch`, reason `back-when-free`.
7. Stay.

- [ ] **Step 1: Failing tests,** one per row; accounts are `kz` then `pers`, `now = 100000`, `last_auto_switch_at = 0` unless stated:

| test | active | kz (p5,p7) | pers (p5,p7) | extra | expected |
|---|---|---|---|---|---|
| `test_normal_stays` | kz | 45,8 | 62,13 | | stay |
| `test_early_5h` | kz | 95,8 | 62,13 | | switch pers `early-5h` |
| `test_early_week` | kz | 50,98 | 62,13 | | switch pers `early-week` |
| `test_reserve_never_triggers` | pers | 96,8 | 95,13 | | stay |
| `test_early_move_is_paced` | kz | 95,8 | 62,13 | last_auto_switch_at=99500 | stay |
| `test_wall_switches_and_continues` | kz | 100,8 | 62,13 | active_stalled | switch pers `wall`, continue_panes |
| `test_wall_ignores_pacing` | kz | 100,8 | 62,13 | active_stalled, last=99990 | switch pers `wall` |
| `test_stall_below_threshold_is_a_wall` | kz | 80,8 | 62,13 | active_stalled | switch pers `wall` |
| `test_wall_prefers_most_room` | kz | 100,8 | 97,13 + third `x` 96,5 | active_stalled | switch x `wall` |
| `test_all_out_waits` | kz | 100,8 | 100,13 | active_stalled | wait |
| `test_out_until_blocks_target` | kz | 100,8 | 10,13 out_until=100600 | active_stalled | wait |
| `test_back_when_free` | pers | 5,8 | 62,13 | | switch kz `back-when-free` |
| `test_back_blocked_by_warm_cache` | pers | 5,8 | 62,13 | any_warm_cache | stay |
| `test_back_blocked_by_hold` | pers | 5,8 | 62,13 | hold_back | stay |
| `test_back_blocked_when_out` | pers | 5,8 out_until=100600 | 62,13 | | stay |
| `test_lock_stays_at_wall` | kz | 100,8 | 62,13 | lock=kz, active_stalled | stay |
| `test_auto_off_stays` | kz | 99,8 | 62,13 | auto=False | stay |
| `test_paid_usage_moves_and_pauses` | kz | 40,8 | 62,13 | active_can_spend | switch pers `paid-usage`, pause_active `paid-usage` |
| `test_paid_usage_no_target` | kz | 40,8 | 62,13 eligible=False | active_can_spend | stay, pause_active `paid-usage` |
| `test_ineligible_is_never_a_target` | kz | 100,8 | 10,13 eligible=False | active_stalled | wait |

- [ ] **Steps 2–5:** Run (FAIL), implement, run (PASS), commit `feat: switching rules`.

### Task 6: The swap, adoption and the storage check

**Files:** Create `ccaccounts/swap.py`, `tests/test_swap.py`.

**Interfaces — Consumes:** `Paths`, a keychain object, `Settings`, `State`, `store.append_switch`, `readings.read_limits`, `readings.mark_stale`. **Produces:**
```python
class SwapError(Exception): retry: bool      # retry=True: nothing changed, try again later
def switch_to(p, kc, s: Settings, st: State, name: str, reason: str, now: int, at_wall: bool = False, sleep=time.sleep) -> dict
def adopt_live(p, kc, s: Settings, st: State, now: int) -> Optional[str]    # "known:<name>" | "added:<name>" | None
def park(p, kc, s: Settings, login: dict, identity: Optional[dict]) -> Account   # add or refresh a parked login
def write_live(p, kc, login: dict, identity: Optional[dict], sleep=time.sleep) -> None   # steps 9-11 below; restores on failure
def storage_check(p, kc) -> List[str]                                       # problems; [] = fine
def login_ends(kc, s: Settings) -> Dict[str, int]                           # name -> epoch seconds
```
The caller holds `store.locked(p)` and saves settings and state afterwards.

`switch_to`, in this order:
1. Read the parked item of `name`; missing, or without `refreshToken` → `SwapError(retry=False)`.
2. Read the live item; no `claudeAiOauth` → `SwapError(retry=False)`.
3. Live `accountUuid` equals the target's → refresh the parked copy from live, set `st.active = name`, return `{"noop": True, …}`.
4. Live login's account unknown to `s` → `SwapError(retry=False)` ("run adopt first").
5. While `claude_dir/".oauth_refresh.lock"` exists, wait in 0.5 s steps, at most 20 s; still there → `SwapError(retry=True)`.
6. If not `at_wall` and live `expiresAt` (ms) is under 600 s away → `SwapError(retry=True)`: a renewal is due, let Claude Code finish it first.
7. Park the live login under its own uuid.
8. Read the live item again; `claudeAiOauth` differs from step 2 → go to 2, at most 3 rounds, then `SwapError(retry=True)`.
9. Write the live item with only `claudeAiOauth` replaced.
10. Identity: copy `claude_json` to `home/backups/claude.json.<now>` (keep the newest 5); wait up to 3 s while `claude_json` + `.lock` exists; set `oauthAccount` to the target's parked identity; delete `cachedUsageUtilization`, `modelAccessCache`, `orgModelDefaultCache`, `clientDataCache`, `metricsStatusCache`, `cachedExtraUsageDisabledReason`; write atomically keeping the file mode. Then `sleep(2)` and re-read: if `oauthAccount.accountUuid` is not the target's, write again, at most 3 times.
11. A failure in 9 or 10 → write the previous `claudeAiOauth` and identity back, then `SwapError(retry=False)`.
12. `readings.mark_stale(p)`; `st.active = name`; `st.hold_back = (reason == "manual")`; if `reason != "manual"`: `st.last_auto_switch_at = now`; clear `st.notified["all-out"]`; entry = `{"at": now, "from": <old name>, "to": name, "reason": reason, "target_before": {"p5": …, "p7": …}}`; `st.last_switch = entry`; `st.pending_cost = {"at": now, "to": name}`; `append_switch`; return entry.

`adopt_live`: live uuid equals the active account's → `None`. Belongs to another known account → refresh its parked copy, `st.active` = that name, `st.hold_back = True`, return `known:<name>`. Unknown → `park` it as a new last account (name = the email's part before `@`, lower-cased, cut to fit the name rule, a digit appended if taken; label from `subscriptionType`: `max`→`Max`, `team`→`Team`, `pro`→`Pro`, else the value capitalised), make it active, return `added:<name>`.

`storage_check` problems: live item unreadable; no `claudeAiOauth`; `claudeAiOauth` lacks one of `accessToken`, `refreshToken`, `expiresAt`, `accountUuid`; `claude_json` unreadable or without `oauthAccount.accountUuid`.

- [ ] **Step 1: Failing tests** (FakeKeychain, temp `Paths`, `sleep` replaced by a no-op):
```python
def test_switch_replaces_only_the_login(self)            # mcpOAuth in the live item is untouched
def test_switch_parks_the_renewed_live_login_first(self) # live has newer tokens than the parked copy; parked copy gets them
def test_switch_writes_identity_and_drops_caches(self)
def test_identity_rewritten_by_session_is_reapplied(self)   # Review Focus 1: sleep hook puts the old oauthAccount back once
def test_same_account_is_a_noop(self)
def test_missing_parked_login_fails_before_any_write(self)
def test_renewal_lock_present_gives_retry(self)
def test_token_about_to_expire_gives_retry_unless_at_wall(self)
def test_live_login_changing_under_us_restarts(self)
def test_write_failure_restores_previous_login(self)     # fail_next_write on the live write
def test_identity_failure_restores_login_and_identity(self)
def test_switch_marks_sessions_stale_and_logs(self)
def test_manual_sets_hold_back_and_not_pacing(self)
def test_adopt_known_account_updates_state_without_swap(self)   # Review Focus 2
def test_adopt_unknown_account_is_added_last(self)
def test_storage_check_lists_each_problem(self)
def test_no_token_value_in_any_exception_or_log_entry(self)
```
- [ ] **Steps 2–5:** Run (FAIL), implement (port the spike's `cmd_swap` and `write_identity`), run (PASS), commit `feat: swap, adopt, storage check`.

### Task 7: Status bar script

**Files:**
- Create: `statusline/statusline.sh` (copy of `~/Documents/dev/cc-accounts-spike/statusbar/statusline-next.sh`), `statusline/statusline-test.sh` (copy of the spike's `statusline-test.sh`)
- Modify both as below. Do not install them; Task 12 does.

Changes to `statusline.sh` (bash 3.2, still one `jq` call, no new processes apart from `mv`):
1. Read `session_id` and `transcript_path` in the existing `jq` call.
2. When `session_id` is non-empty, write `sess/<clean(session_id)>` atomically: line 1 `${CMUX_SURFACE_ID:-}<TAB>cache_exp<TAB>now<TAB>transcript_path`, line 2 `r5_pct r5_reset r7_pct r7_reset`.
3. Stale guard, before a reading is credited to an account: if `sess/<id>.stale` exists and its content equals line 2 → credit nobody and show the signed-in account from its saved record; if it exists and differs → delete it and carry on as today.
4. Accounts file: read a 4th field `marks` and append ` · <marks>` to that account's segment when non-empty. A line whose first field is `@` is not an account: show its 2nd field as a last grey segment (background 236, foreground 250) on line 2.

- [ ] **Step 1:** Add cases to `statusline-test.sh` (same `check` style as the existing "whose numbers are they?" block):
  - `a session record is written`: after one run `sess/test-123` exists, line 1 has 4 tab-separated fields, line 2 equals the reading.
  - `a stale reading is not credited`: `.stale` equal to the reading → the account record is unchanged.
  - `a changed reading clears the stale mark`: `.stale` differs → the record is updated and `.stale` is gone.
  - `marks and note are shown`: conf `a@example.com|a|Max|🔒` plus `@|auto off` → line 2 contains `🔒` and `auto off`.
  - `old three-field accounts file still works`.
- [ ] **Step 2:** Run `/bin/bash statusline/statusline-test.sh "$PWD/statusline/statusline.sh"`; expect the new cases to FAIL.
- [ ] **Step 3:** Implement the four changes.
- [ ] **Step 4:** Run again; expect the last line `all cases printed a bar and exited 0`. Time it: 20 runs through `arch -arm64 /bin/bash` must average under 100 ms.
- [ ] **Step 5:** Commit `feat: status bar session records, stale guard, marks`.

### Task 8: cmux panes

**Files:** Create `ccaccounts/panes.py`, `tests/test_panes.py`, `tests/fixtures/screen_idle.txt`, `screen_typed.txt`, `screen_menu.txt`, `screen_working.txt`.

**Interfaces — Produces:**
```python
class Cmux:
    def __init__(self, bin: str = CMUX_BIN, run=subprocess.run): ...
    def screen(self, surface: str, lines: int = 40) -> str      # "" when the pane is gone or cmux fails
    def send_text(self, surface: str, text: str) -> bool
    def send_key(self, surface: str, key: str) -> bool          # only "enter" and "escape" are accepted
    def notify(self, title: str, body: str) -> bool
def input_is_empty(screen: str) -> bool
def menu_open(screen: str) -> bool
def is_working(screen: str) -> bool
def continue_pane(cmux: Cmux, surface: str, sleep=time.sleep) -> str   # "typed" | "skipped-input" | "working" | "gone"
```
Every cmux call sets `CMUX_QUIET=1`, has a 20 s timeout and never raises.
- `input_is_empty`: take the last line that starts with `❯`; empty means nothing but whitespace follows it. No such line → `False`.
- `menu_open`: the text contains `Stop and wait for limit to reset`.
- `is_working`: the text contains `esc to interrupt`.
- `continue_pane`: screen `""` → `gone`. Menu open → `send_key("escape")`, `sleep(1)`, read again. Working → `working`. Input not empty → `skipped-input`. Otherwise `send_text("continue")`, `sleep(1)`, `send_key("enter")` → `typed`.

Fixtures: `screen_idle.txt` is the bottom of a Claude pane with an empty prompt (a `❯` line between two `─` rules, then the status lines); `screen_typed.txt` the same with `❯ half a sentence`; `screen_menu.txt` contains the four menu lines `1. Stop and wait for limit to reset`, `2. Don't continue automatically`, `3. Switch to usage credits`, `4. Upgrade your plan`; `screen_working.txt` has `esc to interrupt` in its last line.

- [ ] **Step 1: Failing tests:**
```python
def test_input_empty_and_typed(self)
def test_menu_and_working_detection(self)
def test_continue_types_then_enter(self)            # calls: send "continue", send-key enter
def test_continue_closes_menu_with_escape_only(self)    # "escape" sent; "enter" is sent only after the text
def test_continue_skips_when_user_typed(self)       # nothing sent
def test_continue_pane_gone(self)                   # Review Focus 4: run raises FileNotFoundError -> "gone"
def test_send_key_rejects_other_keys(self)          # send_key(s, "down") -> False, cmux not called
```
- [ ] **Steps 2–4:** Run (FAIL), implement, run (PASS).
- [ ] **Step 5:** By hand: open a throwaway cmux pane running `cat`, note its `CMUX_SURFACE_ID` (a UUID, the form the status bar records), and from another pane call `Cmux().send_text(<uuid>, "hello")` and `Cmux().screen(<uuid>)`; expect `hello` in the pane and in the returned text. Commit `feat: cmux pane control`.

### Task 9: The watcher

**Files:** Create `ccaccounts/watcher.py`, `tests/test_watcher.py`.

**Interfaces — Consumes:** everything above. **Produces:**
```python
def snapshot(p, kc, s: Settings, st: State, now: int) -> Tuple[Snapshot, List[Stall]]
def tick(p, kc, cmux, now: int, claude_version=None) -> List[str]    # one line per thing it did
def run(p, interval: float = 5.0) -> None                            # loop; one instance (flock on home/"watcher.lock"); logs to home/"watcher.log"
```
`snapshot`: `eligible` = not paused and not in `st.relogin`; numbers from `read_limits` by email (unknown → 0); `out_until` from `st.out_until`. A stall belongs to the active account only when `stall.at >= st.last_switch["at"]` (or there has been no switch); an older stall is a pane still waiting from the previous account. `active_stalled` = at least one stall belongs to the active account; `any_warm_cache` = a session with `cache_expires_at > now`; `active_can_spend` = `can_spend(p) is True`.

`tick`, under `store.locked(p)`:
1. Every 1800 s: `claude_version()` (default: run `s.claude_bin --version`, first word). Differs from `st.verified_version` → `storage_check`; problems → `s.auto = False`, notify `Claude Code updated: automatic switching is off` with the first problem; none → store the version, notify once `Claude Code <version>: login storage unchanged`.
2. `adopt_live`; `added:` → notify `New account <name> added last`.
3. `login_ends`: a login already ended → add the name to `st.relogin`, notify once `Re-login needed: <name>` (`acct login <name>`). Ends within 7 days, and again within 2 days → notify once each (keys `login7:<name>:<ends>`, `login2:<name>:<ends>` in `st.notified`).
4. Stalls of the active account: for each, `st.out_until[active] = max(old, stall.resets_at or now + 3600)`. With `s.lock` set, notify once per reset time `Locked account <name> is at its limit` and do nothing else.
5. `decide(snapshot)`:
   - `pause_active` set → set that account's `paused`, notify once `<name> can spend paid credits: taken out of automatic use (acct resume <name>)`.
   - `switch` → `switch_to(..., at_wall=(reason == "wall"))`. `SwapError(retry=True)` → log only. `SwapError(retry=False)` → target `paused = "failing"`, notify `Switch to <name> failed`. On success with `continue_panes`: `st.continue_queue = [{"surface", "transcript", "session_id", "due": now + 35, "tries": 0}, …]` for every stall (of any age) with a non-empty surface; stalls without a surface → one notification `A session outside cmux is waiting: type continue`.
   - `wait` → notify once (key `all-out`) `All accounts are out. First back: <name> at <HH:MM>`.
6. An account in `st.out_until` whose time has passed is removed from it. If it is the active one and its stalls are still stalled 60 s later, queue them like in step 5 (Claude Code normally continues by itself). If `st.notified` had `all-out`: notify `<name> is back`, clear the key.
7. Queue entries with `due <= now`: `last_answer_ok(transcript)` → drop. Else `continue_pane`: `typed` → `tries += 1`, `due = now + 45`; `working` → `due = now + 15`; `skipped-input` or `gone` → drop and notify `Could not continue a pane: <reason>`. An entry with `tries == 2` that is still stalled → drop and notify.
8. `st.pending_cost` older than 600 s → append `{"at": now, "cost_of": <its at>, "to": name, "target_after": {"p5", "p7"}}` to the switch log, clear it.
9. Write `bar_conf` when its text changed; `prune_sessions`; save settings and state.

- [ ] **Step 1: Failing tests** (FakeKeychain, a fake cmux recording calls, files written into the temp store):
```python
def test_early_move_switches_without_typing(self)
def test_wall_switch_queues_continue_after_35s(self)
def test_continue_is_typed_only_when_due(self)        # tick at +34 s: nothing; at +35 s: typed
def test_resumed_pane_is_dropped_from_queue(self)
def test_second_try_then_notification(self)
def test_all_out_notifies_once_then_back(self)
def test_stall_sets_out_until_from_transcript(self)   # 1796836200 from the fixture
def test_old_stall_from_before_the_switch_does_not_trigger_again(self)   # tick right after a wall switch: stay
def test_locked_account_at_limit_notifies_once(self)
def test_stall_without_reset_time_is_out_one_hour(self)
def test_retryable_swap_error_is_silent(self)
def test_failed_swap_pauses_target_and_notifies(self)
def test_paid_usage_pauses_and_notifies_once(self)
def test_login_expiry_notifications_fire_once_each(self)  # 7 days, 2 days, ended
def test_new_claude_version_passing_check(self); def test_new_claude_version_failing_check_turns_auto_off(self)
def test_cost_is_logged_ten_minutes_after_a_switch(self)
def test_bar_conf_written_only_on_change(self)
def test_tick_survives_cmux_missing(self)
```
- [ ] **Steps 2–5:** Run (FAIL), implement, run (PASS), commit `feat: watcher`.

### Task 10: The command line

**Files:** Create `ccaccounts/cli.py`, `ccaccounts/signin.py`, `tests/test_cli.py`.

**Interfaces — Produces:** `cli.main(argv: List[str], out=sys.stdout, err=sys.stderr) -> int`; `signin.sign_in(p, kc, claude_bin, email: Optional[str], sso: bool) -> Tuple[dict, dict]` (login, identity).

Commands (each takes the store lock; exit 0 on success, 1 with one line on `err` otherwise):
`status` · `use <name>` (`switch_to` reason `manual`, `at_wall=True`) · `pause <name>` · `resume <name>` (clears any pause reason) · `lock <name>` (switches if needed, then sets `lock`) · `unlock` · `auto on|off` · `order <name>…` · `rename <old> <new>` · `label <name> <text>` · `add <name> [--email ADDR] [--sso]` · `login <name>` · `remove <name>` (refused for the active or locked account; deletes the parked item) · `usage` · `watch` (calls `watcher.run`) · `tick` (one `watcher.tick`, prints its lines) · no arguments → Task 11.

`status` prints one line per account, then one summary line:
```
▶ 1 kz    Team  5h  45% ↻2h39  wk  8% ↻Sun   login ends 2027-01-07
  2 pers  Max   5h ~62% ↻1h09  wk ~13% ↻Sat  login ends 2027-01-05  paused (paid-usage)
automatic: on · lock: none · last switch: 18:35 kz → pers (wall)
```
`usage` prints the same and then `Last switches:` with up to 5 lines `<date> <HH:MM>  <from> → <to>  <reason>  target 5h <before>% → <after>%` (the part after `target` only when known).

`signin.sign_in`: make `home/signin-<8 hex>` (0700); run `claude auth login --claudeai [--email ADDR] [--sso]` with `CLAUDE_CONFIG_DIR` set to it and the terminal attached; read keychain service `Claude Code-credentials-<first 8 hex of sha256(folder path)>`; read `oauthAccount` from `<folder>/.claude.json`; delete that keychain item and the folder (also on failure); return both. `add` refuses when the login's uuid is already known (message names `acct login`); `login` refuses when the uuid is not that account's, and when the account is the active one it also puts the new login into the live item with `swap.write_live`. Both remove the name from `st.relogin`.

- [ ] **Step 1: Failing tests** (`sign_in` replaced by a stub; output captured):
```python
def test_status_format(self)                      # exact text above from a prepared store, now fixed
def test_use_switches_and_sets_hold_back(self)
def test_pause_resume(self); def test_lock_unlock(self); def test_auto_on_off(self)
def test_order_and_rename_and_label_update_bar_conf(self)
def test_add_parks_and_appends_last(self)
def test_add_known_account_is_refused(self)
def test_login_wrong_account_is_refused(self)
def test_login_for_active_account_updates_live_item(self)
def test_remove_refuses_active(self)
def test_usage_lists_last_five(self)
def test_unknown_name_exits_1_with_one_line(self)
def test_signin_cleans_up_on_failure(self)        # temp folder and temp keychain item are gone
```
- [ ] **Steps 2–5:** Run (FAIL), implement, run (PASS), commit `feat: acct command line`.

### Task 11: The picker

**Files:** Create `ccaccounts/picker.py`, `tests/test_picker.py`; modify `ccaccounts/cli.py` (no-argument case).

**Interfaces — Produces:**
```python
class PickerModel:
    def __init__(self, rows: List[str], names: List[str], active: str): ...
    cursor: int
    def key(self, k: str) -> Optional[List[str]]     # the acct arguments to run, or None
def run(p, kc) -> int                                # curses loop around PickerModel and cli.main
```
Keys: `UP`/`DOWN` move (clamped); `ENTER` → `["use", name]`; `SPACE` → `["pause", name]` or `["resume", name]`; `[` → `order` with the row moved one up, `]` one down; `l` → `["lock", name]`, or `["unlock"]` on the locked row; `r` → prompt for the new name → `["rename", name, new]`; `a` → prompt → `["add", new]` (curses is suspended while the sign-in runs); `q`/`ESC` → leave. After a command the list is rebuilt and its one-line result shown at the bottom. The screen shows the `status` lines, `→` at the cursor, and the two help lines from the spec.

No-argument `acct`: on a terminal → `picker.run`. Not on a terminal but with `CMUX_SURFACE_ID` set (the `! acct` case inside a Claude pane) → `cmux new-split down --focus true --command "<path to acct>; exit"` and return 0. Otherwise print `status`.

- [ ] **Step 1: Failing tests:** `test_arrows_clamp`, `test_enter_uses_row`, `test_space_toggles_pause`, `test_brackets_reorder` (`[` on row 2 of `kz, pers` → `["order", "pers", "kz"]`; `[` on row 1 → `None`), `test_lock_and_unlock`, `test_quit_keys`, `test_no_tty_in_cmux_opens_split` (fake cmux records `new-split down`).
- [ ] **Steps 2–4:** Run (FAIL), implement, run (PASS).
- [ ] **Step 5:** By hand in a cmux pane: `./acct` shows the list; ↑ ↓ move; `q` closes. Commit `feat: picker`.

### Task 12: Install and live acceptance

**Files:** Create `ccaccounts/install.py`, `tests/test_install.py`, `skills/usage/SKILL.md`, `skills/acct/SKILL.md`, `README.md`; modify `ccaccounts/cli.py` (`install`, `uninstall`).

`acct install` (each step prints one line; safe to run twice):
1. Create `home` (0700).
2. Migrate the spike: for each name in `~/.cc-accounts-spike/index.json`, read keychain service `cc-accounts-spike`, account `<name>`, `park` it, and after a successful read-back delete the spike item. Order `kz`, `pers`; labels `Team`, `Max`. Then `adopt_live`.
3. `s.claude_bin` = the absolute path of `claude` (`shutil.which`, else `~/.nvm/versions/node/*/bin/claude`, newest).
4. Symlink `/usr/local/bin/acct` → the repository's `acct`.
5. Back up `~/.claude/statusline.sh` and `statusline-test.sh` to `~/.claude/backups/<file>.<YYYY-MM-DD-HHMM>`, copy the repository versions over them, run `/bin/bash ~/.claude/statusline-test.sh`; a failing run restores the backups and stops.
6. Copy `skills/usage` and `skills/acct` to `~/.claude/skills/`.
7. Write `~/Library/LaunchAgents/com.dmytro.cc-accounts.plist` (`/usr/bin/python3`, `<repo>/acct`, `watch`; `RunAtLoad`, `KeepAlive`; stdout and stderr to `home/watcher.log`), then `launchctl bootout gui/$UID/com.dmytro.cc-accounts` (errors ignored) and `launchctl bootstrap gui/$UID <plist>`.
`acct uninstall` boots the agent out and removes the plist, the symlink and the two skills. It keeps the parked logins and says so.

Skills: `usage` — "Run `acct usage` with the Bash tool and show its output unchanged in a code block. Add nothing." `acct` — "Run `acct <the user's arguments>` with the Bash tool and show the output unchanged. With no arguments run `acct` (it opens the account picker in a split below). Never choose an account yourself."

`README.md`: what it is, the command table, the picker keys, where files live, `! acct` from inside a Claude pane, how to uninstall, and "after a Claude Code update" behaviour.

- [ ] **Step 1: Failing tests** (launchctl, symlink target and skill folder redirected by environment): `test_migrates_spike_logins_and_deletes_them_after_read_back`, `test_migration_keeps_spike_item_when_park_fails`, `test_install_twice_is_harmless`, `test_statusline_restore_on_failing_harness`, `test_plist_content`.
- [ ] **Steps 2–4:** Run (FAIL), implement, run the whole suite (PASS). Commit `feat: install`.
- [ ] **Step 5: Live acceptance, with Dima's go-ahead for each line that switches:**
  1. `./acct install`; `acct status` shows both accounts and `▶` on the one in use; `security find-generic-password -s cc-accounts-spike` fails; `launchctl print gui/$UID/com.dmytro.cc-accounts` shows it running.
  2. The status bar shows the same accounts; `acct pause pers` puts `⏸` on its segment within a minute; `acct resume pers` removes it.
  3. `acct auto off`, then `acct use <other>` in a throwaway Haiku session's workspace: its next answer comes from the other account, its bar flips `▶`, and no number of the old account appears under the new one. `acct use <first>` goes back. `acct auto on`.
  4. `! acct` inside a Claude pane opens the picker in a split below; Esc closes it.
  5. `/usage` in a session prints the `acct usage` text.
  6. Leave `watcher.log` open for 10 minutes of normal work: no errors, no switch without a rule.
- [ ] **Step 6:** Delete `~/Documents/dev/cc-accounts-spike/` and `~/.cc-accounts-spike/` only after steps 1–6 passed and Dima agrees. Update `~/.claude/projects/-Users-admin-Documents-dev/memory/claude-account-switcher.md`. Commit `docs: readme`.

### Task 13: The Dzen Money agent's own login (needs Dima at the browser)

**Files:** Modify `~/Library/LaunchAgents/com.dmytro.dzen-money-agent.plist`; nothing in this repository except a README paragraph.

- [ ] **Step 1:** Read the plist and the agent's start script in `~/Documents/dev/dzen-money` to see which Claude settings, MCP servers and permissions it relies on. Write them down in the README paragraph.
- [ ] **Step 2:** Create `~/.claude-dzen` (0700) and copy over only what step 1 found.
- [ ] **Step 3:** Ask Dima to run `CLAUDE_CONFIG_DIR=~/.claude-dzen claude auth login --email <his personal address>` and finish it in the browser. This is a second, separate sign-in of the personal account; the pool's parked copy is not touched.
- [ ] **Step 4:** Add `CLAUDE_CONFIG_DIR=/Users/admin/.claude-dzen` to the plist's `EnvironmentVariables`, reload the agent, and check with `CLAUDE_CONFIG_DIR=~/.claude-dzen claude auth status` that it names the personal account while `acct status` shows Koolzone in use.
- [ ] **Step 5:** Trigger one agent run and confirm it answered (its own log). Commit the README paragraph `docs: dzen agent login`.
