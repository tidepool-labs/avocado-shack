"""Fast, offline attended-write contracts. Run: python3 -m hass.tests.attended_invariants

Run in quick before the affected/full split, including for runbook-only PRs:
path matching cannot tell whether an operator instruction changes an opening.
This exercises engine contracts, not the instructions themselves. Extend the
owning module's fixture, then name its case here; do not copy the fixture.
This gate is not permission to open a session or proof a runbook is safe.
"""
import sys
import unittest


# Names are deliberate: losing a case to a rename or skip must fail the gate.
CONTRACTS = {
    'test_publish_live.AdmittedSession': (
        'test_arming_and_revoking_leave_an_independent_stop_in_place',
        'test_1_only_gs_reply_with_this_generations_challenge_publishes_and_only_once',
        'test_3_the_deadline_is_checked_at_launch_build_and_pushing_write_included',
        'test_4_revoke_replace_or_stop_before_dispatch_wins_and_the_control_pushes_once',
        'test_6_uncertain_readback_and_a_crash_after_spend_never_send_twice',
    ),
    'test_publish_live.PureTests': (
        'test_an_undo_is_confirmed_only_once_every_removed_file_has_left_the_site',
    ),
    'test_clover_admission.OpeningRaces': (
        'test_stop_at_each_step_survives_and_nothing_opens',
        'test_refused_opening_that_cannot_refence_is_a_fault',
    ),
    'test_clover_admission.SingleAuthority': (
        'test_proved_row_without_this_process_grant_authorizes_nothing',
        'test_the_granting_process_still_writes',
    ),
}


def main():
    names = [f'hass.tests.{owner}.{case}' for owner, cases in CONTRACTS.items() for case in cases]
    if not names or len(names) != len(set(names)) or not all(CONTRACTS.values()):
        sys.exit('empty or repeated attended-write contract')
    suite = unittest.defaultTestLoader.loadTestsFromNames(names)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if (not result.wasSuccessful() or result.testsRun != len(names)
            or result.skipped or result.expectedFailures):
        sys.exit('attended-write contracts did not all pass')


if __name__ == '__main__':
    main()
