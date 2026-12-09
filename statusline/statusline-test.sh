#!/bin/bash
# Test harness for the status line.
#   bash ~/.claude/statusline-test.sh            run every case against ~/.claude/statusline.sh
#   bash ~/.claude/statusline-test.sh FILE       run them against another copy of the script
#   bash ~/.claude/statusline-test.sh | cat -v   show the escape codes
# The cases use a temporary store, accounts file and identity file, so nothing of the
# real ~/.claude is read or written: the three STATUSLINE_* variables point into $tmp.

script=${1:-$HOME/.claude/statusline.sh}
runner=(/bin/bash)
arch -arm64 /usr/bin/true 2>/dev/null && runner=(arch -arm64 /bin/bash)
tmp=$(mktemp -d /tmp/statusline-test.XXXXXX)
trap 'rm -rf "$tmp"' EXIT
now=$(date +%s)
repo="$tmp/koolzone"
fails=0

# Every run, whatever helper starts it, gets a store, an accounts file and an identity file
# inside $tmp. Exporting them here is the backstop; each helper below also sets all three.
printf '{\n  "oauthAccount": {\n    "emailAddress": "a@example.com"\n  }\n}\n' > "$tmp/id.json"
printf 'a@example.com|a|Max\nb@example.com|b|Pro\n' > "$tmp/accounts.conf"
export STATUSLINE_STATE_DIR="$tmp/state" STATUSLINE_ACCOUNTS_CONF="$tmp/accounts.conf" STATUSLINE_IDENTITY_FILE="$tmp/id.json"

# a small git repository with one uncommitted change, on a feature branch
mkdir -p "$repo"
(
  cd "$repo" || exit
  git init -q -b main . && echo one > a.txt && git add a.txt
  git -c user.name=test -c user.email=test@example.com commit -q -m one
  git checkout -q -b feat/status-line && echo two >> a.txt
) > /dev/null 2>&1

run() {   # run <title> <columns> <json> [extra arguments for env, such as -u NAME or NAME=value]
  local title=$1 columns=$2 json=$3 out rc
  shift 3
  out=$(printf '%s' "$json" | STATUSLINE_ACCOUNTS_CONF="$tmp/accounts.conf" STATUSLINE_IDENTITY_FILE="$tmp/id.json" \
    env "$@" COLUMNS="$columns" STATUSLINE_STATE_DIR="$tmp/state" "${runner[@]}" "$script" 2>&1)
  rc=$?
  printf '\n\033[1m%s\033[0m\n%s\n' "$title" "$out"
  if [ "$rc" -ne 0 ] || [ -z "$out" ]; then
    fails=$((fails + 1)); printf '\033[31mFAILED: exit %s, %s\033[0m\n' "$rc" "$([ -z "$out" ] && echo 'no output' || echo 'see above')"
  fi
}

full=$(cat <<EOF
{
  "session_id": "test-123",
  "session_name": "koolzone dev",
  "cwd": "$repo",
  "model": { "id": "claude-fable-5-2", "display_name": "Fable 5.2" },
  "effort": { "level": "high" },
  "fast_mode": false,
  "thinking": { "enabled": true },
  "workspace": {
    "current_dir": "$repo",
    "project_dir": "$repo",
    "added_dirs": [],
    "repo": { "host": "bitbucket.org", "owner": "koolzone", "name": "koolzone" }
  },
  "version": "2.1.337",
  "output_style": { "name": "default" },
  "cost": {
    "total_cost_usd": 3.4567,
    "total_duration_ms": 4337000,
    "total_api_duration_ms": 912000,
    "total_lines_added": 120,
    "total_lines_removed": 34
  },
  "context_window": {
    "total_input_tokens": 225000,
    "total_output_tokens": 8000,
    "context_window_size": 1000000,
    "used_percentage": 22.5,
    "remaining_percentage": 77.5
  },
  "prompt_cache": { "caching_observed": true, "warm": true, "ttl": "1h", "expires_at": $((now + 2400)), "hit_ratio": 0.94, "misses": 0 },
  "pr": { "number": 42, "review_state": "approved" },
  "rate_limits": {
    "five_hour": { "used_percentage": 42, "resets_at": $((now + 9000)) },
    "seven_day": { "used_percentage": 18, "resets_at": $((now + 300000)) }
  }
}
EOF
)
edit() { printf '%s' "$full" | jq -c "$1"; }

run "normal session" 160 "$full"
run "narrow pane, 70 columns" 70 "$full"
run "very narrow pane, 45 columns" 45 "$full"
run "context almost full, cache cold, fast mode, own output style" 160 \
  "$(edit '.context_window.used_percentage = 93 | .context_window.total_input_tokens = 1240000 | .prompt_cache.warm = false | .prompt_cache.recache_tokens_if_cold = 1240000 | .fast_mode = true | .output_style.name = "Explanatory"')"
run "5-hour limit reached" 160 "$(edit '.rate_limits.five_hour.used_percentage = 100')"
run "weekly limit reached" 160 "$(edit '.rate_limits.seven_day.used_percentage = 100')"
rm -rf "$tmp/state"
run "no limits in the session (old session, API key)" 160 "$(edit 'del(.rate_limits)')"
run "limits with empty fields" 160 "$(edit '.rate_limits = {five_hour: null, seven_day: {used_percentage: null}} | .cost = null | .prompt_cache = null | .effort = null | .session_name = null | .pr = null')"
run "folder that is not a git repository" 160 "$(edit '.cwd = "/tmp" | .workspace = {current_dir: "/tmp"} | .pr = null')"
run "folder that does not exist" 160 "$(edit '.cwd = "/nonexistent/x" | .workspace = {current_dir: "/nonexistent/x"}')"
run "not inside cmux" 160 "$full" -u CMUX_WORKSPACE_ID
run "accounts file missing" 160 "$full" STATUSLINE_ACCOUNTS_CONF="$tmp/none"
run "not signed in (no identity file)" 160 "$full" STATUSLINE_IDENTITY_FILE="$tmp/none"
run "only a model name" 160 '{"model":{"display_name":"Fable 5.2"}}'
run "empty object" 160 '{}'
run "no input at all" 160 ''
run "broken JSON" 160 '{"model": '

# ── whose numbers are they? ──────────────────────────────────────────────────
check() {  # check <title> <reading as jq edit> <expected record of account a>
  printf '%s' "$full" | jq -c --arg id "${CHECK_SID:-test-123}" "$2 | .session_id = \$id" | env COLUMNS=160 STATUSLINE_STATE_DIR="$tmp/own" STATUSLINE_IDENTITY_FILE="$tmp/id.json" \
    STATUSLINE_ACCOUNTS_CONF="$tmp/none" "${runner[@]}" "$script" > /dev/null 2>&1
  local got; got=$(cat "$tmp/own/acct/a@example.com" 2>/dev/null)
  if [ "$got" = "$3" ]; then printf 'ok      %s\n' "$1"; else fails=$((fails + 1)); printf '\033[31mFAILED  %s: record is "%s", expected "%s"\033[0m\n' "$1" "$got" "$3"; fi
}
printf '\n\033[1mwhose numbers are they?\033[0m\n'
rm -rf "$tmp/own"; mkdir -p "$tmp/own/acct"
echo "50 $((now + 3000)) 20 $((now + 300000))" > "$tmp/own/acct/a@example.com"
check "a reading from another account does not overwrite the signed-in account" \
  ".rate_limits = {five_hour: {used_percentage: 2, resets_at: $((now + 17000))}, seven_day: {used_percentage: 14, resets_at: $((now + 100000))}}" \
  "50 $((now + 3000)) 20 $((now + 300000))"
check "the same window with a higher number is taken" \
  ".rate_limits = {five_hour: {used_percentage: 61, resets_at: $((now + 3000))}, seven_day: {used_percentage: 21, resets_at: $((now + 300000))}}" \
  "61 $((now + 3000)) 21 $((now + 300000))"
CHECK_SID=idle-pane   # a pane that was idle is another session, and its reading does not change
check "the same window with a lower number from a pane's first run is ignored" \
  ".rate_limits = {five_hour: {used_percentage: 40, resets_at: $((now + 3000))}, seven_day: {used_percentage: 19, resets_at: $((now + 300000))}}" \
  "61 $((now + 3000)) 21 $((now + 300000))"
check "the same window with a lower number (a pane that was idle, reading unchanged) is ignored" \
  ".rate_limits = {five_hour: {used_percentage: 40, resets_at: $((now + 3000))}, seven_day: {used_percentage: 19, resets_at: $((now + 300000))}}" \
  "61 $((now + 3000)) 21 $((now + 300000))"
unset CHECK_SID
echo "2 $((now + 17000)) 21 $((now + 300000))" > "$tmp/own/acct/a@example.com"
check "a wrong 5-hour record heals when the weekly window proves the account" \
  ".rate_limits = {five_hour: {used_percentage: 88, resets_at: $((now + 3000))}, seven_day: {used_percentage: 22, resets_at: $((now + 300000))}}" \
  "88 $((now + 3000)) 22 $((now + 300000))"
echo "97 $((now - 60)) 22 $((now + 300000))" > "$tmp/own/acct/a@example.com"
check "a new 5-hour window after the old one ended is taken" \
  ".rate_limits = {five_hour: {used_percentage: 1, resets_at: $((now + 18000))}, seven_day: {used_percentage: 22, resets_at: $((now + 300000))}}" \
  "1 $((now + 18000)) 22 $((now + 300000))"

# ── session records, stale marks, marks and note ─────────────────────────────
# go <state dir> <json> [NAME=value ...]: one run against a private store, prints the bar.
# The store, the accounts file and the identity file are set here for every run; a NAME=value
# after them may replace the accounts file or the width (never the store).
go() {
  local state=$1 json=$2
  shift 2
  printf '%s' "$json" | env COLUMNS=160 STATUSLINE_IDENTITY_FILE="$tmp/id.json" STATUSLINE_ACCOUNTS_CONF="$tmp/none" "$@" \
    STATUSLINE_STATE_DIR="$state" "${runner[@]}" "$script" 2>&1
}
expect() {  # expect <title> <got> <expected>
  if [ "$2" = "$3" ]; then printf 'ok      %s\n' "$1"; else fails=$((fails + 1)); printf '\033[31mFAILED  %s: got "%s", expected "%s"\033[0m\n' "$1" "$2" "$3"; fi
}
has() { case "$1" in *"$2"*) return 0 ;; esac; return 1; }
expect_has() {  # expect_has <title> <text> <needle>
  if has "$2" "$3"; then printf 'ok      %s\n' "$1"; else fails=$((fails + 1)); printf '\033[31mFAILED  %s: "%s" not found\033[0m\n' "$1" "$3"; fi
}
expect_lacks() {  # expect_lacks <title> <text> <needle>
  if has "$2" "$3"; then fails=$((fails + 1)); printf '\033[31mFAILED  %s: "%s" found\033[0m\n' "$1" "$3"; else printf 'ok      %s\n' "$1"; fi
}
width() {  # width <text with colour codes>: columns on screen (a character outside the basic plane counts 2)
  local plain chars wide
  plain=$(printf '%s' "$1" | sed $'s/\033\\[[0-9;]*m//g')
  chars=$(printf '%s' "$plain" | LC_ALL=en_US.UTF-8 wc -m)
  wide=$(printf '%s' "$plain" | LC_ALL=C grep -o $'\xf0' | wc -l)
  echo $((chars + wide))
}
nth() { printf '%s\n' "$1" | sed -n "${2}p"; }   # nth <text> <line number>
reading() {  # reading <5h %> <5h reset> <week %> <week reset>: the rate_limits edit
  echo ".rate_limits = {five_hour: {used_percentage: $1, resets_at: $2}, seven_day: {used_percentage: $3, resets_at: $4}}"
}
R5=$((now + 3000)); R7=$((now + 300000))
NOTE_ON=$'\033[48;5;236m\033[38;5;250m auto off '   # how the note segment starts
printf 'a@example.com|a|Max|🔒\n@|auto off\n' > "$tmp/marks.conf"
printf 'a@example.com|a|Max|🔒\nb@example.com|b|Pro\n' > "$tmp/marks-only.conf"
printf 'a@example.com|a|Max|🔒\nb@example.com|b|Pro\n@|auto off\n' > "$tmp/marks-note.conf"

printf '\n\033[1msession records\033[0m\n'
rm -rf "$tmp/rec"; mkdir -p "$tmp/rec"
go "$tmp/rec" "$(edit '.transcript_path = "/tmp/proj/t-123.jsonl"')" CMUX_SURFACE_ID=surf-1 > /dev/null
rec="$tmp/rec/sess/test-123"
expect "a session record is written: four tab-separated fields (surface, cache expiry, transcript)" \
  "$(awk -F'\t' 'NR == 1 { print NF "|" $1 "|" $2 "|" $4 }' "$rec" 2>/dev/null)" "4|surf-1|$((now + 2400))|/tmp/proj/t-123.jsonl"
seen=$(awk -F'\t' 'NR == 1 { print $3 }' "$rec" 2>/dev/null)
case "$seen" in ''|*[!0-9]*) seen_ok=no ;; *) if [ "$seen" -ge "$now" ] && [ "$seen" -le $((now + 60)) ]; then seen_ok=yes; else seen_ok=no; fi ;; esac
expect "the session record's seen_at is the time of the run" "$seen_ok" yes
expect "the session record's line 2 equals the reading" "$(nth "$(cat "$rec" 2>/dev/null)" 2)" "42 $((now + 9000)) 18 $((now + 300000))"
expect "the session record has two lines" "$(awk 'END { print NR }' "$rec" 2>/dev/null)" 2
expect "no temporary file is left in sess/" "$(ls -A "$tmp/rec/sess" 2>/dev/null)" "test-123"
go "$tmp/rec" "$(edit 'del(.rate_limits) | del(.prompt_cache)')" CMUX_SURFACE_ID= > /dev/null
expect "a session that knows nothing still writes a full record (empty surface and transcript, 0, -)" \
  "$(awk -F'\t' 'NR == 1 { print NF "|" $1 "|" $2 "|" $4 } NR == 2 { print $0 }' "$rec" 2>/dev/null | tr '\n' '/')" "4||0|/- 0 - 0/"
go "$tmp/rec" "$(edit '.transcript_path = "/tmp/a\tb\r\nc/x.jsonl"')" CMUX_SURFACE_ID=$'s\tu\r\nrf' > /dev/null
expect "TAB, CR and LF are removed from the transcript path and the surface id" \
  "$(awk -F'\t' 'NR == 1 { print NF "|" $1 "|" $4 } END { print NR }' "$rec" 2>/dev/null | tr '\n' '/')" "4|surf|/tmp/abc/x.jsonl/2/"

printf '\n\033[1msession ids that must not be written\033[0m\n'
rm -rf "$tmp/ids"
for id in '..' '../../x' '.hidden' '.tmp.1' 'foo.stale' ''; do
  go "$tmp/ids" "$(printf '%s' "$full" | jq -c --arg id "$id" '.session_id = $id')" > /dev/null
  expect "session id \"$id\" writes no record" "$(ls -A "$tmp/ids/sess" 2>/dev/null)" ""
done
go "$tmp/ids" "$(edit 'del(.session_id)')" > /dev/null
expect "a missing session id writes no record" "$(ls -A "$tmp/ids/sess" 2>/dev/null)" ""
go "$tmp/ids" "$(printf '%s' "$full" | jq -c '.session_id = "a/b c"')" > /dev/null
expect "an unsafe character in a session id becomes _" "$(ls -A "$tmp/ids/sess" 2>/dev/null)" "a_b_c"

printf '\n\033[1mstale marks\033[0m\n'
rm -rf "$tmp/st"; mkdir -p "$tmp/st/acct" "$tmp/st/sess"
echo "50 $R5 20 $R7" > "$tmp/st/acct/a@example.com"
echo "61 $R5 21 $R7" > "$tmp/st/sess/test-123.stale"
out=$(go "$tmp/st" "$(edit "$(reading 61 "$R5" 21 "$R7")")" CMUX_SURFACE_ID=s)
expect "a stale reading is not credited" "$(cat "$tmp/st/acct/a@example.com" 2>/dev/null)" "50 $R5 20 $R7"
expect "the stale mark stays while the reading is unchanged" "$([ -f "$tmp/st/sess/test-123.stale" ] && echo there || echo gone)" there
expect_has "the signed-in account is shown from its saved record" "$out" "5h 50%"
expect_lacks "the stale numbers are not shown for the signed-in account" "$out" "5h 61%"
expect "the stale reading is still written to the session record" "$(nth "$(cat "$tmp/st/sess/test-123" 2>/dev/null)" 2)" "61 $R5 21 $R7"
echo "60 $R5 21 $R7" > "$tmp/st/sess/test-123.stale"
go "$tmp/st" "$(edit "$(reading 61 "$R5" 21 "$R7")")" CMUX_SURFACE_ID=s > /dev/null
expect "a changed reading clears the stale mark: the record is updated" "$(cat "$tmp/st/acct/a@example.com" 2>/dev/null)" "61 $R5 21 $R7"
expect "a changed reading clears the stale mark: the mark is gone" "$([ -e "$tmp/st/sess/test-123.stale" ] && echo there || echo gone)" gone
printf '61 %s 21 %s' "$R5" "$R7" > "$tmp/st/sess/test-123.stale"   # no trailing newline
echo "50 $R5 20 $R7" > "$tmp/st/acct/a@example.com"
go "$tmp/st" "$(edit "$(reading 61 "$R5" 21 "$R7")")" CMUX_SURFACE_ID=s > /dev/null
expect "a stale mark without a trailing newline still matches" "$(cat "$tmp/st/acct/a@example.com" 2>/dev/null)" "50 $R5 20 $R7"
echo "50 $R5 20 $R7" > "$tmp/st/acct/a@example.com"
rm -f "$tmp/st/sess/test-123.stale"
echo "61 $R5 21 $R7" > "$tmp/st/sess/other-session.stale"
go "$tmp/st" "$(edit "$(reading 61 "$R5" 21 "$R7")")" CMUX_SURFACE_ID=s > /dev/null
expect "another session's stale mark does not stop this session being credited" "$(cat "$tmp/st/acct/a@example.com" 2>/dev/null)" "61 $R5 21 $R7"

# a run that carries no rate limits says nothing about the login: it must not use up the mark
rm -rf "$tmp/sg"; mkdir -p "$tmp/sg/acct" "$tmp/sg/sess"
echo "50 $R5 20 $R7" > "$tmp/sg/acct/a@example.com"
echo "61 $R5 21 $R7" > "$tmp/sg/sess/test-123.stale"
go "$tmp/sg" "$(edit 'del(.rate_limits)')" CMUX_SURFACE_ID=s > /dev/null
expect "a run without rate limits leaves the stale mark alone" "$([ -f "$tmp/sg/sess/test-123.stale" ] && echo there || echo gone)" there
expect "a run without rate limits changes no account record" "$(cat "$tmp/sg/acct/a@example.com" 2>/dev/null)" "50 $R5 20 $R7"
go "$tmp/sg" "$(edit "$(reading 61 "$R5" 21 "$R7")")" CMUX_SURFACE_ID=s > /dev/null
expect "after it, the old numbers are still not credited" "$(cat "$tmp/sg/acct/a@example.com" 2>/dev/null)" "50 $R5 20 $R7"
expect "after it, the old numbers leave the mark in place" "$([ -f "$tmp/sg/sess/test-123.stale" ] && echo there || echo gone)" there
go "$tmp/sg" "$(edit "$(reading 62 "$R5" 21 "$R7")")" CMUX_SURFACE_ID=s > /dev/null
expect "then new numbers are credited" "$(cat "$tmp/sg/acct/a@example.com" 2>/dev/null)" "62 $R5 21 $R7"
expect "then new numbers clear the mark" "$([ -e "$tmp/sg/sess/test-123.stale" ] && echo there || echo gone)" gone


# ── fresh readings ───────────────────────────────────────────────────────────
# A reading is fresh when it differs from the one the same session had on its previous run.
# Inside one window a fresh reading replaces the record even when it is lower (the allowance of
# an account can change); one that has not changed only raises it.
printf '\n\033[1mfresh readings\033[0m\n'
srun() {  # srun <state dir> <session id> <5h %> <5h reset> <week %> <week reset>: one run of that session
  go "$1" "$(printf '%s' "$full" | jq -c --arg id "$2" "$(reading "$3" "$4" "$5" "$6") | .session_id = \$id")" > /dev/null
}
arec() { cat "$1/acct/a@example.com" 2>/dev/null; }
rm -rf "$tmp/fr"; mkdir -p "$tmp/fr/acct"
echo "50 $R5 20 $R7" > "$tmp/fr/acct/a@example.com"
srun "$tmp/fr" pane-a 60 "$R5" 20 "$R7"
expect "a first reading higher than the record raises it" "$(arec "$tmp/fr")" "60 $R5 20 $R7"
srun "$tmp/fr" pane-a 8 "$R5" 20 "$R7"
expect "the same window, the session's reading goes 60 to 8: the record shows 8" "$(arec "$tmp/fr")" "8 $R5 20 $R7"
expect "the fresh lower reading is also the session's record" "$(nth "$(cat "$tmp/fr/sess/pane-a")" 2)" "8 $R5 20 $R7"

echo "60 $R5 20 $R7" > "$tmp/fr/acct/a@example.com"
srun "$tmp/fr" pane-b 30 "$R5" 20 "$R7"
expect "a session's first run ever with a lower number leaves the record alone" "$(arec "$tmp/fr")" "60 $R5 20 $R7"
srun "$tmp/fr" pane-b 30 "$R5" 20 "$R7"
expect "an unchanged reading, lower than the record written by another session, does not lower it" "$(arec "$tmp/fr")" "60 $R5 20 $R7"
srun "$tmp/fr" pane-b 30 "$R5" 20 "$R7"
expect "and not on a third run either" "$(arec "$tmp/fr")" "60 $R5 20 $R7"

echo "60 $R5 20 $R7" > "$tmp/fr/acct/a@example.com"
srun "$tmp/fr" pane-c 60 "$R5" 20 "$R7"
srun "$tmp/fr" pane-c 65 "$R5" 20 "$R7"
expect "a fresh higher reading (60 to 65) raises the record" "$(arec "$tmp/fr")" "65 $R5 20 $R7"
srun "$tmp/fr" pane-d 64 "$R5" 20 "$R7"
srun "$tmp/fr" pane-d 65 "$R5" 20 "$R7"
expect "a fresh reading equal to the record changes nothing" "$(arec "$tmp/fr")" "65 $R5 20 $R7"

# the event that led to the rule: a week at 100 %, the next day the same week at 8 %
rm -rf "$tmp/wk"; mkdir -p "$tmp/wk/acct"
echo "40 $R5 100 $R7" > "$tmp/wk/acct/a@example.com"
out=$(go "$tmp/wk" "$(edit "$(reading 40 "$R5" 100 "$R7")")" CMUX_SURFACE_ID=s)
expect "the record at the weekly limit shows the limit" "$(arec "$tmp/wk")" "40 $R5 100 $R7"
expect_has "the bar shows the week as blocked" "$(nth "$out" 2)" "week limit"
out=$(go "$tmp/wk" "$(edit "$(reading 45 "$R5" 8 "$R7")")" CMUX_SURFACE_ID=s)
expect "week 100 to 8 with the same reset time: the weekly part is 8, the 5-hour part follows its own rule (raised to 45)" \
  "$(arec "$tmp/wk")" "45 $R5 8 $R7"
expect_has "the bar now shows the week at 8 %" "$(nth "$out" 2)" "wk 8%"
expect_lacks "the bar no longer shows the weekly limit" "$(nth "$out" 2)" "week limit"
out=$(go "$tmp/wk" "$(edit "$(reading 45 "$R5" 8 "$R7")")" CMUX_SURFACE_ID=s)
expect "the next run with the same reading changes nothing" "$(arec "$tmp/wk")" "45 $R5 8 $R7"
echo "45 $R5 100 $R7" > "$tmp/wk/acct/a@example.com"
go "$tmp/wk" "$(edit "$(reading 45 "$R5" 8 "$R7")")" CMUX_SURFACE_ID=s > /dev/null
expect "an unchanged reading does not bring a weekly limit down, however old the record" "$(arec "$tmp/wk")" "45 $R5 100 $R7"

# a session id that gets no session record is never fresh
for id in '' '.hidden' 'foo.stale'; do
  rm -rf "$tmp/nr"; mkdir -p "$tmp/nr/acct"
  echo "60 $R5 20 $R7" > "$tmp/nr/acct/a@example.com"
  srun "$tmp/nr" "$id" 20 "$R5" 20 "$R7"
  srun "$tmp/nr" "$id" 8 "$R5" 20 "$R7"
  expect "session id \"$id\" is never fresh: a lower reading does not replace the record" "$(arec "$tmp/nr")" "60 $R5 20 $R7"
done

# a fresh reading is still not credited when the stale mark covers it, or to an account it does not fit
rm -rf "$tmp/fs"; mkdir -p "$tmp/fs/acct" "$tmp/fs/sess"
echo "60 $R5 20 $R7" > "$tmp/fs/acct/a@example.com"
srun "$tmp/fs" pane-e 61 "$R5" 21 "$R7"
echo "10 $R5 5 $R7" > "$tmp/fs/acct/a@example.com"
echo "7 $R5 5 $R7" > "$tmp/fs/sess/pane-e.stale"
srun "$tmp/fs" pane-e 7 "$R5" 5 "$R7"
expect "a fresh reading equal to the stale mark is still credited to nobody" "$(arec "$tmp/fs")" "10 $R5 5 $R7"
echo "50 $R5 20 $R7" > "$tmp/fs/acct/a@example.com"
srun "$tmp/fs" pane-f 3 "$((now + 17000))" 2 "$((now + 100000))"
srun "$tmp/fs" pane-f 4 "$((now + 17000))" 3 "$((now + 100000))"
expect "a fresh reading with other reset times is another account's: the signed-in record is untouched" "$(arec "$tmp/fs")" "50 $R5 20 $R7"

printf '\n\033[1mmarks and note\033[0m\n'
out=$(go "$tmp/mk" "$full" STATUSLINE_ACCOUNTS_CONF="$tmp/marks.conf")
expect_has "marks and note are shown: the mark is on the account's segment" "$(nth "$out" 2)" " · 🔒 "
expect_has "marks and note are shown: the note is a last grey segment (236 / 250)" "$(nth "$out" 2)" "$NOTE_ON"
expect "marks and note: the bar is still three lines" "$(printf '%s\n' "$out" | awk 'END { print NR }')" 3
out=$(go "$tmp/mk" "$full" STATUSLINE_ACCOUNTS_CONF="$tmp/accounts.conf")
expect_has "old three-field accounts file still works" "$(nth "$out" 2)" "a Max · 5h 42%"
expect_lacks "old three-field accounts file: no note segment" "$(nth "$out" 2)" $'\033[48;5;236m'
expect_lacks "old three-field accounts file: no mark" "$(nth "$out" 2)" "🔒"
printf '@|first note\na@example.com|a|Max|🔒\n@|second note\nb@example.com|b|Pro\n' > "$tmp/many.conf"
out=$(go "$tmp/mk" "$full" STATUSLINE_ACCOUNTS_CONF="$tmp/many.conf")
expect_has "the @ line may come first and a later one wins" "$(nth "$out" 2)" "second note"
expect_lacks "the earlier @ line is not shown" "$(nth "$out" 2)" "first note"
expect_has "accounts after an @ line are still read" "$(nth "$out" 2)" "b Pro"
printf '@|first note\na@example.com|a|Max\n@|\n' > "$tmp/empty-note.conf"
out=$(go "$tmp/mk" "$full" STATUSLINE_ACCOUNTS_CONF="$tmp/empty-note.conf")
expect_lacks "an empty note shows nothing" "$(nth "$out" 2)" $'\033[48;5;236m'
expect_lacks "an empty last @ line also removes the earlier note" "$(nth "$out" 2)" "first note"
expect_lacks "an @ line is not an account (no second numbered segment)" "$(nth "$out" 2)" "②"

printf '\n\033[1mmarks and note on a narrow pane\033[0m\n'
out=$(go "$tmp/mk" "$full" STATUSLINE_ACCOUNTS_CONF="$tmp/marks-note.conf" COLUMNS=60)
expect "60 columns with marks and a note: three lines" "$(printf '%s\n' "$out" | awk 'END { print NR }')" 3
for n in 1 2 3; do
  w=$(width "$(nth "$out" "$n")")
  if [ "$w" -le 60 ]; then printf 'ok      60 columns with marks and a note: line %s is %s wide\n' "$n" "$w"
  else fails=$((fails + 1)); printf '\033[31mFAILED  60 columns with marks and a note: line %s is %s wide\033[0m\n' "$n" "$w"; fi
done
expect_has "60 columns with marks and a note: the mark stays" "$(nth "$out" 2)" " · 🔒 "
# the note is the first thing line 2 gives up: pick a width where only the note does not fit
rm -rf "$tmp/nd"; mkdir -p "$tmp/nd/acct"; echo "10 $((now + 5000)) 5 $((now + 200000))" > "$tmp/nd/acct/b@example.com"
plain=$(go "$tmp/nd" "$full" STATUSLINE_ACCOUNTS_CONF="$tmp/marks-only.conf" COLUMNS=999)
w=$(width "$(nth "$plain" 2)")
out=$(go "$tmp/nd" "$full" STATUSLINE_ACCOUNTS_CONF="$tmp/marks-note.conf" COLUMNS=999)
expect_has "wide enough: note and reset times are both shown" "$(nth "$out" 2)" "$NOTE_ON"
out=$(go "$tmp/nd" "$full" STATUSLINE_ACCOUNTS_CONF="$tmp/marks-note.conf" COLUMNS=$((w + 8)))
expect_lacks "a little too narrow: the note is dropped first" "$(nth "$out" 2)" "auto off"
expect_has "a little too narrow: the reset times of the others are still shown" "$(nth "$out" 2)" "5h ~10% ↻"
expect_has "a little too narrow: the marks are still shown" "$(nth "$out" 2)" " · 🔒 "

printf '\n\033[1ma store that cannot be written\033[0m\n'
rm -rf "$tmp/ro"; mkdir -p "$tmp/ro/sess" "$tmp/ro/acct"; chmod 555 "$tmp/ro/sess" "$tmp/ro/acct"
err=$(printf '%s' "$full" | env COLUMNS=160 STATUSLINE_IDENTITY_FILE="$tmp/id.json" STATUSLINE_ACCOUNTS_CONF="$tmp/none" \
  STATUSLINE_STATE_DIR="$tmp/ro" "${runner[@]}" "$script" 2>&1 > /dev/null)
chmod 755 "$tmp/ro/sess" "$tmp/ro/acct"
expect "the session and account writes print nothing when they cannot open their file" "$err" ""

printf '\n'
if [ "$fails" -eq 0 ]; then echo "all cases printed a bar and exited 0"; else echo "$fails case(s) FAILED"; exit 1; fi
