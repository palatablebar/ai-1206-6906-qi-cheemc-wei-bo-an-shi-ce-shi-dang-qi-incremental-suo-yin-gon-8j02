"""End-to-end orchestration pipeline connecting all eight EMC chamber index subsystems."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .amp_fault_revoker.service import AmpFaultRevokerService
from .band_shield_bitmap.contracts import BitmapSegment, ChamberBitmapRecord
from .band_shield_bitmap.service import BandShieldBitmapService
from .chamber_gen_vault.service import ChamberGenVaultService, compute_config_hash
from .chamber_slot_search.contracts import ChamberSearchQuery
from .chamber_slot_search.service import ChamberSlotSearchService
from .emc_delta_stream.service import BandAliasResolver, EmcDeltaStreamService
from .emc_publish_ledger.service import EmcPublishLedgerService
from .emc_search_eval.service import EmcSearchEvalService
from .schedule_planner.contracts import PublishFailureGate, ScheduleWithdrawalCommand
from .schedule_planner.service import (
    SchedulePlannerService,
    ScheduleVersionStore,
    ScheduleWithdrawalService,
)
from .test_fit_calibrator.service import TestFitCalibratorService
from .wal_store import SQLiteWalStore


def default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


class AnechoicLabOrchestrator:
    """Coordinates incremental indexing, PA fault revocation, RRF search, calibration, and rollback."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        config_dir: str | Path | None = None,
        export_dir: str | Path | None = None,
    ) -> None:
        root = default_project_root()
        self.config_dir = Path(config_dir or os.environ.get("ANECHOIC_CONFIG_DIR", root / "configs"))
        self.sample_dir = root / "sample_data"
        self.export_dir = Path(export_dir or os.environ.get("ANECHOIC_EXPORT_DIR", root / "data" / "exports"))
        resolved_db = db_path or os.environ.get("ANECHOIC_DB_PATH", root / "data" / "anechoic_index.sqlite")

        self.policy = self._load_json(self.config_dir / "emc_policy.json", default={})
        self.seed_cfg = self._load_json(self.config_dir / "chamber_seed.json", default={"chambers": []})

        self.wal_store = SQLiteWalStore(resolved_db)
        self.resolver = BandAliasResolver(base_aliases=self.policy.get("default_band_aliases"))
        self.delta_stream = EmcDeltaStreamService(resolver=self.resolver)
        self.bitmap_service = BandShieldBitmapService()
        self.revoker_service = AmpFaultRevokerService()
        self.search_service = ChamberSlotSearchService(
            bitmap_service=self.bitmap_service,
            revoker_service=self.revoker_service,
            ips_min_propensity=float(self.policy.get("ips_min_propensity", 0.05)),
        )
        self.calibrator = TestFitCalibratorService(
            eps=float(self.policy.get("welford_eps", 1e-8)),
            ood_threshold=float(self.policy.get("ood_threshold", 3.5)),
            freq_min_mhz=float(self.policy.get("freq_min_mhz", 26.0)),
            freq_max_mhz=float(self.policy.get("freq_max_mhz", 40000.0)),
        )
        self.ledger_service = EmcPublishLedgerService(wal_store=self.wal_store)
        self.vault = ChamberGenVaultService(
            wal_store=self.wal_store,
            bitmap_service=self.bitmap_service,
            search_service=self.search_service,
            ledger_service=self.ledger_service,
            policy_params={
                "rrf_k": int(self.policy.get("rrf_k", 60)),
                "ood_threshold": float(self.policy.get("ood_threshold", 3.5)),
            },
        )
        self.evaluator = EmcSearchEvalService(default_k=5)
        # Booking-window schedule retrieval, changeover-aware shift decisions and
        # versioned idempotent withdrawal publication (排期单 / 撤排).
        self.schedule_planner = SchedulePlannerService(revoker=self.revoker_service)
        self.schedule_store = ScheduleVersionStore()
        self.schedule_service = ScheduleWithdrawalService(
            planner=self.schedule_planner,
            revoker=self.revoker_service,
            store=self.schedule_store,
            ledger=self.ledger_service,
        )
        self._active_segment: BitmapSegment | None = None
        self._bootstrap_if_empty()

    @staticmethod
    def _load_json(path: Path, default: Any) -> Any:
        if not path.is_file():
            return default
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    def _bootstrap_if_empty(self) -> None:
        ptr = self.wal_store.get_pointer()
        if ptr.active_generation == 0:
            seed_chambers = self.seed_cfg.get("chambers", [])
            seed_hash = compute_config_hash(
                policy_params=self.vault.policy_params,
                generation=1,
                tombstone_digest=self.revoker_service.tombstone_digest(),
            )
            seg = self.bitmap_service.build_segment_from_dicts(
                records=seed_chambers,
                generation=1,
                config_hash=seed_hash,
            )
            chambers_payload = [rec.to_dict() for rec in seg.chambers.values()]
            self.vault.commit_generation(
                expected_generation=0,
                chambers_payload=chambers_payload,
                tombstones_payload=[],
                tombstone_digest=self.revoker_service.tombstone_digest(),
                note="bootstrap seed chambers",
                action="SEED_INIT",
                reason_code="SEED_INITIALIZED",
            )
            self._active_segment = seg
            self._recalibrate_from_segment(seg)
        else:
            snap = self.wal_store.load_snapshot(ptr.active_generation)
            if snap is not None:
                self.revoker_service.load_snapshot(snap.get("tombstones", []))
                seg = self.bitmap_service.build_segment_from_dicts(
                    records=snap.get("chambers", []),
                    generation=ptr.active_generation,
                    config_hash=ptr.config_hash,
                )
                self._active_segment = seg
                self._recalibrate_from_segment(seg)

    def _recalibrate_from_segment(self, segment: BitmapSegment) -> None:
        vectors: list[tuple[float, float, float, float, float]] = []
        for rec in segment.chambers.values():
            if not rec.deleted:
                vectors.append(
                    (rec.quiet_zone_m, rec.shield_db, rec.max_field_vm, rec.vswr, rec.max_load_kg)
                )
        if vectors:
            self.calibrator.fit_baseline(vectors)

    @property
    def active_segment(self) -> BitmapSegment:
        if self._active_segment is None:
            ptr = self.wal_store.get_pointer()
            self._active_segment = self.bitmap_service.build_segment_from_dicts(
                records=[],
                generation=ptr.active_generation,
                config_hash=ptr.config_hash,
            )
        return self._active_segment

    def ingest_and_publish(
        self,
        events: list[dict[str, Any]],
        alias_pairs: list[list[str]] | None = None,
        note: str = "incremental delta publish",
    ) -> dict[str, Any]:
        ingest_res = self.delta_stream.ingest_batch(events, alias_pairs=alias_pairs or [])
        ptr = self.wal_store.get_pointer()
        base_chambers: dict[str, ChamberBitmapRecord] = dict(self.active_segment.chambers)
        next_gen = ptr.active_generation + 1
        tomb_digest = self.revoker_service.tombstone_digest()
        next_hash = compute_config_hash(
            policy_params=self.vault.policy_params,
            generation=next_gen,
            tombstone_digest=tomb_digest,
        )
        seg = self.bitmap_service.build_segment_from_deltas(
            deltas=ingest_res.accepted_events,
            generation=next_gen,
            config_hash=next_hash,
            base_chambers=base_chambers,
        )
        chambers_payload = [rec.to_dict() for rec in seg.chambers.values()]
        commit_res = self.vault.commit_generation(
            expected_generation=ptr.active_generation,
            chambers_payload=chambers_payload,
            tombstones_payload=self.revoker_service.export_tombstones_dicts(),
            tombstone_digest=tomb_digest,
            note=note,
            action="PUBLISH",
            reason_code="DELTA_PUBLISHED",
        )
        self._active_segment = seg
        self._recalibrate_from_segment(seg)
        return {
            "ingest": ingest_res.to_dict(),
            "segment_id": seg.segment_id,
            "commit": commit_res.to_dict(),
        }

    def apply_faults_and_publish(
        self,
        faults: list[dict[str, Any]],
        note: str = "PA fault tombstone revocation",
    ) -> dict[str, Any]:
        revoke_res = self.revoker_service.register_faults(faults)
        ptr = self.wal_store.get_pointer()
        next_gen = ptr.active_generation + 1
        tomb_digest = self.revoker_service.tombstone_digest()
        next_hash = compute_config_hash(
            policy_params=self.vault.policy_params,
            generation=next_gen,
            tombstone_digest=tomb_digest,
        )
        seg = self.bitmap_service.build_segment_from_dicts(
            records=[rec.to_dict() for rec in self.active_segment.chambers.values()],
            generation=next_gen,
            config_hash=next_hash,
        )
        chambers_payload = [rec.to_dict() for rec in seg.chambers.values()]
        commit_res = self.vault.commit_generation(
            expected_generation=ptr.active_generation,
            chambers_payload=chambers_payload,
            tombstones_payload=self.revoker_service.export_tombstones_dicts(),
            tombstone_digest=tomb_digest,
            note=note,
            action="REVOKE_PA_FAULT",
            reason_code="AMP_FAULT_REVOKED",
        )
        self._active_segment = seg
        return {
            "revocation": revoke_res.to_dict(),
            "commit": commit_res.to_dict(),
        }

    def query_and_calibrate(self, query_dict: dict[str, Any]) -> dict[str, Any]:
        vec = tuple(float(x) for x in query_dict.get("target_vector", [3.0, 105.0, 160.0, 1.25, 2500.0]))
        if len(vec) != 5:
            vec = (3.0, 105.0, 160.0, 1.25, 2500.0)
        query = ChamberSearchQuery(
            query_id=str(query_dict.get("query_id", "Q-API")),
            required_bands=tuple(
                self.resolver.resolve(b) or str(b) for b in query_dict.get("required_bands", [])
            ),
            min_freq_mhz=float(query_dict.get("min_freq_mhz", 26.0)),
            max_freq_mhz=float(query_dict.get("max_freq_mhz", 40000.0)),
            required_load_kg=float(query_dict.get("required_load_kg", 0.0)),
            min_field_vm=float(query_dict.get("min_field_vm", 0.0)),
            target_vector=(vec[0], vec[1], vec[2], vec[3], vec[4]),
            window_start=int(query_dict["window_start"]) if query_dict.get("window_start") is not None else None,
            window_end=int(query_dict["window_end"]) if query_dict.get("window_end") is not None else None,
            top_k=int(query_dict.get("top_k", 5)),
            rrf_k=int(query_dict.get("rrf_k", self.vault.policy_params.get("rrf_k", 60))),
            use_ips=bool(query_dict.get("use_ips", True)),
        )
        search_res = self.search_service.search(self.active_segment, query)
        calibrated = self.calibrator.score_search_hits(
            hits=search_res.hits,
            min_freq_mhz=query.min_freq_mhz,
            max_freq_mhz=query.max_freq_mhz,
            required_field_vm=max(query.min_field_vm, 1.0),
        )
        return {
            "search": search_res.to_dict(),
            "calibrated_scores": [item.to_dict() for item in calibrated],
        }

    def rollback_generation(
        self,
        target_generation: int,
        expected_generation: int | None = None,
        reason_code: str = "AMP_PA_FAULT_ROLLBACK",
        note: str = "",
    ) -> dict[str, Any]:
        ptr = self.wal_store.get_pointer()
        exp = ptr.active_generation if expected_generation is None else expected_generation
        res = self.vault.rollback_to_generation(
            expected_generation=exp,
            target_generation=target_generation,
            reason_code=reason_code,
            note=note,
        )
        self.revoker_service.load_snapshot(res.tombstones)
        self._active_segment = self.bitmap_service.build_segment_from_dicts(
            records=res.chambers,
            generation=res.restored_generation,
            config_hash=res.config_hash,
        )
        self._recalibrate_from_segment(self._active_segment)
        return res.to_dict()

    def evaluate_sample_queries(self, queries_payload: list[dict[str, Any]], k: int = 5) -> dict[str, Any]:
        responses = []
        ground_truth: dict[str, dict[str, float]] = {}
        for q in queries_payload:
            qid = str(q.get("query_id", "Q-EVAL"))
            ground_truth[qid] = {
                str(cid): float(grade) for cid, grade in (q.get("relevant_chambers") or {}).items()
            }
            vec = tuple(float(x) for x in q.get("target_vector", [3.0, 105.0, 160.0, 1.25, 2500.0]))
            query = ChamberSearchQuery(
                query_id=qid,
                required_bands=tuple(q.get("required_bands", [])),
                min_freq_mhz=float(q.get("min_freq_mhz", 26.0)),
                max_freq_mhz=float(q.get("max_freq_mhz", 40000.0)),
                required_load_kg=float(q.get("required_load_kg", 0.0)),
                min_field_vm=float(q.get("min_field_vm", 0.0)),
                target_vector=(vec[0], vec[1], vec[2], vec[3], vec[4]),
                window_start=int(q["window_start"]) if q.get("window_start") is not None else None,
                window_end=int(q["window_end"]) if q.get("window_end") is not None else None,
                top_k=k,
            )
            responses.append(self.search_service.search(self.active_segment, query))
        summary = self.evaluator.evaluate_search_responses(responses, ground_truth=ground_truth, k=k)
        return summary.to_dict()

    # ------------------------------------------------------------------
    # Booking-window schedule retrieval / 排期单 / idempotent 撤排
    # ------------------------------------------------------------------

    def plan_schedule(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Pure schedule planning: return the ranked 排期单 with explicit start/end lines."""
        sheet = self.schedule_planner.plan(payload)
        return sheet.to_dict()

    # Backward/alternate entry names for the same retrieval capability.
    search_schedule_slots = plan_schedule
    schedule_search = plan_schedule
    retrieve_bookable_slots = plan_schedule

    def publish_schedule(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Plan and publish the initial schedule sheet version."""
        sheet = self.schedule_service.publish_initial(payload)
        return sheet.to_dict()

    def retrieve_schedule(self) -> dict[str, Any]:
        """Retrieve the currently published 排期单 version (failed 撤排 never swaps it)."""
        sheet = self.schedule_service.retrieve()
        return {
            "active": sheet is not None,
            "active_version": self.schedule_store.active_version,
            "sheet": sheet.to_dict() if sheet is not None else None,
        }

    def get_active_schedule(self) -> dict[str, Any]:
        return self.retrieve_schedule()

    def withdraw_schedule(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Submit a 撤排 with an idempotency key; a failed publish retains the previous sheet."""
        result = self.schedule_service.withdraw(payload)
        return result.to_dict()

    def revoke_schedule(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.withdraw_schedule(payload)

    def retry_schedule_withdrawal(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Retry the same logical 撤排 (same withdrawal_id); it takes effect at most once."""
        cmd = ScheduleWithdrawalCommand.from_dict(payload)
        result = self.schedule_service.replay(cmd.withdrawal_id, cmd)
        return result.to_dict()

    # Additional descriptive aliases for the schedule retrieval / withdrawal surface.
    def search_schedule(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.plan_schedule(payload)

    def find_bookable_slots(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.plan_schedule(payload)

    def create_schedule_sheet(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.publish_schedule(payload)

    def submit_withdrawal(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.withdraw_schedule(payload)

    def cancel_schedule(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.withdraw_schedule(payload)

    def schedule_sheet(self) -> dict[str, Any]:
        return self.retrieve_schedule()

    def run_schedule_demo(self, scenario_path: str | Path | None = None) -> dict[str, Any]:
        """Walk the PA mid-fault salvage story: baseline keep -> fault shift -> failed publish
        retention -> idempotent retry -> replay no-op, using sample_data/schedule_scenario.json."""
        path = Path(scenario_path or (self.sample_dir / "schedule_scenario.json"))
        doc = self._load_json(path, default={})
        baseline_req = doc.get("baseline_request", {})
        recovery_req = doc.get("recovery_request", {})
        withdrawal_cmd = dict(doc.get("withdrawal", {}))
        wid = withdrawal_cmd.get("withdrawal_id", "WD-DEMO")

        # A dedicated gate attached to this orchestrator's schedule store.
        gate = PublishFailureGate().fail_for(wid, times=1)
        self.schedule_store.set_gate(gate)

        baseline = self.schedule_service.publish_initial(baseline_req)
        baseline_view = baseline.to_dict()
        during_fault = self.schedule_planner.plan(recovery_req).to_dict()

        failed = self.schedule_service.withdraw(withdrawal_cmd)
        failed_view = failed.to_dict()
        retained = self.schedule_service.retrieve()
        retained_view = retained.to_dict() if retained is not None else None

        # Clear the injected failure and retry the SAME withdrawal id.
        self.schedule_store.set_gate(None)
        retried = self.schedule_service.withdraw(withdrawal_cmd)
        retried_view = retried.to_dict()
        replayed = self.schedule_service.withdraw(withdrawal_cmd)
        replayed_view = replayed.to_dict()
        final_sheet = self.schedule_service.retrieve()

        return {
            "mode": "schedule",
            "scenario_id": doc.get("scenario_id"),
            "expected": doc.get("expected", {}),
            "baseline_sheet": baseline_view,
            "plan_during_fault": during_fault,
            "withdrawal_failed_attempt": failed_view,
            "retained_sheet_after_failure": retained_view,
            "withdrawal_retry": retried_view,
            "withdrawal_replay": replayed_view,
            "final_active_version": self.schedule_store.active_version,
            "final_sheet": final_sheet.to_dict() if final_sheet is not None else None,
            "tombstones": self.revoker_service.export_tombstones_dicts(),
            "idempotent_withdrawal_ids": self.schedule_service.completed_withdrawal_ids(),
        }

    def run_demo(self) -> dict[str, Any]:
        delta_doc = self._load_json(self.sample_dir / "emc_delta_events.json", default={"events": []})
        eval_doc = self._load_json(self.sample_dir / "eval_queries.json", default={"queries": []})
        publish_out = self.ingest_and_publish(
            events=delta_doc.get("events", []),
            alias_pairs=delta_doc.get("alias_pairs", []),
            note="demo incremental delta publish",
        )
        primary_query = (eval_doc.get("queries") or [{}])[0]
        search_out = self.query_and_calibrate(primary_query)
        eval_out = self.evaluate_sample_queries(eval_doc.get("queries", []), k=5)
        export_out = self.ledger_service.export_snapshot_json(self.export_dir / "demo_ledger.json").to_dict()
        return {
            "mode": "demo",
            "vault_state": self.vault.current_view().to_dict(),
            "publish": publish_out,
            "query_result": search_out,
            "offline_eval": eval_out,
            "ledger_export": export_out,
        }

    def run_degraded_demo(self) -> dict[str, Any]:
        delta_doc = self._load_json(self.sample_dir / "emc_delta_events.json", default={"events": []})
        fault_doc = self._load_json(self.sample_dir / "amp_fault_events.json", default={"faults": []})
        eval_doc = self._load_json(self.sample_dir / "eval_queries.json", default={"queries": []})

        publish_out = self.ingest_and_publish(
            events=delta_doc.get("events", []),
            alias_pairs=delta_doc.get("alias_pairs", []),
            note="dirty stream publish",
        )
        gen_before_fault = self.vault.current_view().active_generation
        revoke_out = self.apply_faults_and_publish(
            faults=fault_doc.get("faults", []),
            note="PA fault emergency revocation",
        )
        queries = eval_doc.get("queries", [])
        blocked_window_query = dict(queries[0]) if queries else {}
        blocked_window_query["window_start"] = 600
        blocked_window_query["window_end"] = 720
        after_fault_search = self.query_and_calibrate(blocked_window_query)
        ood_query = dict(queries[2]) if len(queries) > 2 else {"query_id": "Q-OOD", "min_freq_mhz": 77000.0, "max_freq_mhz": 81000.0}
        ood_result = self.query_and_calibrate(ood_query)

        rollback_out = self.rollback_generation(
            target_generation=gen_before_fault,
            reason_code="PA_FAULT_RECOVERED_ROLLBACK",
            note="rollback to pre-fault consistent snapshot",
        )
        export_out = self.ledger_service.export_snapshot_json(self.export_dir / "degraded_ledger.json").to_dict()
        return {
            "mode": "degraded",
            "quarantined_deltas": publish_out["ingest"]["quarantined_records"],
            "fault_revocation": revoke_out["revocation"],
            "search_during_fault": after_fault_search,
            "ood_gating": ood_result,
            "rollback": rollback_out,
            "vault_state": self.vault.current_view().to_dict(),
            "ledger_export": export_out,
        }
