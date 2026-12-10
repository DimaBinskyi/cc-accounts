# cc-accounts

A small tool for one person who has several Claude subscriptions on one Mac (below: `kz` and `pers`). Claude
Code keeps one login for the whole Mac. This tool parks every login in the macOS Keychain, swaps the one
Claude Code uses when you ask (or when a limit is reached), and shows all accounts and their limits in the
status bar. `acct` is its command line. It is Python 3 standard library only and runs on `/usr/bin/python3`.

## Install

```
./acct install
```

Run it from this folder (the repository). Eight steps, one line each; safe to run twice. It moves the earlier
spike's parked logins into the tool's own Keychain items, **copies the program to `~/.claude/accounts/app`**,
links `/usr/local/bin/acct` to that copy, installs the status bar from the copy (and runs its test), copies
the `/acct` skill and loads the launch agent that runs the copy's watcher. The first install leaves **automatic
switching off**: use the tool by hand for a while, then turn it on with `acct auto on`.

The installed tool runs from the copy, never from this folder, so editing the code here changes nothing on
its own: after a change run `./acct install` again **from the repository** (the `acct` on your PATH would
copy the old copy onto itself). A copy that fails leaves the previous one in place and stops the install.

If the install prints `note: add "refreshInterval": 60 to statusLine in settings.json, ...`, add that key to
the `statusLine` entry of `~/.claude/settings.json` yourself (the tool only reads that file). Without it the
status bar is only redrawn when Claude Code answers, and a pane that has been stopped at a limit for two
hours is forgotten before its account is back.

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
| `acct install` / `acct uninstall` | copy the program and set up the watcher, status bar, skill and link from the copy / take them away |
| `acct help` | this list |

Inside Claude Code the skill `/acct <arguments>` runs the same commands, for example `/acct usage` or
`/acct use pers`. `/usage` stays Claude Code's own command: the tool brings no skill of that name, and an
install takes away the `usage` skill an earlier version brought.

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

Type `! acct` in Claude Code's prompt (cmux). The command itself runs on your Mac before anything is sent
to the model, so it works at a limit too (Claude Code may then try to comment on the output; at a limit
that comment just fails). It opens the picker in a split below that pane; `Esc` closes the split. Outside
cmux it prints the status instead.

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
| the installed copy of the program | `~/.claude/accounts/app/` |
| command link (to the copy) and skill | `/usr/local/bin/acct`, `~/.claude/skills/acct` |

No file, log or message of the tool holds a token; tokens exist only in the Keychain.

## After a Claude Code update

The tool touches Claude Code's own login storage, so it checks it again after each update. The watcher reads
the Claude Code version every 30 minutes. On a new version it checks that the login is still stored the way
the tool expects. If so, it carries on and notifies once ("login storage unchanged"). If not, automatic
switching turns itself off and you are notified; switching by hand (`acct use`) still works as far as the
storage allows, and every write is read back to be sure. Look at `watcher.log`, then turn switching on again
with `acct auto on` once the tool matches the new Claude Code.

## When something goes wrong

Notifications come through cmux with the title "Claude accounts". When three in a row could not be sent, the
status bar says `cmux unreachable`. Every notification, and what to do:

| Notification | What to do |
|---|---|
| `Re-login needed: <name> (acct login <name>)` | the login of `<name>` has ended: run `acct login <name>` |
| `Login of <name> ends in <N days> (<date>): acct login <name>` | renew it before that date with `acct login <name>` |
| `New account <name> added last` | you signed in by hand (`/login`) to an account the tool did not know; it is now the last one in the order. Rename it with `acct rename` if you like |
| `Lock on <name> released: you signed in to <other>` | you signed in by hand to another account while `<name>` was locked; lock again with `acct lock` if you want |
| `<name> can spend paid credits: taken out of automatic use (acct resume <name>)` | that account may use paid extra usage, so automatic switching no longer picks it (`⏸ paid`). Turn paid usage off for it, then `acct resume <name>` |
| `Locked account <name> can spend paid credits` | the locked account may use paid extra usage; the lock keeps it in use. `acct unlock` or turn paid usage off |
| `<name> can spend paid credits (automatic switching is off)` | as above, with automatic switching off: switch by hand (`acct use`) or turn paid usage off |
| `Locked account <name> is at its limit` | the lock keeps you on it: wait for the reset, or `acct use <other>` (that ends the lock) |
| `All accounts are out. First back: <name> at <time>` (or `unknown`) | every account is at a limit; nothing to do, the watcher moves on when one is back |
| `<name> is back` | an account came back after all were out; the watcher carries on by itself |
| `Switch to <name> failed` | the switch went wrong and could not be tried again; `<name>` is paused (`⏸ failing`, see below) |
| `Switching to <name> keeps failing: <reason>` | the watcher keeps trying (for example while Claude Code renews its login); look at the reason and `watcher.log` if it does not clear up |
| `A session outside cmux is waiting: type continue` | a session that is not in a cmux pane stopped at a limit; the tool never types outside cmux, so type `continue` there yourself |
| `A pane did not continue after two tries` | look at that pane and type `continue` yourself |
| `Could not continue a pane: its input line is not empty` | the watcher does not type over your draft; finish or clear it and type `continue` |
| `Could not continue a pane: the limit menu did not close` | close Claude Code's limit menu with `Esc` (never pick paid credits) and type `continue` |
| `Could not continue a pane: the pane is gone or cmux failed` | the pane was closed or cmux did not answer; nothing to do unless the session still waits |
| `Claude Code <version>: login storage unchanged` | after an update the tool checked how Claude Code stores its login; all is well |
| `Claude Code updated: automatic switching is off (<problem>)` | see "After a Claude Code update" below |
| `Claude Code's version could not be read: run "acct install"` | Claude Code moved (for example after a node upgrade); run `./acct install` from the repository so the tool finds it again. Until then the storage check cannot run |
| `Account files are damaged: <file and problem>` | a settings or state file in `~/.claude/accounts` cannot be read; the watcher touches nothing until it is repaired (told once an hour) |
| `The account watcher is failing: see watcher.log` | every round of the watcher fails; the reason is in `~/.claude/accounts/watcher.log` (told once an hour) |

**`⏸ failing`.** Switching to that account failed and could not be retried, so automatic switching leaves it
alone. The reason is in `watcher.log` (the line `switch to <name> failed: ...`). Fix it, then
`acct resume <name>`; `acct login <name>` clears it too. The cause is not always the paused account: the
switch also fails when the signed-in side is broken, for example when Claude Code has no stored login (sign
in with `/login`) or when `~/.claude.json` cannot be read as JSON.

**"restoring the previous login also failed".** A switch failed halfway and putting the previous login back
failed too: Claude Code may be signed in to the wrong account or to none. Run `acct status`, then `acct use
<name>` for the account you want, or `/login` in Claude Code. Before each swap the tool copies
`~/.claude.json` to `~/.claude/accounts/backups/claude.json.<time>` (the last five are kept), so an identity
that went wrong can be taken from there.

**A `/login` by hand.** The watcher notices it within seconds: the login is parked under its account (a new
account is added last), the account becomes the one in use, a lock on another account is released, and what
the tool knew about the account's limits is forgotten and read afresh. Like `acct use`, a hand login holds
the watcher back (below).

**The hold after `acct use`.** Choosing an account yourself (`acct use`, `acct lock`, `/login`) means the
watcher does not move you back to an account higher in the order by itself. It still moves on when the
account in use reaches 95 % of the 5-hour limit, 98 % of the week or a limit; the hold ends with that next
automatic switch. To stay on one account whatever happens, use `acct lock <name>`.

**Automatic switching off.** With `acct auto off` the tool switches nothing and types nothing into any pane,
not even `continue`. It still notifies, and `acct use` still works.

**Removing a parked login for good.** `acct remove <name>` forgets the account and deletes its parked login,
the Keychain item of service `cc-accounts` whose account is that account's id (refused while it is in use or
locked). Items of that service can also be deleted by hand in Keychain Access; never delete
`Claude Code-credentials`, Claude Code's own login.

## Other programs on this Mac

Every program that uses Claude Code's default login (the Keychain item `Claude Code-credentials` and
`~/.claude.json`) follows the account in use: when the tool switches, it switches too. That includes
`claude` in other terminals and anything that starts `claude` for you. If such a program must stay on one
account, give it a login folder of its own before turning automatic switching on: run it with
`CLAUDE_CONFIG_DIR` set to a folder of its own and sign it in there once (`claude auth login`). It then keeps
its own login and the tool leaves it alone.

The Dzen Money agent on this Mac is set up that way. Its folder is `~/.claude-dzen`, named by the line
`CLAUDE_CONFIG_DIR=/Users/admin/.claude-dzen` in the agent's `apps/agent/.env`, and it is signed in to the
personal account. Its login is a Keychain item of its own (`Claude Code-credentials-2a4170df`), which the
tool never reads or writes. When that login ends, sign it in again and restart the agent:

```
CLAUDE_CONFIG_DIR=~/.claude-dzen claude auth login
launchctl kickstart -k gui/$(id -u)/com.dmytro.dzen-money-agent
```

## Uninstall

```
acct uninstall
```

Boots the launch agent out and removes it (`launch agent removed`), the `/usr/local/bin/acct` link (only if
it points into the copy or into this folder), the skill files the tool brought (other files in those skill
folders stay) and the copy in `~/.claude/accounts/app`. If the launch agent file cannot be removed, the copy
is kept and the command says so (launchd would otherwise keep starting a program that is gone); remove
`~/Library/LaunchAgents/com.dmytro.cc-accounts.plist` by hand and run it again. The status bar's accounts file is rewritten with the
account lines only, without marks, since nothing keeps them up to date any more. The parked logins and the
settings stay in the Keychain (service `cc-accounts`) and `~/.claude/accounts`. The status bar is not put
back: the new one works without the tool. To forget one account use `acct remove <name>`.
