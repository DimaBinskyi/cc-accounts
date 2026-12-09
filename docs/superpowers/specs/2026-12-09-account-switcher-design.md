# Claude Code account switcher: design

Date: 2026-12-09. Status: approved by Dima on 2026-12-09 ("build the tool"). Three small checks are still open (section 9). Plan: `docs/superpowers/plans/2026-12-09-account-switcher.md`.
Evidence labels: **[live]** = observed on this Mac with Claude Code 2.1.337, **[code]** = read in the installed program, not run.

## 1. What this is and why

Dima uses Claude Code inside cmux with two claude.ai subscriptions of his own: a Koolzone Team seat and a personal Max plan. Each has a 5-hour limit and a weekly limit. On 9 Dec he hit the personal 5-hour limit in the middle of work, ran `/login` by hand, typed "continue" and carried on. He wants that to happen by itself, to see every account's limits at all times, and to be warned before a login runs out.

The tool treats his accounts as one pool with a priority order and moves every Claude Code session on the Mac from one account to the next, in place: same panes, same conversations, no restart.

## 2. Goals

1. Switch automatically on the 5-hour and weekly limits, early when possible, and rescue stalled panes when a limit is hit anyway.
2. An always-visible accounts line in the Claude Code status bar (line 2 of the bar installed on 9 Dec).
3. Add an account at any time; change the priority order; use-now, pause, lock, automatic on/off.
4. A `usage` view of all accounts and the last 5 switches, replacing `/usage`.
5. Desktop notifications for the few events that need Dima.
6. Never spend money.

## 3. Non-goals for version 1

Phone push. Forecasts of when a limit will be reached. Per-project account rules. Fetching usage for accounts that are not in use. Automatic compacting before a switch. Typing "continue" into terminals other than cmux panes. The Claude desktop app and Claude in Chrome (they have their own sign-ins).

## 4. What would make it a failure even if it works

- A login is lost and Dima has to sign in again because of the tool.
- The tool presses Enter on Claude Code's limit menu. One option there is paid usage credits. Only Esc is ever sent.
- Work continues on paid credits because the tool kept an account in use that could spend them.
- Text is typed into a pane that is not a stalled Claude session, or over something Dima is typing.
- Token values appear in a file, a log or on screen.
- Personal finance data (the Dzen Money agent) goes through the company organisation.
- Limit numbers are shown under the wrong account.

## 5. Approaches

**A. One stored login, swapped in place (chosen).** Claude Code keeps one login for the whole Mac in one keychain item. The tool keeps every account's login parked in its own keychain item and writes the wanted one into Claude Code's item. Running sessions pick it up on their next request. Trade-offs: the whole Mac is on one account at a time; a switch makes every open conversation re-read itself once on the new account; the tool touches Claude Code's own storage, so it must be re-checked after Claude Code updates.

**B. One configuration folder per account.** Each account lives in its own `CLAUDE_CONFIG_DIR`. A switch means closing each session and resuming it under the other folder. Trade-offs: accounts never mix and different projects could use different accounts at the same time, but every switch restarts every pane, settings and plugins exist once per folder, and it is not what Dima does by hand today.

**C. Remind only.** Show limits and tell Dima when to run `/login`. Cheapest and safest, but it does not remove the interruption, which is the point.

Dima picked A on 9 Dec because he wants what his manual `/login` plus "continue" gave him: the same window carries on. Per-project rules were dropped as a consequence.

## 6. Facts the design rests on

Storage
- **[live]** The login is the `claudeAiOauth` key of one keychain item: service `Claude Code-credentials`, account = the macOS user. The same item holds other secrets (`mcpOAuth`), so only that key is replaced.
- **[live]** The item is about 6.8 KB. It must be written the way Claude Code writes it: `security add-generic-password -U -a <user> -s <service> -X <hex of ASCII JSON>` as arguments (the `security -i` route only fits command lines up to 4032 characters), then read back and compared.
- **[code]** The identity (email, organisation, seat) is `oauthAccount` in `~/.claude.json`, next to account-bound caches (`cachedUsageUtilization`, `modelAccessCache`, `orgModelDefaultCache`, `clientDataCache`, `metricsStatusCache`).
- **[live]** A separate `CLAUDE_CONFIG_DIR` is a separate login slot (service name gets `-<8 hex of sha256(dir)>`). A login made there works when written into the default item.
- **[code]** Token renewal is compare-and-swap under `~/.claude/.oauth_refresh.lock` and `.storage-write.lock`. Two copies of one login must never be in use: a renewal through one makes the other useless.
- **[live]** A login ends about a month after sign-in (`refreshTokenExpiresAt`); use does not extend it.

Switching
- **[live]** Swapping login **and** identity moved three busy sessions (199k, 242k and 639k tokens of context) to the other account on their next request, within about 70 seconds, with nothing typed.
- **[live]** Swapping only the keychain login is not enough: a new process still reported the old email and organisation, a busy session stayed on the old account for at least 82 seconds, and an idle session followed only after about 30 seconds without a request.
- **[live]** A conversation started on the Team seat continued on the personal account and back. No refusal.
- **[live]** Cost of a switch: each open conversation is re-read once in full. The three sessions above took the personal account from 2% to 12% of its 5-hour window and from 13% to 15% of its week.

Limits
- **[live]** Every status line run receives `rate_limits.five_hour` and `seven_day` (`used_percentage`, `resets_at`) for the account that answered that session last, and `prompt_cache.expires_at` for that session. This is the only source of limit numbers that needs no network call. Numbers move in jumps: 75% to 92% in 35 minutes on a heavy day.
- **[live]** At a limit Claude Code does not block the prompt. It shows "Continuing automatically at <time> · Esc to cancel" and continues by itself on the same account when the limit resets. The options menu opens only with `/rate-limit-options`; Esc closes it.
- **[live]** After a swap a stalled session does not resume by itself (waited 80 seconds). Typing "continue" resumes it, with or without Esc first.
- **[live]** A limit hit is written to the transcript as an assistant line with `isApiErrorMessage: true, error: "rate_limit"`. **[code]** The hook event `StopFailure` with matcher `rate_limit` fires at that moment.
- **[code]** Claude Code's own usage data also knows per-model weekly windows. The status line only receives the 5-hour and the weekly one.

Paid extra usage
- **[code]** Every response says why paid extra usage is not available (header `anthropic-ratelimit-unified-overage-disabled-reason`). Claude Code keeps the last value in `~/.claude.json` as `cachedExtraUsageDisabledReason`; no value means paid usage is available.
- **[live]** Personal account: `org_level_disabled`. Nothing can be spent.
- **[live]** Koolzone seat: extra usage is switched on for the seat (`hasExtraUsageEnabled: true`), and on 9 Dec the reason was `out_of_credits`: enabled, but nothing to spend. If Koolzone adds credits, a session at the limit may carry on with paid credits instead of stalling. Not observed, and it cannot be tested without spending.

## 7. Behaviour (Dima's decisions unless marked "my call")

**Pool.** Order today: 1 Koolzone Team seat, short name `kz`; 2 personal Max, short name `pers`. A new account joins last. Short names and plan labels (Team, Max, Pro) come from the tool.

**Early move.** When the account in use reaches 95% of its 5-hour window or 98% of its week, move to the first account in the order that is not paused, has a valid login and is below both thresholds. Nothing is typed: sessions follow by themselves.

**Reserve.** The part above the thresholds is used last. My calls on the details:
- The reserve never causes a switch by itself. If the account in use is above its threshold and no other account is below both of its thresholds, stay until the wall.
- At the wall, when no account is below its thresholds, go to the account with the most room left in its 5-hour window rather than the first in the order, because the re-read alone can use several percent.
- An account that hit a wall is out until that limit resets (next rule), so each account is entered at most once per window and switches cannot loop.

**Out after a wall (my call).** When a session hits a limit, that account is out until the limit resets: the reset time of the window that shows 100%, else the time named in the limit message in the transcript, else the 5-hour reset on record, else one hour. This also holds when the saved numbers were still below the thresholds, and when the limit is one the status bar does not show, such as a per-model weekly cap: any limit stop counts as a wall for that account. "Going back" never returns to an account that is out.

**At the wall.** When a session hits a limit before the early move happened: swap, then in every stalled cmux pane send Esc if the limit menu is open, type `continue` and press Enter. Only cmux panes are typed into; a stalled session elsewhere only gets a notification.
- My call: wait 35 seconds after the swap before typing, check that the pane answered, retry once, then notify.
- My call: if the pane's input line already holds text, do not type; notify instead.

**All accounts out.** Wait. When the first account resets, switch to it and continue the stalled panes, day or night. Paid usage is never chosen.

**Going back.** Return to a higher-priority account only when it is usable again and the move is free: no open session still has a warm prompt cache. Otherwise stay until the account in use reaches its threshold.

**Pacing (my call).** At least 10 minutes between automatic switches, except at the wall.

**Manual controls.** Terminal command, working name `acct`, plus slash commands that call it:
- `acct` with no arguments: a picker (Dima asked for this on 9 Dec). It lists the accounts with their numbers; ↑ ↓ move, Enter switches to the marked account. My call for the other keys in the same screen: Space pauses or resumes, `[` and `]` move the account up or down in the priority, `r` renames, `l` locks or unlocks, `a` adds an account, `q` or Esc closes.
- The picker must be reachable from inside a Claude pane without a model request, so it also works when the account in use is at its limit. How (for example a prompt hook that opens it in a cmux split below the pane) is for the builder to verify.
- `acct status`: the accounts with their numbers.
- `acct use <name>`: switch now. My call: automation stays on, but the "going back" rule is suspended until the next automatic move, so it does not bounce straight back.
- `acct pause <name>` / `acct resume <name>`: leave an account out of automatic choices.
- `acct lock <name>` / `acct unlock`: switch to it and stay there whatever happens. My call: at its limit, behave like plain Claude Code and notify once.
- `acct auto on|off`: automatic switching on or off, staying on the current account.
- `acct order <name> <name> …`: set the priority.
- `acct rename <name> <new name>` and `acct label <name> <plan label>`: change the short name and the plan label shown in the bar. The email and the limits belong to the login and cannot be edited.
- `acct add <name>`, `acct login <name>`, `acct remove <name>`: see "Accounts" below.
- `acct usage`: all accounts plus the last 5 switches. A personal skill named `usage` calls it, which replaces the built-in `/usage` (the built-in stays reachable as `/cost` and `/stats`).

**Accounts.** `acct add` signs in under a temporary configuration folder (`claude auth login`, Dima completes it in the browser), parks that login, and removes the temporary slot so only one copy exists. `acct login` does the same for an account whose login ran out. A `/login` done by hand inside a session is adopted: a known account is treated as `acct use`, an unknown one is added last and announced.

**Status bar.** Line 2 already shows order number, short name, plan, `▶` for the account in use, 5-hour % with countdown, week % with reset day, `~` for last-seen numbers, and `⛔ … limit · back HH:MM`. The switcher adds: re-login needed, paused, locked, automatic off, days until the login ends when under 10, and the time of the last switch. In a narrow pane reset times go first, then the week %. Numbers of an account not in use are last-seen; its 5-hour number becomes 0 once its reset time has passed.

**Notifications (through cmux).** Re-login needed. All accounts out, and the first one back. A login ends in 7 days and in 2 days. A switch that failed. Not every switch.

**Failed switch (my call).** Put the previous login back, mark the target account as failing, notify.

**Paid extra usage (Dima, 9 Dec).** When the tool sees that the account in use can spend paid credits (no "not available" reason saved for it), it moves to the next account, takes that account out of automatic use and notifies once. Dima puts it back with `acct resume <name>`, after extra usage is turned off for the seat or if he decides the credits may be used. The check runs on the account in use only; it needs no request of its own. The status bar marks such an account.

**After a Claude Code update (my call).** The tool remembers the Claude Code version it last worked with. On a new version it checks the storage before the first swap: the live item can be read, holds `claudeAiOauth` with the fields the tool copies, and `~/.claude.json` holds `oauthAccount`. If the check passes it carries on and notifies once. If not, automatic switching turns itself off and Dima is told. Every write is verified by reading back, and a parked copy is replaced only by a login that was just read successfully.

**Switch log.** Every switch records time, from, to, reason, and the target account's limit numbers before and 10 minutes after, so the cost of switching is known.

**Dzen Money agent.** It gets its own personal sign-in in its own configuration folder, so it never follows the pool into the company organisation.

## 8. Shape of the solution (my calls; the builder may change details)

- **Language:** Python 3 standard library only, run with `/usr/bin/python3`. No installs, the keychain code is already proven in the spike, and it does not depend on nvm or Homebrew paths (Claude's shell on this Mac runs under Rosetta with a minimal PATH; only `/usr/local/bin` is visible for a symlink).
- **Store.** One keychain item per parked account holding `claudeAiOauth` and `oauthAccount`. One settings file (order, names, plan labels, paused, lock, automatic on/off, thresholds). One state file the status bar can read in a few milliseconds. The bar never touches the keychain.
- **Swap.** One routine, used by everything: check that the live login is parked (adopt it if not); refuse while the live access token is about to be renewed; park the live login again (it may have been renewed); re-read to confirm nothing changed; replace `claudeAiOauth` in the live item; read back; write `oauthAccount` into `~/.claude.json` and drop the account-bound caches; record the switch. Any failure restores the previous state.
- **Watcher.** One launchd agent, the only thing that switches automatically. It reads the numbers the status bar script already saves per account, applies the rules of section 7 as a pure function (state in, action out) and calls the swap routine. It finds stalled panes by reading the end of each open session's transcript (the status bar script records which transcript and which cmux pane belong to a session), so no hook has to be installed; the recorded limit error carries the exact reset time (`quotaLimits.resetsAt`) **[live]**.
- **Limit numbers.** The status bar script stays the collector, because it is the only place Claude Code hands the numbers out. It must also save, per session: the cmux pane, when its prompt cache ends, and whether its numbers are from before the last switch. A session that has not answered since a switch still carries the previous account's numbers, and those must not be credited to the new account.
- **Names and order** have one owner, the switcher. `~/.claude/statusline-accounts.conf` is either written by it or replaced by its settings file.
- **Spike.** `~/Documents/dev/cc-accounts-spike/` is throwaway. Its two parked logins (keychain service `cc-accounts-spike`) are moved into the product's store at install, then the spike is deleted.

## 9. Open checks

Run on 9 Dec between 20:23 and 20:27 with the spike (`part_b.py t4`, `t5`, `resume`), the personal login live and Koolzone as the other account. All three passed; the results are under the list.
1. **A parked login whose access token has expired** (after about 8 hours every parked login is in that state). Expected: Claude Code renews it by itself on the first request. If it does not, the watcher has to renew parked logins before swapping them in, which is one more component.
2. **A swap while a session is in the middle of a long turn.** Decides how long the watcher waits before typing "continue" and whether an early move can interrupt a turn.
3. **A new process resuming a conversation saved under the other account** (`claude --resume`). Organisations with limited retention can refuse this **[code]**. If refused, a pane restarted after a switch needs `--fork-session`; the tool would only tell Dima.

Results **[live]**:
1. **Passed.** The parked Koolzone login was marked as expired two minutes earlier and swapped in. The session's next message was answered by Koolzone (5-hour window 0%, reset 01:20) within 2 seconds. Afterwards the live login had a new access token and a new refresh token, valid for 480 minutes; the end of the login (7 Jan 2027) did not move. Claude Code renews by itself, so the watcher needs no renewal step. Because the refresh token changes at a renewal, the copy parked before it is dead: the swap must always park the live login first, as section 8 says.
2. **Passed.** A session was in one turn of eight 6-second shell calls when the login was swapped (login only, no identity). Its requests moved to Koolzone between 10 and 15 seconds after the swap, in the middle of the turn, with no error, and the turn finished normally. This fits a re-read about 30 seconds after the last read. It does not explain the afternoon's case of a busy session that stayed on the old account for 82 seconds after a login-only swap, so the tool does not rely on a fixed delay: it swaps the identity as well (three busy sessions followed on their next request) and checks that a pane answered. An early move does not interrupt a turn; 35 seconds before typing "continue" stays.
3. **Passed.** A conversation started by one process on the personal account was resumed by a new process (`claude -p --resume`) while the Koolzone login was live, and again after the personal login was back. All three calls answered without an error or a refusal. The test does not show which account answered the resumed call; that a conversation carries on across accounts was shown in the afternoon's test.

Known and accepted: sessions keep the previous organisation's rules file and model list until restarted **[code]**.

A reviewer read this document on 9 Dec as the builder would. Its questions about the reserve, the time an account stays out after a wall, paid extra usage and Claude Code updates are answered in sections 6 and 7; the first two open checks above are the ones it still needs.

## 10. Left to the builder

File locations and names; the final command name; how to wait for or take Claude Code's renewal lock during a swap; the launchd label and polling rhythm; the exact cmux commands for notifying, reading and typing; how slash commands are packaged; test layout (the rules as table-driven unit tests, the keychain behind a fake, one opt-in test against the real keychain); how the Dzen Money agent's configuration folder gets the settings it needs.
