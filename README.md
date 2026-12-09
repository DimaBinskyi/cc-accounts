# cc-accounts

A small tool for one person who has several Claude subscriptions on one Mac (below: `kz` and `pers`). Claude
Code keeps one login for the whole Mac. This tool parks every login in the macOS Keychain, swaps the one
Claude Code uses when you ask (or when a limit is reached), and shows all accounts and their limits in the
status bar. `acct` is its command line. It is Python 3 standard library only and runs on `/usr/bin/python3`.

## Install

```
./acct install
```

Seven steps, one line each; safe to run twice. It moves the earlier spike's parked logins into the tool's
own Keychain items, links `/usr/local/bin/acct`, installs the status bar (and runs its test), copies the two
skills and loads the launch agent that runs the watcher. The first install leaves **automatic switching
off**: use the tool by hand for a while, then turn it on with `acct auto on`.

## Commands

| Command | What it does |
|---|---|
| `acct` | opens the account picker (on a terminal); the status when not on one |
| `acct status` | the accounts, their limits, which one is in use (`▶`) |
| `acct use <name>` | switch to `<name>` now |
| `acct pause <name>` | keep `<name>` out of automatic switching |
| `acct resume <name>` | let automatic switching use `<name>` again |
| `acct lock <name>` | switch to `<name>` and keep automatic switching away from it |
| `acct unlock` | end the lock |
| `acct auto on` / `acct auto off` | turn automatic switching on or off |
| `acct order <name>...` | set the priority order (every account once) |
| `acct rename <old> <new>` | give an account another short name |
| `acct label <name> <text>...` | change the label shown for an account |
| `acct add <name> [--email ADDR] [--sso]` | sign in to one more account (opens the browser) |
| `acct login <name> [--sso]` | sign in again to renew an account's login |
| `acct remove <name>` | forget an account and its parked login |
| `acct usage` | the status and the last five switches |
| `acct watch` | run the watcher (what the launch agent runs) |
| `acct tick` | run one round of the watcher and print what it did |
| `acct install` / `acct uninstall` | set up / take away the watcher, skills and link |
| `acct help` | this list |

Inside Claude Code the skills `/usage` (shows `acct usage`) and `/acct <arguments>` run the same commands.

## The picker

`acct` with no arguments:

| Key | Does |
|---|---|
| `↑` `↓` or `j` `k` | move |
| `Enter` | use the marked account |
| `Space` | pause / resume it |
| `[` `]` | move it up / down in the priority |
| `l` | lock / unlock |
| `r` | rename |
| `a` | add an account |
| `q` or `Esc` | close |

### From inside a Claude pane

Type `! acct` in Claude Code's prompt (cmux). It runs on your Mac and makes no model request, so it works
at a limit too. It opens the picker in a split below that pane; `Esc` closes the split. Outside cmux it
prints the status instead.

## The status bar

One segment per account, e.g. `▶ ① kz Team · 5h 45% ↻2h39 · wk 8% ↻Sun`. The marks:

| Mark | Meaning |
|---|---|
| `▶` | the account in use |
| `~` before a number | last seen, not live (the account is not in use) |
| `⛔` | at its 5-hour or week limit; shows when it is back |
| `⏸` | paused by you (`acct pause`) |
| `⏸ paid` | taken out of automatic use because it can spend paid credits; `acct resume` puts it back |
| `⏸ failing` | taken out because switching to it failed; fix it, then `acct resume` |
| `🔒` | locked (`acct lock`) |
| `🔑 re-login` | its login ended: `acct login <name>` |
| `🔑 Nd` | its login ends in N days (shown under 10 days) |

The line also says `auto off` when automatic switching is off and `⇄ HH:MM` for a switch in the last day.

## What the watcher does

The watcher (the launch agent) looks every few seconds. With automatic switching on it moves to the next
account at 95 % of the 5-hour limit or 98 % of the week, and at once when a session hits a limit. At least
10 minutes lie between automatic switches, except at such a limit. After a swap it waits 35 seconds and then
types `continue` into the cmux panes that were stopped at a limit.

What it types: only `Esc` on Claude Code's limit menu, and only the word `continue` with Enter. What it never
does: press Enter on the limit menu (one of its options spends paid credits), type into a pane that is
working or whose input line holds a draft, type outside cmux (it only notifies), or choose paid credits: an
account that can spend them is taken out of automatic use (`⏸ paid`).

Automatic switching on or off: `acct auto on` / `acct auto off`. `acct lock <name>` pins one account whatever
the limits say. Choosing another account yourself ends the lock: `acct use <other>` says `lock on <name>
released`, and a `/login` by hand to another account does too (with a notification).

## Where things live

| What | Where |
|---|---|
| settings (accounts, order, auto, lock) | `~/.claude/accounts/settings.json` |
| state | `~/.claude/accounts/state.json` |
| switch log | `~/.claude/accounts/switches.jsonl` |
| watcher log (rotated at 1 MB) | `~/.claude/accounts/watcher.log` |
| launch agent's own output | `~/.claude/accounts/watcher.stderr.log` |
| copies of `~/.claude.json` made before a swap (last 5) | `~/.claude/accounts/backups/` |
| parked logins | Keychain, service `cc-accounts`, account = the account's id |
| Claude Code's own login | Keychain, service `Claude Code-credentials`: only its `claudeAiOauth` is replaced |
| status bar and its accounts file | `~/.claude/statusline.sh`, `~/.claude/statusline-accounts.conf` |
| earlier status bar files | `~/.claude/backups/<file>.<date>` |
| launch agent | `~/Library/LaunchAgents/com.dmytro.cc-accounts.plist` |
| command link and skills | `/usr/local/bin/acct`, `~/.claude/skills/usage`, `~/.claude/skills/acct` |

No file, log or message of the tool holds a token; tokens exist only in the Keychain.

## After a Claude Code update

The tool touches Claude Code's own login storage, so it checks it again after each update. The watcher reads
the Claude Code version every 30 minutes. On a new version it checks that the login is still stored the way
the tool expects. If so, it carries on and notifies once ("login storage unchanged"). If not, automatic
switching turns itself off and you are notified; switching by hand (`acct use`) still works as far as the
storage allows, and every write is read back to be sure. Look at `watcher.log`, then turn switching on again
with `acct auto on` once the tool matches the new Claude Code.

## Uninstall

```
acct uninstall
```

Boots the launch agent out and removes it, the `/usr/local/bin/acct` link (only if it points into this
folder) and the two skills. The parked logins and the settings stay in the Keychain (service `cc-accounts`)
and `~/.claude/accounts`. The status bar is not put back: the new one works without the tool. To forget one
account use `acct remove <name>`.
