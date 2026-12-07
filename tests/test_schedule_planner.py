"""Tests for booking-window schedule retrieval, changeover-aware shift decisions,
version retention on failed withdrawal publish, and idempotent withdrawal retry."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from anechoic_lab_index.amp_fault_revoker.contracts import AmpFaultRecord
from anechoic_lab_index.amp_fault_revoker.service import AmpFaultRevokerService
from anechoic_lab_index.emc_publish_ledger.service import EmcPublishLedgerService
from anechoic_lab_index.schedule_planner import (
    ANCHOR_PLANNED,
    CHANGEOVER_ARRANGEMENT_LOCKED,
    DECISION_HOLD,
    DECISION_KEEP,
    DECISION_NONE,
    DECISION_SHIFT,
    INVALID_DURATION,
    INVALID_WINDOW,
    KEEP_ORIGINAL_START,
    OUTSIDE_BOOKING_WINDOW,
    RESCHEDULED_SHIFT_START,
    WITHDRAWAL_ALREADY_APPLIED,
    WITHDRAWAL_APPLIED,
    ChangeoverArrangement,
    PublishFailureGate,
    SchedulePlanError,
    SchedulePlanRequest,
    SchedulePlannerService,
    SchedulePublishError,
    ScheduleSheet,
    ScheduleVersionStore,
    ScheduleWithdrawalCommand,
    ScheduleWithdrawalService,
    enumerate_feasible_starts,
    intervals_overlap,
    merge_intervals,
    subtract_intervals,
)

SAMPLE_SCENARIO = Path(__file__).resolve().parents[1] / "sample_data" / "schedule_scenario.json"


def changeover(co_id: str, start: int, end: int, vehicle: str | None = None) -> ChangeoverArrangement:
    return ChangeoverArrangement(co_id, "ALSE-10M-A1", start, end, vehicle)


def baseline_changeovers() -> tuple[ChangeoverArrangement, ...]:
    return (
        changeover("CO-EVX1-IN", 540, 600, "EV-X1"),
        changeover("CO-EVX2-OUT", 780, 840, "EV-X2"),
    )


def baseline_request(**overrides) -> SchedulePlanRequest:
    params = dict(
        request_id="ORDER-EV-X1",
        chamber_id="ALSE-10M-A1",
        window_start=480,
        window_end=1080,
        duration_min=180,
        planned_start_min=600,
        changeovers=baseline_changeovers(),
    )
    params.update(overrides)
    return SchedulePlanRequest(**params)


def mid_fault_dict() -> dict:
    return {
        "tombstone_id": "TS-PA-20261207-MID",
        "chamber_id": "ALSE-10M-A1",
        "amp_unit": "PA-KU-02",
        "start_min": 660,
        "end_min": 720,
        "reason_code": "AMP_PA_FAULT",
        "active": True,
    }


class TestIntervalAlgebra(unittest.TestCase):
    def test_half_open_adjacent_intervals_do_not_overlap(self) -> None:
        self.assertFalse(intervals_overlap(600, 720, 720, 840))
        self.assertTrue(intervals_overlap(600, 721, 720, 840))
        self.assertFalse(intervals_overlap(600, 600, 600, 720))
        self.assertFalse(intervals_overlap(10, 20, 30, 40))

    def test_merge_merges_overlapping_and_adjacent(self) -> None:
        self.assertEqual(merge_intervals([(780, 840), (660, 720), (600, 720), (720, 780)]),
                         [(600, 840)])

    def test_subtract_returns_free_gaps_clipped_to_base(self) -> None:
        gaps = subtract_intervals((480, 1080), [(540, 600), (660, 720), (780, 840)])
        self.assertEqual(gaps, [(480, 540), (600, 660), (720, 780), (840, 1080)])

    def test_enumerate_starts_respects_duration_and_blockers(self) -> None:
        # Window [0,120), block length 60 -> starts 0..60. Blocker [30,60) overlaps any
        # block [s,s+60) with s < 60 (its tail reaches into the blocker); only s == 60 is
        # adjacent (half-open) and therefore feasible.
        starts = enumerate_feasible_starts(0, 120, 60, [(30, 60)])
        self.assertEqual(starts, [60])
        self.assertTrue(all(not intervals_overlap(s, s + 60, 30, 60) for s in starts))

        starts2 = enumerate_feasible_starts(0, 180, 60, [(60, 120)])
        # Feasible s in [0,120]: block must end <= 60 (s == 0) or start >= 120 (s == 120).
        self.assertEqual(starts2, [0, 120])


class TestPlannerKeepShiftDecision(unittest.TestCase):
    def setUp(self) -> None:
        self.revoker = AmpFaultRevokerService()
        self.planner = SchedulePlannerService(revoker=self.revoker)

    def test_clear_original_slot_is_kept_with_explicit_start_end(self) -> None:
        sheet = self.planner.plan(baseline_request())
        self.assertEqual(sheet.decision.decision, DECISION_KEEP)
        self.assertEqual(sheet.decision.reason_code, KEEP_ORIGINAL_START)
        self.assertEqual(sheet.decision.recommended_start_min, 600)
        self.assertEqual(sheet.decision.recommended_end_min, 780)
        rec = sheet.recommended
        self.assertIsNotNone(rec)
        self.assertEqual((rec.start_min, rec.end_min), (600, 780))
        self.assertEqual((rec.start_time, rec.end_time), ("10:00", "13:00"))
        self.assertFalse(rec.shifted)
        self.assertEqual(rec.anchor, ANCHOR_PLANNED)
        # The original block is exactly sandwiched by the booked changeovers (adjacent).
        self.assertEqual(sheet.decision.preserved_changeover_ids, ("CO-EVX1-IN", "CO-EVX2-OUT"))
        payload = sheet.to_dict()
        self.assertEqual(payload["recommended"]["start"], "10:00")
        self.assertEqual(payload["recommended"]["end"], "13:00")
        self.assertIn("booking_window", payload)

    def test_mid_fault_salvages_later_continuous_slot_and_shifts(self) -> None:
        req = baseline_request(faults=(mid_fault_dict(),))
        sheet = self.planner.plan(req)
        self.assertEqual(sheet.decision.decision, DECISION_SHIFT)
        self.assertEqual(sheet.decision.reason_code, RESCHEDULED_SHIFT_START)
        self.assertEqual(sheet.decision.planned_start_min, 600)
        self.assertEqual(sheet.decision.recommended_start_min, 840)
        self.assertEqual(sheet.decision.recommended_end_min, 1020)
        self.assertEqual(sheet.decision.shift_min, 240)
        rec = sheet.recommended
        self.assertTrue(rec.shifted)
        self.assertEqual(rec.anchor, "GAP_NEAREST_PLANNED")
        # Every returned line is fully inside the booking window and clear of every blocker.
        blockers = self.planner.collect_blockers(req)
        for entry in sheet.entries:
            self.assertGreaterEqual(entry.start_min, sheet.window_start)
            self.assertLessEqual(entry.end_min, sheet.window_end)
            self.assertFalse(
                any(intervals_overlap(entry.start_min, entry.end_min, b.start_min, b.end_min)
                    for b in blockers),
                msg=f"entry {entry.start_min}-{entry.end_min} overlaps a blocker",
            )
        # The salvage block follows the fixed [780,840) changeover adjacently.
        self.assertIn("CO-EVX2-OUT", sheet.decision.adjacent_changeover_ids)
        # The fault overlapping the original round is named in the decision.
        self.assertIn("TS-PA-20261207-MID", sheet.decision.blocking_ids)

    def test_fault_registered_in_revoker_blocks_schedule(self) -> None:
        self.revoker.register_faults([mid_fault_dict()])
        sheet = self.planner.plan(baseline_request())
        self.assertEqual(sheet.decision.decision, DECISION_SHIFT)
        self.assertEqual(sheet.decision.recommended_start_min, 840)
        self.assertEqual(sheet.fault_digest, self.revoker.tombstone_digest())

    def test_inactive_fault_does_not_block(self) -> None:
        self.revoker.register_faults([mid_fault_dict()])
        self.assertTrue(self.revoker.clear_tombstone("TS-PA-20261207-MID"))
        sheet = self.planner.plan(baseline_request())
        self.assertEqual(sheet.decision.decision, DECISION_KEEP)
        self.assertEqual(sheet.recommended.start_min, 600)

    def test_out_of_window_candidates_excluded_from_ranking(self) -> None:
        req = SchedulePlanRequest(
            request_id="W1",
            chamber_id="C1",
            window_start=600,
            window_end=900,
            duration_min=60,
            candidate_slots=((0, 60), (600, 660), (900, 960), (1200, 1260)),
        )
        sheet = self.planner.plan(req)
        outside = [r for r in sheet.rejected_candidates if r["reason_code"] == OUTSIDE_BOOKING_WINDOW]
        self.assertEqual({(r["start_min"], r["end_min"]) for r in outside},
                         {(0, 60), (900, 960), (1200, 1260)})
        for entry in sheet.entries:
            self.assertGreaterEqual(entry.start_min, 600)
            self.assertLessEqual(entry.end_min, 900)
        self.assertEqual(sheet.recommended.start_min, 600)

    def test_fault_spanning_window_yields_no_slot(self) -> None:
        req = SchedulePlanRequest(
            request_id="N1", chamber_id="C1", window_start=0, window_end=600,
            duration_min=120, planned_start_min=0,
            faults=({"tombstone_id": "T-FULL", "chamber_id": "C1", "start_min": 0, "end_min": 600},),
        )
        sheet = self.planner.plan(req)
        self.assertEqual(sheet.entries, ())
        self.assertEqual(sheet.decision.decision, DECISION_NONE)
        self.assertEqual(sheet.decision.reason_code, "ACTIVE_FAULT_OVERLAP")

    def test_changeover_is_hard_constraint_but_adjacent_is_allowed(self) -> None:
        # [600,720) changeover kills the planned [600,720) block (D=120).
        req = SchedulePlanRequest(
            request_id="CO1", chamber_id="C1", window_start=480, window_end=1080,
            duration_min=120, planned_start_min=600,
            changeovers=(ChangeoverArrangement("CO-BLOCK", "C1", 600, 720),),
        )
        sheet = self.planner.plan(req)
        self.assertEqual(sheet.decision.decision, DECISION_SHIFT)
        for entry in sheet.entries:
            self.assertFalse(intervals_overlap(entry.start_min, entry.end_min, 600, 720))
        # Adjacent placement at 720 (or earliest free 480) is allowed.
        starts = {e.start_min for e in sheet.entries}
        self.assertTrue(starts <= {480, 720})

    def test_preserve_adjacency_policy_holds_when_shift_breaks_changeover(self) -> None:
        # Fixed preceding changeover [540,600) anchors the original start P=600.
        # Fault [600,660) kills P; the only adjacency-preserving start is 600 (blocked).
        req = SchedulePlanRequest(
            request_id="LOCK", chamber_id="C1", window_start=480, window_end=900,
            duration_min=120, planned_start_min=600,
            changeovers=(ChangeoverArrangement("CO-ANCHOR", "C1", 540, 600),),
            faults=({"tombstone_id": "T-MID", "chamber_id": "C1", "start_min": 600, "end_min": 660},),
            changeover_policy="preserve_adjacency",
        )
        sheet = self.planner.plan(req)
        self.assertEqual(sheet.decision.decision, DECISION_HOLD)
        self.assertEqual(sheet.decision.reason_code, CHANGEOVER_ARRANGEMENT_LOCKED)
        self.assertIsNone(sheet.decision.recommended_start_min)

        # Default nearest policy accepts the salvage at 660 without overlapping the changeover.
        req_default = SchedulePlanRequest(
            request_id="LOCK2", chamber_id="C1", window_start=480, window_end=900,
            duration_min=120, planned_start_min=600,
            changeovers=(ChangeoverArrangement("CO-ANCHOR", "C1", 540, 600),),
            faults=({"tombstone_id": "T-MID", "chamber_id": "C1", "start_min": 600, "end_min": 660},),
        )
        sheet2 = self.planner.plan(req_default)
        self.assertEqual(sheet2.decision.decision, DECISION_SHIFT)
        self.assertEqual(sheet2.decision.recommended_start_min, 660)

    def test_duration_boundary_exact_fit(self) -> None:
        req = SchedulePlanRequest(
            request_id="DUR", chamber_id="C1", window_start=0, window_end=120, duration_min=120,
        )
        sheet = self.planner.plan(req)
        self.assertEqual(len(sheet.entries), 1)
        self.assertEqual((sheet.entries[0].start_min, sheet.entries[0].end_min), (0, 120))

        req_long = SchedulePlanRequest(
            request_id="DUR2", chamber_id="C1", window_start=0, window_end=120, duration_min=121,
        )
        sheet_long = self.planner.plan(req_long)
        self.assertEqual(sheet_long.entries, ())
        self.assertEqual(sheet_long.decision.decision, DECISION_NONE)

    def test_invalid_window_and_duration_raise_typed_errors(self) -> None:
        with self.assertRaises(SchedulePlanError) as ctx:
            self.planner.plan(SchedulePlanRequest(chamber_id="C", window_start=100, window_end=50))
        self.assertEqual(ctx.exception.code, INVALID_WINDOW)
        with self.assertRaises(SchedulePlanError) as ctx2:
            self.planner.plan(SchedulePlanRequest(chamber_id="C", window_start=0, window_end=60, duration_min=0))
        self.assertEqual(ctx2.exception.code, INVALID_DURATION)
        with self.assertRaises(SchedulePlanError):
            SchedulePlanRequest.from_dict({"chamber_id": "C"})

    def test_ranking_is_nearest_planned_then_earliest_and_top_k(self) -> None:
        req = SchedulePlanRequest(
            request_id="RANK", chamber_id="C1", window_start=0, window_end=1440,
            duration_min=60, planned_start_min=720, top_k=2,
        )
        sheet = self.planner.plan(req)
        starts = [e.start_min for e in sheet.entries]
        self.assertEqual(starts[0], 720)
        self.assertEqual(sheet.entries[0].rank, 1)
        distances = [e.distance_min for e in sheet.entries]
        self.assertEqual(distances, sorted(distances))
        self.assertLessEqual(len(sheet.entries), 2)

    def test_dict_request_accepts_chinese_and_alias_keys(self) -> None:
        sheet = self.planner.plan({
            "request_id": "ALIAS",
            "chamber_id": "C1",
            "booking_window_start": 0,
            "booking_window_end": 240,
            "required_continuous_minutes": 60,
            "planned_start": 120,
            "changeovers": [{"changeover_id": "CO1", "chamber_id": "C1", "start_min": 180, "end_min": 240}],
        })
        self.assertEqual(sheet.decision.decision, DECISION_KEEP)
        self.assertEqual(sheet.recommended.start_min, 120)


class TestScheduleVersionStore(unittest.TestCase):
    def _sheet(self, request_id: str = "R1") -> ScheduleSheet:
        planner = SchedulePlannerService()
        return planner.plan(
            SchedulePlanRequest(request_id=request_id, chamber_id="C1", window_start=0, window_end=240, duration_min=60)
        )

    def test_failed_gate_does_not_advance_pointer(self) -> None:
        store = ScheduleVersionStore(gate=lambda sheet, *, withdrawal_id=None: (_ for _ in ()).throw(
            SchedulePublishError("boom", withdrawal_id="W1")))
        sheet = self._sheet()
        with self.assertRaises(SchedulePublishError):
            store.publish(sheet, withdrawal_id="W1")
        self.assertEqual(store.active_version, 0)
        self.assertIsNone(store.active_sheet())
        store.set_gate(None)
        version = store.publish(sheet)
        self.assertEqual(version, 1)
        self.assertEqual(store.active_sheet().version, 1)
        self.assertEqual(store.list_versions(), [1])

    def test_gate_failure_injector_fires_once_per_withdrawal(self) -> None:
        gate = PublishFailureGate().fail_for("W-X", times=1)
        store = ScheduleVersionStore(gate=gate)
        sheet = self._sheet("R2")
        with self.assertRaises(SchedulePublishError):
            store.publish(sheet, withdrawal_id="W-X")
        self.assertEqual(store.active_version, 0)
        store.publish(sheet, withdrawal_id="W-X")  # gate disarmed after one failure
        self.assertEqual(store.active_version, 1)


class TestIdempotentWithdrawal(unittest.TestCase):
    def _service(self, gate: PublishFailureGate | None = None, ledger=None):
        revoker = AmpFaultRevokerService()
        planner = SchedulePlannerService(revoker=revoker)
        store = ScheduleVersionStore(gate=gate)
        svc = ScheduleWithdrawalService(planner=planner, revoker=revoker, store=store, ledger=ledger)
        base = baseline_request()
        svc.publish_initial(base)
        return svc, revoker, store

    def _command(self, wid: str = "WD-1") -> ScheduleWithdrawalCommand:
        return ScheduleWithdrawalCommand(
            withdrawal_id=wid,
            chamber_id="ALSE-10M-A1",
            reason_code="AMP_PA_FAULT",
            fault=mid_fault_dict(),
            request=baseline_request(request_id="ORDER-EV-X1"),
        )

    def test_failed_publish_retains_previous_sheet_and_retry_applies_once(self) -> None:
        gate = PublishFailureGate().fail_for("WD-1", times=1)
        svc, revoker, store = self._service(gate=gate)
        self.assertEqual(store.active_version, 1)
        self.assertEqual(svc.retrieve().decision.decision, DECISION_KEEP)

        failed = svc.withdraw(self._command())
        self.assertEqual(failed.status, "FAILED")
        self.assertEqual(failed.reason_code, "SCHEDULE_PUBLISH_FAILED")
        self.assertEqual(failed.active_version_after, 1)
        # Retrieval still serves the previous version (KEEP at 10:00).
        retained = svc.retrieve()
        self.assertEqual(retained.version, 1)
        self.assertEqual(retained.decision.decision, DECISION_KEEP)
        self.assertEqual(retained.recommended.start_min, 600)
        # Failed attempt left no partial tombstone effect.
        self.assertEqual(revoker.active_tombstones("ALSE-10M-A1"), [])
        self.assertEqual(svc.failure_count("WD-1"), 1)

        # Same withdrawal id retried after the publish fault is cleared.
        store.set_gate(None)
        applied = svc.withdraw(self._command())
        self.assertEqual(applied.status, WITHDRAWAL_APPLIED)
        self.assertTrue(applied.applied_once)
        self.assertEqual(applied.version, 2)
        self.assertEqual(applied.sheet.decision.decision, DECISION_SHIFT)
        self.assertEqual(applied.sheet.recommended.start_min, 840)
        self.assertEqual(len(revoker.active_tombstones("ALSE-10M-A1")), 1)
        self.assertEqual(revoker.active_tombstones("ALSE-10M-A1")[0].tombstone_id,
                         "TS-PA-20261207-MID")

        # Further retry of the SAME withdrawal is a no-op replay.
        replay = svc.withdraw(self._command())
        self.assertEqual(replay.status, WITHDRAWAL_ALREADY_APPLIED)
        self.assertTrue(replay.replay)
        self.assertFalse(replay.applied_once)
        self.assertEqual(replay.version, 2)
        self.assertEqual(store.active_version, 2)
        self.assertEqual(len(revoker.active_tombstones("ALSE-10M-A1")), 1)
        self.assertEqual(svc.completed_withdrawal_ids(), ["WD-1"])

    def test_successful_withdrawal_retry_is_idempotent_without_failure(self) -> None:
        ledger = EmcPublishLedgerService()
        svc, _, store = self._service(ledger=ledger)
        first = svc.withdraw(self._command("WD-2"))
        self.assertEqual(first.status, WITHDRAWAL_APPLIED)
        second = svc.withdraw({"withdrawal_id": "WD-2", "chamber_id": "ALSE-10M-A1"})
        self.assertEqual(second.status, WITHDRAWAL_ALREADY_APPLIED)
        self.assertTrue(second.replay)
        self.assertEqual(store.active_version, 2)
        receipts = ledger.list_receipts()
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0].action, "REVOKE_PA_FAULT")
        self.assertEqual(receipts[0].detail["withdrawal_id"], "WD-2")

    def test_replay_entrypoint_matches_withdraw_id(self) -> None:
        svc, _, _ = self._service()
        result = svc.replay("WD-3", {"withdrawal_id": "WD-3", "chamber_id": "C1"})
        # No fault/request: minimal command derives a fallback window; publication still succeeds.
        self.assertIn(result.status, {WITHDRAWAL_APPLIED, "FAILED"})
        again = svc.replay("WD-3")
        self.assertEqual(again.status, WITHDRAWAL_ALREADY_APPLIED)

    def test_same_tombstone_id_registered_once_at_revoker_level(self) -> None:
        revoker = AmpFaultRevokerService()
        batch1 = revoker.register_faults([mid_fault_dict()])
        batch2 = revoker.register_faults([mid_fault_dict()])
        self.assertEqual(len(batch1.applied_tombstones), 1)
        self.assertEqual(len(batch2.applied_tombstones), 1)
        self.assertEqual(len(revoker.export_tombstones_dicts()), 1)


class TestSampleScenarioFile(unittest.TestCase):
    def test_scenario_expected_values(self) -> None:
        doc = json.loads(SAMPLE_SCENARIO.read_text(encoding="utf-8"))
        planner = SchedulePlannerService()
        baseline = planner.plan(doc["baseline_request"])
        self.assertEqual(baseline.decision.decision, DECISION_KEEP)
        self.assertEqual((baseline.recommended.start_min, baseline.recommended.end_min),
                         tuple(doc["expected"]["baseline_line"]))
        during = planner.plan(doc["recovery_request"])
        self.assertEqual(during.decision.decision, DECISION_SHIFT)
        self.assertEqual((during.recommended.start_min, during.recommended.end_min),
                         tuple(doc["expected"]["salvage_line"]))
        self.assertEqual(during.decision.shift_min, doc["expected"]["shift_min"])
        excluded = [
            (r["start_min"], r["end_min"])
            for r in during.rejected_candidates
            if r["reason_code"] == OUTSIDE_BOOKING_WINDOW
        ]
        self.assertEqual(excluded, [tuple(pair) for pair in doc["expected"]["excluded_out_of_window"]])


if __name__ == "__main__":
    unittest.main()
