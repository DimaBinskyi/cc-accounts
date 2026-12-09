import copy
import unittest

from ccaccounts.rules import AccountView, Snapshot, decide

NOW = 100000


def acct(name, p5, p7, eligible=True, out_until=0):
    return AccountView(name=name, eligible=eligible, out_until=out_until, p5=p5, p7=p7)


def snap(active, accounts=None, **extra):
    """Two accounts, `kz` then `pers`, unless `accounts` says otherwise."""
    if accounts is None:
        accounts = [acct("kz", 45, 8), acct("pers", 62, 13)]
    return Snapshot(now=NOW, accounts=accounts, active=active, **extra)


class TableTests(unittest.TestCase):
    """One test per row of the table in the task brief."""

    def test_normal_stays(self):
        a = decide(snap("kz", [acct("kz", 45, 8), acct("pers", 62, 13)]))
        self.assertEqual(a.kind, "stay")

    def test_early_5h(self):
        a = decide(snap("kz", [acct("kz", 95, 8), acct("pers", 62, 13)]))
        self.assertEqual((a.kind, a.target, a.reason), ("switch", "pers", "early-5h"))

    def test_early_week(self):
        a = decide(snap("kz", [acct("kz", 50, 98), acct("pers", 62, 13)]))
        self.assertEqual((a.kind, a.target, a.reason), ("switch", "pers", "early-week"))

    def test_reserve_never_triggers(self):
        a = decide(snap("pers", [acct("kz", 96, 8), acct("pers", 95, 13)]))
        self.assertEqual(a.kind, "stay")

    def test_early_move_is_paced(self):
        a = decide(snap("kz", [acct("kz", 95, 8), acct("pers", 62, 13)], last_auto_switch_at=99500))
        self.assertEqual(a.kind, "stay")

    def test_wall_switches_and_continues(self):
        a = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 62, 13)], active_stalled=True))
        self.assertEqual((a.kind, a.target, a.reason), ("switch", "pers", "wall"))
        self.assertTrue(a.continue_panes)

    def test_wall_ignores_pacing(self):
        a = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 62, 13)],
                        active_stalled=True, last_auto_switch_at=99990))
        self.assertEqual((a.kind, a.target, a.reason), ("switch", "pers", "wall"))

    def test_stall_below_threshold_is_a_wall(self):
        a = decide(snap("kz", [acct("kz", 80, 8), acct("pers", 62, 13)], active_stalled=True))
        self.assertEqual((a.kind, a.target, a.reason), ("switch", "pers", "wall"))

    def test_wall_prefers_most_room(self):
        a = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 97, 13), acct("x", 96, 5)],
                        active_stalled=True))
        self.assertEqual((a.kind, a.target, a.reason), ("switch", "x", "wall"))

    def test_all_out_waits(self):
        a = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 100, 13)], active_stalled=True))
        self.assertEqual(a.kind, "wait")

    def test_out_until_blocks_target(self):
        a = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 10, 13, out_until=100600)],
                        active_stalled=True))
        self.assertEqual(a.kind, "wait")

    def test_back_when_free(self):
        a = decide(snap("pers", [acct("kz", 5, 8), acct("pers", 62, 13)]))
        self.assertEqual((a.kind, a.target, a.reason), ("switch", "kz", "back-when-free"))

    def test_back_blocked_by_warm_cache(self):
        a = decide(snap("pers", [acct("kz", 5, 8), acct("pers", 62, 13)], any_warm_cache=True))
        self.assertEqual(a.kind, "stay")

    def test_back_blocked_by_hold(self):
        a = decide(snap("pers", [acct("kz", 5, 8), acct("pers", 62, 13)], hold_back=True))
        self.assertEqual(a.kind, "stay")

    def test_back_blocked_when_out(self):
        a = decide(snap("pers", [acct("kz", 5, 8, out_until=100600), acct("pers", 62, 13)]))
        self.assertEqual(a.kind, "stay")

    def test_lock_stays_at_wall(self):
        a = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 62, 13)],
                        lock="kz", active_stalled=True))
        self.assertEqual(a.kind, "stay")

    def test_auto_off_stays(self):
        a = decide(snap("kz", [acct("kz", 99, 8), acct("pers", 62, 13)], auto=False))
        self.assertEqual(a.kind, "stay")

    def test_paid_usage_moves_and_pauses(self):
        a = decide(snap("kz", [acct("kz", 40, 8), acct("pers", 62, 13)], active_can_spend=True))
        self.assertEqual((a.kind, a.target, a.reason), ("switch", "pers", "paid-usage"))
        self.assertEqual(a.pause_active, "paid-usage")
        self.assertFalse(a.continue_panes)

    def test_paid_usage_no_target(self):
        a = decide(snap("kz", [acct("kz", 40, 8), acct("pers", 62, 13, eligible=False)],
                        active_can_spend=True))
        self.assertEqual(a.kind, "stay")
        self.assertEqual(a.pause_active, "paid-usage")

    def test_ineligible_is_never_a_target(self):
        a = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 10, 13, eligible=False)],
                        active_stalled=True))
        self.assertEqual(a.kind, "wait")


class ShapeTests(unittest.TestCase):
    """What an Action carries besides its kind and target."""

    def test_stay_and_wait_carry_no_target_and_no_continue(self):
        for s, kind in [
            (snap("kz"), "stay"),
            (snap("kz", [acct("kz", 100, 8), acct("pers", 100, 13)], active_stalled=True), "wait"),
        ]:
            a = decide(s)
            self.assertEqual(a.kind, kind)
            self.assertIsNone(a.target)
            self.assertFalse(a.continue_panes)
            self.assertEqual(a.pause_active, "")

    def test_panes_continue_only_when_the_switch_leaves_an_account_at_a_wall(self):
        early = decide(snap("kz", [acct("kz", 95, 8), acct("pers", 62, 13)]))
        back = decide(snap("pers", [acct("kz", 5, 8), acct("pers", 62, 13)]))
        paid = decide(snap("kz", active_can_spend=True))
        wall = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 62, 13)], active_stalled=True))
        self.assertEqual([x.continue_panes for x in (early, back, paid, wall)],
                         [False, False, False, True])

    def test_stay_reasons(self):
        self.assertEqual(decide(snap("kz", lock="kz")).reason, "locked")
        self.assertEqual(decide(snap("kz", auto=False)).reason, "auto-off")
        self.assertEqual(decide(snap("kz", lock="kz", active_can_spend=True)).reason, "locked-can-spend")
        self.assertEqual(decide(snap("kz", auto=False, active_can_spend=True)).reason, "auto-off-can-spend")
        paced = decide(snap("kz", [acct("kz", 95, 8), acct("pers", 62, 13)], last_auto_switch_at=99500))
        self.assertEqual(paced.reason, "paced")

    def test_decide_does_not_change_the_snapshot(self):
        s = snap("kz", [acct("kz", 100, 8), acct("pers", 97, 13), acct("x", 96, 5)], active_stalled=True)
        before = copy.deepcopy(s)
        decide(s)
        self.assertEqual(s, before)


class UnknownActiveTests(unittest.TestCase):
    def test_active_not_in_accounts(self):
        a = decide(snap("nobody"))
        self.assertEqual((a.kind, a.reason, a.target), ("stay", "unknown-active", None))

    def test_active_not_in_accounts_even_at_a_wall(self):
        a = decide(snap("nobody", [acct("kz", 100, 8), acct("pers", 10, 13)], active_stalled=True,
                        active_can_spend=True))
        self.assertEqual((a.kind, a.reason, a.pause_active), ("stay", "unknown-active", ""))

    def test_no_accounts(self):
        a = decide(snap("kz", []))
        self.assertEqual((a.kind, a.reason), ("stay", "unknown-active"))

    def test_empty_active_name(self):
        a = decide(snap("", [acct("kz", 45, 8)]))
        self.assertEqual((a.kind, a.reason), ("stay", "unknown-active"))


class LockAndAutoTests(unittest.TestCase):
    def test_lock_beats_paid_usage(self):
        # Stays and pauses nothing, but the reason tells the watcher that money may be spent.
        a = decide(snap("kz", lock="kz", active_can_spend=True))
        self.assertEqual((a.kind, a.target, a.pause_active, a.continue_panes), ("stay", None, "", False))
        self.assertEqual(a.reason, "locked-can-spend")

    def test_lock_without_paid_usage_has_the_plain_reason(self):
        a = decide(snap("kz", lock="kz"))
        self.assertEqual((a.kind, a.pause_active, a.reason), ("stay", "", "locked"))

    def test_auto_off_beats_paid_usage(self):
        a = decide(snap("kz", auto=False, active_can_spend=True))
        self.assertEqual((a.kind, a.target, a.pause_active, a.continue_panes), ("stay", None, "", False))
        self.assertEqual(a.reason, "auto-off-can-spend")

    def test_auto_off_without_paid_usage_has_the_plain_reason(self):
        a = decide(snap("kz", auto=False))
        self.assertEqual((a.kind, a.pause_active, a.reason), ("stay", "", "auto-off"))

    def test_lock_is_reported_before_auto_off_when_both_apply(self):
        a = decide(snap("kz", lock="kz", auto=False, active_can_spend=True))
        self.assertEqual(a.reason, "locked-can-spend")
        a = decide(snap("kz", lock="kz", auto=False))
        self.assertEqual(a.reason, "locked")

    def test_lock_and_auto_off_stay_even_at_a_wall_that_can_spend(self):
        accounts = [acct("kz", 100, 8), acct("pers", 62, 13)]
        for extra in ({"lock": "kz"}, {"auto": False}):
            a = decide(snap("kz", accounts, active_stalled=True, active_can_spend=True, **extra))
            self.assertEqual((a.kind, a.target, a.pause_active, a.continue_panes), ("stay", None, "", False))

    def test_an_empty_lock_still_counts_as_set(self):
        # `lock` is Optional[str]; only None means "no lock". An empty name is a lock we cannot read: stay.
        a = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 62, 13)], lock="", active_stalled=True))
        self.assertEqual((a.kind, a.reason), ("stay", "locked"))


class PaidUsageTests(unittest.TestCase):
    def test_first_below_candidate_wins_over_lower_p5(self):
        a = decide(snap("kz", [acct("kz", 40, 8), acct("pers", 90, 13), acct("x", 10, 5)],
                        active_can_spend=True))
        self.assertEqual(a.target, "pers")

    def test_lowest_p5_when_no_candidate_is_below(self):
        a = decide(snap("kz", [acct("kz", 40, 8), acct("pers", 97, 13), acct("x", 96, 5)],
                        active_can_spend=True))
        self.assertEqual((a.kind, a.target), ("switch", "x"))

    def test_lowest_p5_tie_goes_to_priority_order(self):
        a = decide(snap("kz", [acct("kz", 40, 8), acct("pers", 97, 13), acct("x", 97, 5)],
                        active_can_spend=True))
        self.assertEqual(a.target, "pers")

    def test_last_fallback_is_the_earliest_out_until(self):
        a = decide(snap("kz", [acct("kz", 40, 8),
                               acct("pers", 10, 13, out_until=100600),
                               acct("x", 10, 5, out_until=100300)],
                        active_can_spend=True))
        self.assertEqual((a.kind, a.target, a.reason, a.pause_active),
                         ("switch", "x", "paid-usage", "paid-usage"))

    def test_last_fallback_tie_goes_to_priority_order(self):
        a = decide(snap("kz", [acct("kz", 40, 8),
                               acct("pers", 10, 13, out_until=100600),
                               acct("x", 10, 5, out_until=100600)],
                        active_can_spend=True))
        self.assertEqual(a.target, "pers")

    def test_last_fallback_out_by_percent_has_out_until_zero_and_sorts_first(self):
        a = decide(snap("kz", [acct("kz", 40, 8),
                               acct("pers", 10, 13, out_until=100300),
                               acct("x", 100, 5)],
                        active_can_spend=True))
        self.assertEqual(a.target, "x")

    def test_last_fallback_skips_ineligible(self):
        a = decide(snap("kz", [acct("kz", 40, 8),
                               acct("pers", 10, 13, eligible=False, out_until=100100),
                               acct("x", 10, 5, out_until=100600)],
                        active_can_spend=True))
        self.assertEqual(a.target, "x")

    def test_last_fallback_never_picks_the_active_account(self):
        a = decide(snap("kz", [acct("kz", 100, 8, out_until=0), acct("pers", 10, 13, eligible=False)],
                        active_can_spend=True))
        self.assertEqual((a.kind, a.target, a.pause_active), ("stay", None, "paid-usage"))

    def test_paid_usage_ignores_pacing(self):
        a = decide(snap("kz", active_can_spend=True, last_auto_switch_at=99990))
        self.assertEqual((a.kind, a.target), ("switch", "pers"))

    def test_paid_usage_beats_the_wall_rule(self):
        a = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 62, 13)],
                        active_stalled=True, active_can_spend=True))
        self.assertEqual((a.kind, a.target, a.reason, a.pause_active),
                         ("switch", "pers", "paid-usage", "paid-usage"))

    def test_paid_usage_at_a_stall_continues_the_panes(self):
        a = decide(snap("kz", [acct("kz", 40, 8), acct("pers", 62, 13)],
                        active_stalled=True, active_can_spend=True))
        self.assertEqual((a.kind, a.target, a.reason, a.pause_active, a.continue_panes),
                         ("switch", "pers", "paid-usage", "paid-usage", True))

    def test_paid_usage_with_the_active_out_by_percent_continues_the_panes(self):
        for kz in (acct("kz", 100, 8), acct("kz", 40, 100)):
            a = decide(snap("kz", [kz, acct("pers", 62, 13)], active_can_spend=True))
            self.assertEqual((a.kind, a.target, a.reason, a.pause_active, a.continue_panes),
                             ("switch", "pers", "paid-usage", "paid-usage", True))

    def test_paid_usage_with_the_active_out_until_continues_the_panes(self):
        a = decide(snap("kz", [acct("kz", 40, 8, out_until=100600), acct("pers", 62, 13)],
                        active_can_spend=True))
        self.assertEqual((a.kind, a.continue_panes), ("switch", True))

    def test_paid_usage_below_the_wall_does_not_continue_the_panes(self):
        # Over the early-move threshold is not a wall: nothing is stalled, nothing to continue.
        a = decide(snap("kz", [acct("kz", 96, 8), acct("pers", 62, 13)], active_can_spend=True))
        self.assertEqual((a.kind, a.continue_panes), ("switch", False))

    def test_paid_usage_at_a_wall_to_a_candidate_that_is_not_below_continues_the_panes(self):
        a = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 97, 13)],
                        active_stalled=True, active_can_spend=True))
        self.assertEqual((a.kind, a.target, a.continue_panes), ("switch", "pers", True))

    def test_paid_usage_last_fallback_at_a_wall_does_not_continue_the_panes(self):
        # The fallback target is out itself: leave the account that spends, but type nothing into the panes.
        for pers in (acct("pers", 10, 13, out_until=100600), acct("pers", 100, 13), acct("pers", 10, 100)):
            a = decide(snap("kz", [acct("kz", 100, 8), pers], active_stalled=True, active_can_spend=True))
            self.assertEqual((a.kind, a.target, a.reason, a.pause_active, a.continue_panes),
                             ("switch", "pers", "paid-usage", "paid-usage", False))

    def test_no_flip_back_once_the_departed_account_is_paused(self):
        # kz -> pers happened and the watcher paused kz (ineligible). pers can spend too, but there is
        # no other eligible account to go to: stay and keep the pause signal. Without that pause
        # two out accounts that both can spend would swap logins every tick.
        a = decide(snap("pers", [acct("kz", 100, 8, eligible=False), acct("pers", 100, 13)],
                        active_stalled=True, active_can_spend=True))
        self.assertEqual((a.kind, a.target, a.pause_active, a.continue_panes),
                         ("stay", None, "paid-usage", False))

    def test_paid_usage_without_a_target_at_a_wall_stays_and_does_not_continue(self):
        a = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 10, 13, eligible=False)],
                        active_stalled=True, active_can_spend=True))
        self.assertEqual((a.kind, a.target, a.pause_active, a.continue_panes),
                         ("stay", None, "paid-usage", False))


class WallTests(unittest.TestCase):
    def test_first_below_candidate_wins_over_lower_p5(self):
        a = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 90, 13), acct("x", 10, 5)],
                        active_stalled=True))
        self.assertEqual(a.target, "pers")

    def test_tie_on_p5_goes_to_priority_order(self):
        a = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 97, 13), acct("x", 97, 5)],
                        active_stalled=True))
        self.assertEqual((a.kind, a.target), ("switch", "pers"))

    def test_a_candidate_at_the_week_threshold_is_not_below(self):
        a = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 10, 98), acct("x", 50, 5)],
                        active_stalled=True))
        self.assertEqual(a.target, "x")

    def test_active_out_until_without_stall_is_a_wall(self):
        a = decide(snap("kz", [acct("kz", 40, 8, out_until=100600), acct("pers", 62, 13)]))
        self.assertEqual((a.kind, a.target, a.reason, a.continue_panes), ("switch", "pers", "wall", True))

    def test_active_at_100_percent_without_stall_is_a_wall(self):
        a = decide(snap("kz", [acct("kz", 40, 100), acct("pers", 62, 13)]))
        self.assertEqual((a.kind, a.target, a.reason), ("switch", "pers", "wall"))

    def test_out_until_equal_to_now_is_not_out(self):
        # out = `out_until > now`: an account whose wait ends this very second is available.
        a = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 10, 13, out_until=NOW)],
                        active_stalled=True))
        self.assertEqual((a.kind, a.target), ("switch", "pers"))

    def test_a_candidate_at_100_percent_is_out_even_on_the_week(self):
        a = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 10, 100)], active_stalled=True))
        self.assertEqual(a.kind, "wait")

    def test_wait_reason_is_given(self):
        a = decide(snap("kz", [acct("kz", 100, 8), acct("pers", 100, 13)], active_stalled=True))
        self.assertEqual(a.reason, "no-candidate")


class EarlyMoveTests(unittest.TestCase):
    def test_both_thresholds_reached_reports_the_5h_reason(self):
        a = decide(snap("kz", [acct("kz", 95, 98), acct("pers", 62, 13)]))
        self.assertEqual((a.kind, a.target, a.reason), ("switch", "pers", "early-5h"))

    def test_just_below_both_thresholds_stays(self):
        a = decide(snap("kz", [acct("kz", 94, 97), acct("pers", 62, 13)]))
        self.assertEqual(a.kind, "stay")

    def test_pacing_boundary_is_inclusive(self):
        s = [acct("kz", 95, 8), acct("pers", 62, 13)]
        self.assertEqual(decide(snap("kz", s, last_auto_switch_at=99400)).kind, "switch")
        self.assertEqual(decide(snap("kz", s, last_auto_switch_at=99401)).kind, "stay")

    def test_no_below_candidate_stays(self):
        a = decide(snap("kz", [acct("kz", 95, 8), acct("pers", 96, 13)]))
        self.assertEqual((a.kind, a.reason), ("stay", "no-room"))

    def test_picks_the_first_below_candidate(self):
        a = decide(snap("kz", [acct("kz", 95, 8), acct("pers", 97, 13), acct("x", 50, 5), acct("y", 10, 1)]))
        self.assertEqual(a.target, "x")

    def test_skips_a_candidate_at_the_week_threshold(self):
        a = decide(snap("kz", [acct("kz", 95, 8), acct("pers", 10, 98), acct("x", 50, 5)]))
        self.assertEqual(a.target, "x")

    def test_ignores_hold_back_and_warm_cache(self):
        # They only hold the way back (rule 6); the move away from a nearly spent account is not held.
        a = decide(snap("kz", [acct("kz", 95, 8), acct("pers", 62, 13)], hold_back=True, any_warm_cache=True))
        self.assertEqual((a.kind, a.target), ("switch", "pers"))


class BackWhenFreeTests(unittest.TestCase):
    def test_picks_the_first_earlier_candidate_that_is_below(self):
        a = decide(snap("c", [acct("a", 5, 8), acct("b", 6, 8), acct("c", 62, 13)]))
        self.assertEqual((a.kind, a.target, a.reason), ("switch", "a", "back-when-free"))

    def test_skips_an_earlier_candidate_that_is_not_below(self):
        a = decide(snap("c", [acct("a", 96, 8), acct("b", 6, 8), acct("c", 62, 13)]))
        self.assertEqual(a.target, "b")

    def test_no_earlier_candidate_is_below(self):
        a = decide(snap("pers", [acct("kz", 96, 8), acct("pers", 62, 13)]))
        self.assertEqual(a.kind, "stay")

    def test_a_later_account_is_not_a_way_back(self):
        a = decide(snap("kz", [acct("kz", 62, 13), acct("pers", 5, 8)]))
        self.assertEqual(a.kind, "stay")

    def test_ineligible_earlier_account_is_skipped(self):
        a = decide(snap("pers", [acct("kz", 5, 8, eligible=False), acct("pers", 62, 13)]))
        self.assertEqual(a.kind, "stay")

    def test_back_is_paced(self):
        a = decide(snap("pers", [acct("kz", 5, 8), acct("pers", 62, 13)], last_auto_switch_at=99500))
        self.assertEqual((a.kind, a.reason), ("stay", "paced"))

    def test_stay_reasons_when_blocked(self):
        s = [acct("kz", 5, 8), acct("pers", 62, 13)]
        self.assertEqual(decide(snap("pers", s, hold_back=True)).reason, "hold-back")
        self.assertEqual(decide(snap("pers", s, any_warm_cache=True)).reason, "warm-cache")


if __name__ == "__main__":
    unittest.main()
