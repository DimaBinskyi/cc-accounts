"""The switching rules: one pure function, `decide(snapshot)`, that says whether to stay on the
signed-in account, switch to another one, or wait. It reads no file and no clock: the watcher builds
the `Snapshot` every few seconds and carries out the `Action`.

Words used below:
    out         `out_until > now`, or the 5-hour or the week window is at 100 %
    candidate   an account that is not the active one, is `eligible` and is not out
    below       under both thresholds (`p5 < th5` and `p7 < th7`): room to work
    paced       at least `PACING_SECONDS` since the last automatic switch

`Snapshot.accounts` is in priority order, first = most preferred; "first" and "ties" below refer to it.

Rules, first match wins (`stay` and `wait` carry no target; `continue_panes` is set only when the switch
leaves an account that is at a wall, i.e. out or stalled, for one with room: rule 4, and rule 3 then):
    1  a lock is set                        stay ("locked-can-spend" if the active account can spend)
    2  automatic switching is off           stay ("auto-off-can-spend" if it can spend)
    3  the active account can spend money   switch to the first below candidate, else the candidate with
                                            the lowest p5, else the eligible other account that is back
                                            soonest; `pause_active="paid-usage"` either way; no pacing;
                                            the switch continues the panes if the active account is out
                                            or stalled and the target is a candidate (not the fallback)
    4  the active account is out or stalled switch (wall) to the first below candidate, else the candidate
                                            with the lowest p5; none: wait. Ignores pacing.
    5  the active account is at or above   switch (early-5h / early-week) to the first below candidate if
       a threshold                          paced, otherwise stay
    6  a candidate before the active one    switch (back-when-free) to the first such one, unless
       is below                             `hold_back`, `any_warm_cache` or not paced
    7  otherwise                            stay
An active account that is not in `accounts` (or no accounts at all) stays with reason "unknown-active".
"""
from dataclasses import dataclass
from typing import List, Optional

PACING_SECONDS = 600
OUT_PERCENT = 100


@dataclass
class AccountView:
    name: str
    eligible: bool
    out_until: int      # epoch seconds until which the account is out; 0 = not waiting
    p5: int             # 5-hour window, percent used; unknown arrives as 0
    p7: int             # week window


@dataclass
class Snapshot:
    now: int
    accounts: List[AccountView]   # priority order, first = most preferred
    active: str                   # name of the signed-in account
    auto: bool = True
    lock: Optional[str] = None
    hold_back: bool = False
    last_auto_switch_at: int = 0
    active_stalled: bool = False
    active_can_spend: bool = False
    any_warm_cache: bool = False
    th5: int = 95
    th7: int = 98


@dataclass
class Action:
    kind: str                     # "stay" | "switch" | "wait"
    target: Optional[str] = None
    reason: str = ""
    continue_panes: bool = False
    pause_active: str = ""


def _is_out(a: AccountView, now: int) -> bool:
    return a.out_until > now or a.p5 >= OUT_PERCENT or a.p7 >= OUT_PERCENT


def _is_candidate(a: AccountView, now: int) -> bool:
    """For an account other than the active one."""
    return a.eligible and not _is_out(a, now)


def _is_below(a: AccountView, th5: int, th7: int) -> bool:
    return a.p5 < th5 and a.p7 < th7


def _first_below(candidates: List[AccountView], th5: int, th7: int) -> Optional[AccountView]:
    for a in candidates:
        if _is_below(a, th5, th7):
            return a
    return None


def _pick(candidates: List[AccountView], th5: int, th7: int) -> Optional[AccountView]:
    """The first below candidate, else the one with the lowest p5 (`min` keeps the first of a tie)."""
    first = _first_below(candidates, th5, th7)
    if first is not None:
        return first
    return min(candidates, key=lambda a: a.p5) if candidates else None


def decide(s: Snapshot) -> Action:
    names = [a.name for a in s.accounts]
    if s.active not in names:
        return Action("stay", reason="unknown-active")
    active_index = names.index(s.active)
    active = s.accounts[active_index]

    # A lock and "auto off" are the owner's explicit choice: stay, and pause nothing (the account stays
    # signed in, so pausing would not stop it spending). The `-can-spend` reasons carry the signal out.
    if s.lock is not None:
        return Action("stay", reason="locked-can-spend" if s.active_can_spend else "locked")
    if not s.auto:
        return Action("stay", reason="auto-off-can-spend" if s.active_can_spend else "auto-off")

    others = [a for a in s.accounts if a.name != s.active]
    candidates = [a for a in others if _is_candidate(a, s.now)]
    earlier = [a for a in s.accounts[:active_index] if _is_candidate(a, s.now)]
    paced = s.now - s.last_auto_switch_at >= PACING_SECONDS
    at_wall = _is_out(active, s.now) or s.active_stalled

    if s.active_can_spend:
        target = _pick(candidates, s.th5, s.th7)
        if target is None:
            # Every other eligible account is out: take the one that is back soonest (`min` keeps priority order).
            eligible_others = [a for a in others if a.eligible]
            if eligible_others:
                target = min(eligible_others, key=lambda a: a.out_until)
        if target is None:
            return Action("stay", reason="no-target", pause_active="paid-usage")
        # Panes are continued only when they were stalled and the target has room to run them.
        return Action("switch", target=target.name, reason="paid-usage", pause_active="paid-usage",
                      continue_panes=at_wall and _is_candidate(target, s.now))

    if at_wall:
        target = _pick(candidates, s.th5, s.th7)
        if target is None:
            return Action("wait", reason="no-candidate")
        return Action("switch", target=target.name, reason="wall", continue_panes=True)

    if active.p5 >= s.th5 or active.p7 >= s.th7:
        target = _first_below(candidates, s.th5, s.th7)
        if target is None:
            return Action("stay", reason="no-room")
        if not paced:
            return Action("stay", reason="paced")
        return Action("switch", target=target.name, reason="early-5h" if active.p5 >= s.th5 else "early-week")

    target = _first_below(earlier, s.th5, s.th7)
    if target is not None:
        if s.hold_back:
            return Action("stay", reason="hold-back")
        if s.any_warm_cache:
            return Action("stay", reason="warm-cache")
        if not paced:
            return Action("stay", reason="paced")
        return Action("switch", target=target.name, reason="back-when-free")

    return Action("stay", reason="steady")
