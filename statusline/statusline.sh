#!/bin/bash
# Claude Code status line: three powerline lines.
#   1 session   model · effort | context | cache | session time | output style
#   2 accounts  every known claude.ai account with its 5-hour and weekly limit,
#               its marks (4th field of the accounts file) and a note (the "@" line)
#   3 place     session name | git branch | folder
# Besides drawing, every run records what this session last saw (sess/<session id>) for the
# account switcher, and honours the stale marks the switcher leaves (sess/<session id>.stale).
# Every input field is optional: the script never fails and never prints nothing.
# Each line drops its least important details until it fits the pane.
# Works in bash 3.2 (macOS /bin/bash). Needs a Nerd Font for the separator.

input=$(cat)
export LC_ALL=en_US.UTF-8

STATE_DIR="${STATUSLINE_STATE_DIR:-$HOME/.claude/cache/statusline}"
ACCOUNTS_CONF="${STATUSLINE_ACCOUNTS_CONF:-$HOME/.claude/statusline-accounts.conf}"
IDENTITY_FILE="${STATUSLINE_IDENTITY_FILE:-${CLAUDE_CONFIG_DIR:-$HOME}/.claude.json}"

ESC=$'\033'
SEP=$'\xee\x82\xb0'   # U+E0B0, the powerline arrow

# ── every stdin field in one jq call ─────────────────────────────────────────
eval "$(printf '%s' "$input" | jq -r '
  def s: if . == null then "" else tostring end;
  def q(v): v | (if type == "number" then floor else . end) | s | @sh;
  "now=\(now | floor)",
  "model=\(q(.model.display_name))",
  "effort=\(q(.effort.level))",
  "fast=\(q(.fast_mode))",
  "ctx_pct=\(q(.context_window.used_percentage))",
  "ctx_tokens=\(q(.context_window.total_input_tokens))",
  "dur_ms=\(q(.cost.total_duration_ms))",
  "cache_seen=\(q(.prompt_cache.caching_observed))",
  "cache_warm=\(q(.prompt_cache.warm))",
  "cache_exp=\(q(.prompt_cache.expires_at))",
  "cache_size=\(q(.prompt_cache.recache_tokens_if_cold))",
  "r5_pct=\(q(.rate_limits.five_hour.used_percentage))",
  "r5_reset=\(q(.rate_limits.five_hour.resets_at))",
  "r7_pct=\(q(.rate_limits.seven_day.used_percentage))",
  "r7_reset=\(q(.rate_limits.seven_day.resets_at))",
  "sname=\(q(.session_name))",
  "style=\(q(.output_style.name))",
  "cwd=\(q(.workspace.current_dir // .cwd))",
  "session_id=\(q(.session_id))",
  "tpath=\(q(.transcript_path))"
' 2>/dev/null)"

# ── helpers ──────────────────────────────────────────────────────────────────
isnum() { case "${1:-}" in ''|*[!0-9]*) return 1 ;; esac; return 0; }
isnum "${now:-}" || now=$(date +%s)
[ -n "${model:-}" ] || model="Claude"
cols=${COLUMNS:-}; isnum "$cols" || cols=999   # Claude Code passes the pane width

SEG_BG=(); SEG_FG=(); SEG_TX=(); SEG_LEN=0
seg() {    # seg <background 256-colour> <text> [foreground] [extra columns]
  [ -n "$2" ] || return 0
  local i=${#SEG_BG[@]}
  SEG_BG[$i]=$1; SEG_TX[$i]=$2; SEG_FG[$i]=${3:-255}
  SEG_LEN=$((SEG_LEN + ${#2} + 4 + ${4:-0}))   # text, two spaces, arrow, wide first glyph, wide glyphs beyond it
}
clear_segs() { SEG_BG=(); SEG_FG=(); SEG_TX=(); SEG_LEN=0; }
flush() {  # print the collected segments as one line
  local n=${#SEG_BG[@]} i out=""
  if [ "$n" -gt 0 ]; then
    for ((i = 0; i < n; i++)); do
      out="$out${ESC}[48;5;${SEG_BG[$i]}m${ESC}[38;5;${SEG_FG[$i]}m ${SEG_TX[$i]} "
      if [ $((i + 1)) -lt "$n" ]; then
        out="$out${ESC}[38;5;${SEG_BG[$i]}m${ESC}[48;5;${SEG_BG[$((i + 1))]}m$SEP"
      else
        out="$out${ESC}[0m${ESC}[38;5;${SEG_BG[$i]}m$SEP${ESC}[0m"
      fi
    done
    printf '%s\n' "$out"
  fi
  clear_segs
}
fit() {    # fit <line builder> [highest level, default 4]: ask for less detail until the line fits
  local d
  for ((d = 0; d <= ${2:-4}; d++)); do
    clear_segs; "$1" "$d"
    [ $((SEG_LEN + 4)) -le "$cols" ] && break
  done
  flush
}
human() {  # 222368 -> 222k   1234567 -> 1.2M
  local n=${1:-0}
  if [ "$n" -ge 1000000 ]; then printf '%d.%dM' $((n / 1000000)) $(((n % 1000000) / 100000))
  elif [ "$n" -ge 1000 ]; then printf '%dk' $((n / 1000))
  else printf '%d' "$n"; fi
}
span() {   # session length: 1h 12m / 8m / 45s
  local s=${1:-0}
  if [ "$s" -ge 3600 ]; then printf '%dh %dm' $((s / 3600)) $(((s % 3600) / 60))
  elif [ "$s" -ge 60 ]; then printf '%dm' $((s / 60))
  else printf '%ds' "$s"; fi
}
left() {   # countdown: 2h46 / 46m / <1m
  local s=${1:-0}
  if [ "$s" -ge 3600 ]; then printf '%dh%02d' $((s / 3600)) $(((s % 3600) / 60))
  elif [ "$s" -ge 60 ]; then printf '%dm' $((s / 60))
  else printf '<1m'; fi
}
if printf -v _probe '%(%H)T' 0 2>/dev/null; then   # bash 4.2+ formats time itself
  stamp() { printf "%($2)T" "$1"; }
else
  stamp() { date -r "$1" "+$2" 2>/dev/null; }
fi
clean() { printf '%s' "${1//[^A-Za-z0-9._@-]/_}"; }   # safe as a file name
wide_extra() {  # wide_extra <text>: sets WIDE to the columns the text takes beyond its character count.
                # A character of three or more bytes (emoji, symbols) counts as wide; a few narrow
                # symbols are counted as wide too, which only makes the fit a little cautious.
  local t=$1 n i c
  WIDE=0
  LC_ALL=C; n=${#t}; LC_ALL=en_US.UTF-8
  [ "$n" -eq "${#t}" ] && return 0   # as many bytes as characters: plain ASCII
  n=${#t}
  for ((i = 0; i < n; i++)); do
    c=${t:i:1}
    LC_ALL=C; [ "${#c}" -ge 3 ] && WIDE=$((WIDE + 1)); LC_ALL=en_US.UTF-8
  done
}

# ── session record ───────────────────────────────────────────────────────────
# One small file per session, for the account switcher. Line 1: surface id, cache expiry,
# time of this run, transcript path, separated by TABs. Line 2: "5h% 5h-reset week%
# week-reset" as this run received them ("-" for a missing percent, 0 for a missing reset).
# It goes through a temp file named ".tmp.<pid>": readers never take a name starting
# with "." for a session. A session id that cleans to nothing, to a name starting with "."
# or to one ending in ".stale" (the switcher's marks) gets no record.
sess_dir="$STATE_DIR/sess"
sid=${session_id:-}; sid=${sid//[^A-Za-z0-9._@-]/_}   # what clean() does, without a subshell
sess_ok=""; sess_reading=""; fresh=""
case "$sid" in ''|.*|*.stale) ;; *) sess_ok=1 ;; esac
if [ -n "$sess_ok" ]; then
  s5p=-; s5t=0; s7p=-; s7t=0
  isnum "${r5_pct:-}" && s5p=$r5_pct
  isnum "${r5_reset:-}" && s5t=$r5_reset
  isnum "${r7_pct:-}" && s7p=$r7_pct
  isnum "${r7_reset:-}" && s7t=$r7_reset
  sess_reading="$s5p $s5t $s7p $s7t"
  # A reading is fresh when it differs from the one this session had on its previous run (line 2
  # of its record, read before the record is rewritten): a reading only changes when the session
  # received a new response. No previous record, or no change: not fresh.
  s_prev=""
  [ -f "$sess_dir/$sid" ] && { read -r s_prev; read -r s_prev; } 2>/dev/null < "$sess_dir/$sid"
  [ -n "$s_prev" ] && [ "$s_prev" != "$sess_reading" ] && fresh=1
  s_surface=${CMUX_SURFACE_ID:-}; s_surface=${s_surface//[$'\t\r\n']/}
  s_path=${tpath:-}; s_path=${s_path//[$'\t\r\n']/}
  s_cache=0; isnum "${cache_exp:-}" && s_cache=$cache_exp
  [ -d "$sess_dir" ] || mkdir -p "$sess_dir" 2>/dev/null
  printf '%s\t%s\t%s\t%s\n%s\n' "$s_surface" "$s_cache" "$now" "$s_path" "$sess_reading" 2>/dev/null > "$sess_dir/.tmp.$$" &&
    mv -f "$sess_dir/.tmp.$$" "$sess_dir/$sid" 2>/dev/null
fi

# ── line 1: session ──────────────────────────────────────────────────────────
ctx_bg=22; ctx_tok=""
if isnum "${ctx_pct:-}"; then
  if [ "$ctx_pct" -ge 80 ]; then ctx_bg=52; elif [ "$ctx_pct" -ge 50 ]; then ctx_bg=94; fi
  isnum "${ctx_tokens:-}" && ctx_tok=" ($(human "$ctx_tokens"))"
else
  ctx_pct=0
fi
# cache: while it is warm the next message is cheap; once it is cold the whole
# conversation is read again, and "to re-read" says how much that is
cache_bg=240; cache_text=""; cache_more=""
if [ "${cache_seen:-}" = "true" ]; then
  if [ "${cache_warm:-}" = "true" ] && isnum "${cache_exp:-}" && [ "$cache_exp" -gt "$now" ]; then
    cache_text="🔥 cache $(left $((cache_exp - now)))"
    if [ $((cache_exp - now)) -lt 300 ]; then cache_bg=130; else cache_bg=23; fi
  else
    cache_text="🧊 cold"
    isnum "${cache_size:-}" || cache_size=${ctx_tokens:-}
    isnum "${cache_size:-}" && [ "$cache_size" -gt 0 ] && cache_more=" · $(human "$cache_size") to re-read"
  fi
fi
time_text=""; isnum "${dur_ms:-}" && time_text="⏱ $(span $((dur_ms / 1000)))"
style_text=""; [ -n "${style:-}" ] && [ "$style" != "default" ] && style_text="🎨 $style"

session_line() {   # less detail: 1 no session time, 2 no token count, 3 no re-read size, 4 no cache
  local t="🧠 $model"
  [ -n "${effort:-}" ] && t="$t · $effort"
  [ "${fast:-}" = "true" ] && t="$t ⚡"
  seg 24 "$t"
  if [ "$1" -lt 2 ]; then seg "$ctx_bg" "📊 ${ctx_pct}%$ctx_tok"; else seg "$ctx_bg" "📊 ${ctx_pct}%"; fi
  if [ -n "$cache_text" ] && [ "$1" -lt 4 ]; then
    if [ "$1" -lt 3 ]; then seg "$cache_bg" "$cache_text$cache_more"; else seg "$cache_bg" "$cache_text"; fi
  fi
  [ "$1" -lt 1 ] && seg 60 "$time_text"
  seg 54 "$style_text"
}
fit session_line

# ── line 2: accounts ─────────────────────────────────────────────────────────
# A session only knows the limits of the account that answered it, so each run
# merges its own reading into one small file per account: "5h% 5h-reset week%
# week-reset". Accounts other than the signed-in one are shown from those files
# and marked "~" (last seen, not live).
acct_dir="$STATE_DIR/acct"
me=$(awk '/"oauthAccount"/{f=1} f && /"emailAddress"/{gsub(/^[^:]*: *"|",?[ \t]*$/, ""); print; exit}' "$IDENTITY_FILE" 2>/dev/null)
me=$(clean "$me")

live5=""; live7=""   # this session's own reading, when it is still current
isnum "${r5_pct:-}" && isnum "${r5_reset:-}" && [ "$r5_reset" -gt "$now" ] && live5=1
isnum "${r7_pct:-}" && isnum "${r7_reset:-}" && [ "$r7_reset" -gt "$now" ] && live7=1

# Stale guard. After the switcher swaps the login it leaves sess/<id>.stale holding the
# reading this session had at that moment. While the session still reports exactly that, the
# numbers belong to the login that was swapped out: credit them to nobody. Once the reading
# differs, the session has spoken under the new login: drop the mark and go on as usual.
# A run with no live reading (no limits sent, or windows already over) says nothing about
# the login: it leaves the mark alone and credits nobody anyway.
if [ -n "$sess_ok" ] && [ -n "$live5$live7" ] && [ -f "$sess_dir/$sid.stale" ]; then
  stale=""; read -r stale < "$sess_dir/$sid.stale" || :
  if [ "$stale" = "$sess_reading" ]; then
    live5=""; live7=""
  else
    rm -f "$sess_dir/$sid.stale" 2>/dev/null   # the one new process, once per swap and session
  fi
fi

# fits <file>: can this session's reading belong to the account in <file>?
# An account has one 5-hour and one weekly window at a time, so while a window on
# record is still running, a reading with another reset time is another account's.
# 0 = yes, 1 = no, 2 = nothing on record to compare with
fits() {
  local p5 t5 p7 t7
  [ -f "$1" ] || return 2
  read -r p5 t5 p7 t7 < "$1"
  if [ -n "$live7" ] && isnum "${t7:-}" && [ "$t7" -gt "$now" ]; then
    [ "$t7" = "$r7_reset" ]; return
  fi
  if [ -n "$live5" ] && isnum "${t5:-}" && [ "$t5" -gt "$now" ]; then
    [ "$t5" = "$r5_reset" ]; return
  fi
  return 2
}

# Whose reading is it? Usually the signed-in account's, but a session that has
# not spoken since an account change still carries the previous account's numbers.
owner=""
if [ -n "$me" ] && [ -n "$live5$live7" ]; then
  fits "$acct_dir/$me"; verdict=$?
  if [ "$verdict" -eq 0 ]; then
    owner=$me
  else
    for f in "$acct_dir"/*; do
      [ -f "$f" ] && [ "${f##*/}" != "$me" ] || continue
      if fits "$f"; then owner=${f##*/}; break; fi
    done
    # nobody on record matches: it is mine unless my own record says otherwise
    [ -z "$owner" ] && [ "$verdict" -eq 2 ] && owner=$me
  fi
fi
if [ -n "$owner" ]; then
  [ -d "$acct_dir" ] || mkdir -p "$acct_dir" 2>/dev/null
  o5p=0; o5t=0; o7p=0; o7t=0
  [ -f "$acct_dir/$owner" ] && read -r o5p o5t o7p o7t < "$acct_dir/$owner"
  isnum "$o5p" || o5p=0; isnum "$o5t" || o5t=0; isnum "$o7p" || o7p=0; isnum "$o7t" || o7t=0
  n5p=$o5p; n5t=$o5t; n7p=$o7p; n7t=$o7t
  # another window replaces the one on record; inside one window usage only grows, unless the
  # reading is fresh (the session got a new response): then it is the newest information there
  # is, and replaces the record even when lower (an account's allowance can change)
  if [ -n "$live5" ]; then
    if [ "$r5_reset" != "$o5t" ]; then n5p=$r5_pct; n5t=$r5_reset
    elif [ -n "$fresh" ] || [ "$r5_pct" -gt "$o5p" ]; then n5p=$r5_pct; fi
  fi
  if [ -n "$live7" ]; then
    if [ "$r7_reset" != "$o7t" ]; then n7p=$r7_pct; n7t=$r7_reset
    elif [ -n "$fresh" ] || [ "$r7_pct" -gt "$o7p" ]; then n7p=$r7_pct; fi
  fi
  if [ "$n5p $n5t $n7p $n7t" != "$o5p $o5t $o7p $o7t" ]; then
    printf '%s %s %s %s\n' "$n5p" "$n5t" "$n7p" "$n7t" 2>/dev/null > "$acct_dir/.tmp.$$" &&
      mv -f "$acct_dir/.tmp.$$" "$acct_dir/$owner" 2>/dev/null
  fi
fi

# order: the accounts file first (email|short name|plan|marks), then any other account seen.
# The marks are optional and shown after the account's numbers. A line "@|note" is not an
# account: its text is shown as a last grey segment (the last such line in the file wins).
N=0; note=""; note_w=0
add_account() {  # add_account <id> [short name] [plan] [marks]
  local i
  for ((i = 0; i < N; i++)); do [ "${A_ID[$i]}" = "$1" ] && return 0; done
  A_ID[$N]=$1; A_NAME[$N]=${2:-${1%%@*}}; A_PLAN[$N]=${3:-}; A_MARKS[$N]=${4:-}; A_MARKW[$N]=0
  if [ -n "${4:-}" ]; then wide_extra "$4"; A_MARKW[$N]=$WIDE; fi
  N=$((N + 1))
}
if [ -f "$ACCOUNTS_CONF" ]; then
  while IFS='|' read -r c_email c_name c_plan c_marks || [ -n "$c_email" ]; do
    case "$c_email" in
      ''|'#'*) continue ;;
      '@') note=$c_name; continue ;;
    esac
    add_account "$(clean "$c_email")" "$c_name" "$c_plan" "$c_marks"
  done < "$ACCOUNTS_CONF"
fi
if [ -n "$note" ]; then wide_extra "$note"; note_w=$WIDE; fi
for f in "$acct_dir"/*; do [ -f "$f" ] && add_account "${f##*/}"; done
[ -n "$me" ] && add_account "$me"
[ "$N" -eq 0 ] && [ -n "$live5$live7" ] && { me="account"; owner=$me; add_account "$me"; }

for ((i = 0; i < N; i++)); do
  a=${A_ID[$i]}
  p5=""; t5=0; p7=""; t7=0
  [ -f "$acct_dir/$a" ] && read -r p5 t5 p7 t7 < "$acct_dir/$a"
  if [ "$a" = "$owner" ] && [ ! -f "$acct_dir/$a" ]; then   # the store could not be written
    [ -n "$live5" ] && { p5=$r5_pct; t5=$r5_reset; }
    [ -n "$live7" ] && { p7=$r7_pct; t7=$r7_reset; }
  fi
  isnum "$t5" || t5=0; isnum "$t7" || t7=0
  # a window whose reset time has passed is empty again
  isnum "$p5" && [ "$t5" -le "$now" ] && { p5=0; t5=0; }
  isnum "$p7" && [ "$t7" -le "$now" ] && { p7=0; t7=0; }
  A_P5[$i]=$p5; A_P7[$i]=$p7
  A_R5[$i]=""; A_R7[$i]=""; A_BACK[$i]=""
  if isnum "$p7" && [ "$p7" -ge 100 ]; then A_BACK[$i]="week limit · back $(stamp "$t7" '%a %H:%M')"
  elif isnum "$p5" && [ "$p5" -ge 100 ]; then A_BACK[$i]="5h limit · back $(stamp "$t5" '%H:%M')"
  else
    [ "$t5" -gt "$now" ] && A_R5[$i]=" ↻$(left $((t5 - now)))"
    if [ "$t7" -gt "$now" ]; then
      if [ $((t7 - now)) -lt 86400 ]; then A_R7[$i]=" ↻$(stamp "$t7" '%H:%M')"; else A_R7[$i]=" ↻$(stamp "$t7" '%a')"; fi
    fi
  fi
done

accounts_line() {  # less detail: 1 no note, 2 no reset times for the others, 3 none at all,
                   # 4 no week for the others, 5 only the signed-in account (marks always stay)
  local level=$1 detail i a num label mark body worst resets week active bg fg text
  detail=$((level > 0 ? level - 1 : 0))
  for ((i = 0; i < N; i++)); do
    a=${A_ID[$i]}
    active=""; [ "$a" = "$me" ] && active=1
    [ -z "$active" ] && [ "$detail" -ge 4 ] && continue
    case $((i + 1)) in 1) num="①" ;; 2) num="②" ;; 3) num="③" ;; 4) num="④" ;; 5) num="⑤" ;; *) num="$((i + 1))" ;; esac
    label="$num ${A_NAME[$i]}"
    [ -n "${A_PLAN[$i]}" ] && label="$label ${A_PLAN[$i]}"
    if [ -n "$active" ]; then label="▶ $label"; mark=""; else mark="~"; fi
    resets=1; week=1
    [ "$detail" -ge 2 ] && resets=""
    [ -z "$active" ] && [ "$detail" -ge 1 ] && resets=""
    [ -z "$active" ] && [ "$detail" -ge 3 ] && week=""
    worst=0; body=""
    if ! isnum "${A_P5[$i]}" && ! isnum "${A_P7[$i]}"; then
      body="no data yet"
    elif [ -n "${A_BACK[$i]}" ]; then
      worst=2; body="⛔ ${A_BACK[$i]}"
      [ -n "$week" ] && isnum "${A_P7[$i]}" && [ "${A_P7[$i]}" -lt 100 ] && body="$body · wk ${mark}${A_P7[$i]}%"
    else
      if isnum "${A_P5[$i]}"; then
        body="5h ${mark}${A_P5[$i]}%"
        [ -n "$resets" ] && body="$body${A_R5[$i]}"
        [ "${A_P5[$i]}" -ge 80 ] && worst=1
      fi
      if [ -n "$week" ] && isnum "${A_P7[$i]}"; then
        [ -n "$body" ] && body="$body · "
        body="${body}wk ${mark}${A_P7[$i]}%"
        [ -n "$resets" ] && body="$body${A_R7[$i]}"
        [ "${A_P7[$i]}" -ge 80 ] && worst=1
      fi
    fi
    if [ -n "$active" ]; then
      fg=255; case $worst in 2) bg=124 ;; 1) bg=136 ;; *) bg=30 ;; esac
    else
      fg=250; case $worst in 2) bg=52 ;; *) bg=238 ;; esac
    fi
    text="$label · $body"
    [ -n "${A_MARKS[$i]}" ] && text="$text · ${A_MARKS[$i]}"
    seg "$bg" "$text" "$fg" "${A_MARKW[$i]}"
  done
  [ "$level" -lt 1 ] && seg 236 "$note" 250 "$note_w"
}
fit accounts_line 5

# ── line 3: place ────────────────────────────────────────────────────────────
git_text=""; git_bg=28
if [ -n "${cwd:-}" ] && [ -d "$cwd" ]; then
  gs=$(git --no-optional-locks -C "$cwd" status --porcelain=v2 --branch -uno 2>/dev/null)
  if [ -n "$gs" ]; then
    branch=""; ahead=0; behind=0; dirty=""
    while IFS= read -r line; do
      case "$line" in
        "# branch.head "*) branch=${line#\# branch.head } ;;
        "# branch.ab "*) ab=${line#\# branch.ab }; ahead=${ab%% *}; ahead=${ahead#+}; behind=${ab##* }; behind=${behind#-} ;;
        "#"*) ;;
        ?*) dirty="*" ;;
      esac
    done <<EOF
$gs
EOF
    if [ -n "$branch" ]; then
      git_text="⎇ $branch$dirty"
      isnum "$ahead" && [ "$ahead" -gt 0 ] && git_text="$git_text ↑$ahead"
      isnum "$behind" && [ "$behind" -gt 0 ] && git_text="$git_text ↓$behind"
      [ -n "$dirty" ] && git_bg=124
    fi
  fi
fi
dir_long=""; dir_short=""
if [ -n "${cwd:-}" ]; then
  case "$cwd" in "$HOME"*) dir_long="~${cwd#"$HOME"}" ;; *) dir_long=$cwd ;; esac
  dir_short="…/${cwd##*/}"
  [ "${#dir_short}" -ge "${#dir_long}" ] && dir_short=$dir_long
fi

place_line() {     # less detail: 1 short folder, 2 short session name, 3 no session name
  local name=${sname:-}
  if [ -n "$name" ] && [ "$1" -lt 3 ]; then
    if [ "$1" -ge 2 ]; then
      [ "${#name}" -gt 16 ] && name="${name:0:15}…"
    else
      [ "${#name}" -gt 40 ] && name="${name:0:39}…"
    fi
    seg 53 "🏷 $name"
  fi
  seg "$git_bg" "$git_text"
  if [ "$1" -lt 1 ]; then seg 236 "${dir_long:+📁 $dir_long}"; else seg 236 "${dir_short:+📁 $dir_short}"; fi
}
fit place_line
exit 0
