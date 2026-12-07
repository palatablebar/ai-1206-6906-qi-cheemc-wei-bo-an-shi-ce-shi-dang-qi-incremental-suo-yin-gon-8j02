"""Contracts for booking-window schedule planning, whole-vehicle changeovers and idempotent withdrawal versions.

All time values are UTC integer minutes and every interval is half-open ``[start_min, end_min)``,
matching the universal time contract in ``docs/SPEC.md``.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# Reason codes (extended from docs/SPEC.md section 3)
# ---------------------------------------------------------------------------

INVALID_WINDOW = "INVALID_WINDOW"
INVALID_DURATION = "INVALID_DURATION"
OUTSIDE_BOOKING_WINDOW = "OUTSIDE_BOOKING_WINDOW"
ACTIVE_FAULT_OVERLAP = "ACTIVE_FAULT_OVERLAP"
CHANGEOVER_CONFLICT = "CHANGEOVER_CONFLICT"
OCCUPIED_CONFLICT = "OCCUPIED_CONFLICT"
INSUFFICIENT_CONTINUOUS_TIME = "INSUFFICIENT_CONTINUOUS_TIME"
NO_FEASIBLE_CONTINUOUS_SLOT = "NO_FEASIBLE_CONTINUOUS_SLOT"
KEEP_ORIGINAL_START = "KEEP_ORIGINAL_START"
RESCHEDULED_SHIFT_START = "RESCHEDULED_SHIFT_START"
CHANGEOVER_ARRANGEMENT_LOCKED = "CHANGEOVER_ARRANGEMENT_LOCKED"
BOOKABLE_SLOTS_RANKED = "BOOKABLE_SLOTS_RANKED"
WITHDRAWAL_APPLIED = "WITHDRAWAL_APPLIED"
WITHDRAWAL_ALREADY_APPLIED = "WITHDRAWAL_ALREADY_APPLIED"
SCHEDULE_PUBLISH_FAILED = "SCHEDULE_PUBLISH_FAILED"
SCHEDULE_NOT_PUBLISHED = "SCHEDULE_NOT_PUBLISHED"

# Decision values
DECISION_KEEP = "KEEP"
DECISION_SHIFT = "SHIFT"
DECISION_HOLD = "HOLD"
DECISION_SEARCH = "SEARCH"
DECISION_NONE = "NONE"

# Anchor kinds (where a candidate start came from)
ANCHOR_PLANNED = "PLANNED"
ANCHOR_PROPOSED = "PROPOSED"
ANCHOR_CANDIDATE = "CANDIDATE_SLOT"
ANCHOR_GAP_EARLIEST = "GAP_EARLIEST"
ANCHOR_GAP_NEAREST = "GAP_NEAREST_PLANNED"

# Blocker sources
BLOCKER_ACTIVE_FAULT = "ACTIVE_FAULT"
BLOCKER_CHANGEOVER = "CHANGEOVER"
BLOCKER_OCCUPIED = "OCCUPIED"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_clock(minute: int) -> str:
    """Render integer minutes as ``HH:MM`` (hours are not wrapped at 24h)."""
    minute = int(minute)
    if minute < 0:
        return f"-{format_clock(-minute)}"
    return f"{minute // 60:02d}:{minute % 60:02d}"


def canonical_config_hash(payload: dict[str, Any]) -> str:
    """Deterministic 16-char fingerprint of the planning inputs."""
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class SchedulePlanError(ValueError):
    """Raised when a schedule planning request violates the time/duration contract."""

    def __init__(self, reason_code: str, message: str) -> None:
        self.code = reason_code
        self.reason_code = reason_code
        super().__init__(f"{reason_code}: {message}")


class SchedulePublishError(RuntimeError):
    """Raised when a schedule sheet version cannot be published atomically."""

    def __init__(self, message: str = "schedule publish failed", *, withdrawal_id: str | None = None) -> None:
        self.code = SCHEDULE_PUBLISH_FAILED
        self.reason_code = SCHEDULE_PUBLISH_FAILED
        self.withdrawal_id = withdrawal_id
        super().__init__(message)


@dataclass(frozen=True)
class ChangeoverArrangement:
    """A pre-booked whole-vehicle changeover (整车换装) window; fixed and non-movable."""

    changeover_id: str
    chamber_id: str
    start_min: int
    end_min: int
    vehicle_id: str | None = None
    changeover_kind: str = "WHOLE_VEHICLE"
    note: str = ""

    @staticmethod
    def from_dict(raw: dict[str, Any], index: int = 0) -> "ChangeoverArrangement":
        cid = str(raw.get("changeover_id") or raw.get("id") or f"CO-{index:03d}")
        return ChangeoverArrangement(
            changeover_id=cid,
            chamber_id=str(raw.get("chamber_id") or "").strip().upper(),
            start_min=int(raw["start_min"] if raw.get("start_min") is not None else raw.get("start")),
            end_min=int(raw["end_min"] if raw.get("end_min") is not None else raw.get("end")),
            vehicle_id=(str(raw["vehicle_id"]) if raw.get("vehicle_id") is not None else None),
            changeover_kind=str(raw.get("changeover_kind") or raw.get("kind") or "WHOLE_VEHICLE"),
            note=str(raw.get("note") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "changeover_id": self.changeover_id,
            "chamber_id": self.chamber_id,
            "start_min": self.start_min,
            "end_min": self.end_min,
            "start_time": format_clock(self.start_min),
            "end_time": format_clock(self.end_min),
            "vehicle_id": self.vehicle_id,
            "changeover_kind": self.changeover_kind,
            "note": self.note,
        }


@dataclass(frozen=True)
class ScheduleBlocker:
    """A hard segment that a continuous test block must not overlap."""

    source: str
    blocker_id: str
    chamber_id: str
    start_min: int
    end_min: int
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "blocker_id": self.blocker_id,
            "chamber_id": self.chamber_id,
            "start_min": self.start_min,
            "end_min": self.end_min,
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True)
class ScheduleEntry:
    """A ranked candidate schedule line (排期单条目): a block where testing can really start.

    ``end_min == start_min + duration_min``; both integer minutes and ``HH:MM`` labels are
    emitted so the schedule sheet always writes explicit start/end.
    """

    slot_id: str
    chamber_id: str
    start_min: int
    end_min: int
    duration_min: int
    rank: int = 0
    score: float = 0.0
    anchor: str = ANCHOR_GAP_EARLIEST
    shifted: bool = False
    planned_start_min: int | None = None
    distance_min: int | None = None
    feasible: bool = True
    reason_code: str = BOOKABLE_SLOTS_RANKED
    blocker_ids: tuple[str, ...] = field(default_factory=tuple)
    nominal_start_min: int | None = None
    nominal_end_min: int | None = None

    @property
    def start_time(self) -> str:
        return format_clock(self.start_min)

    @property
    def end_time(self) -> str:
        return format_clock(self.end_min)

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "chamber_id": self.chamber_id,
            "start_min": self.start_min,
            "end_min": self.end_min,
            "start": self.start_time,
            "end": self.end_time,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "duration_min": self.duration_min,
            "rank": self.rank,
            "score": self.score,
            "anchor": self.anchor,
            "shifted": self.shifted,
            "planned_start_min": self.planned_start_min,
            "planned_start": format_clock(self.planned_start_min) if self.planned_start_min is not None else None,
            "distance_min": self.distance_min,
            "feasible": self.feasible,
            "reason_code": self.reason_code,
            "blocker_ids": list(self.blocker_ids),
            "nominal_start_min": self.nominal_start_min,
            "nominal_end_min": self.nominal_end_min,
        }


@dataclass(frozen=True)
class ScheduleDecision:
    """The keep-vs-shift judgment for the originally booked start time."""

    chamber_id: str
    decision: str
    reason_code: str
    planned_start_min: int | None = None
    planned_end_min: int | None = None
    recommended_start_min: int | None = None
    recommended_end_min: int | None = None
    shift_min: int = 0
    shift_label: str = ""
    preserved_changeover_ids: tuple[str, ...] = field(default_factory=tuple)
    adjacent_changeover_ids: tuple[str, ...] = field(default_factory=tuple)
    locked_changeover_ids: tuple[str, ...] = field(default_factory=tuple)
    blocking_ids: tuple[str, ...] = field(default_factory=tuple)
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "chamber_id": self.chamber_id,
            "decision": self.decision,
            "reason_code": self.reason_code,
            "planned_start_min": self.planned_start_min,
            "planned_end_min": self.planned_end_min,
            "planned_start": format_clock(self.planned_start_min) if self.planned_start_min is not None else None,
            "planned_end": format_clock(self.planned_end_min) if self.planned_end_min is not None else None,
            "recommended_start_min": self.recommended_start_min,
            "recommended_end_min": self.recommended_end_min,
            "recommended_start": format_clock(self.recommended_start_min) if self.recommended_start_min is not None else None,
            "recommended_end": format_clock(self.recommended_end_min) if self.recommended_end_min is not None else None,
            "shift_min": self.shift_min,
            "shift_label": self.shift_label,
            "preserved_changeover_ids": list(self.preserved_changeover_ids),
            "adjacent_changeover_ids": list(self.adjacent_changeover_ids),
            "locked_changeover_ids": list(self.locked_changeover_ids),
            "blocking_ids": list(self.blocking_ids),
            "message": self.message,
        }


@dataclass(frozen=True)
class SchedulePlanRequest:
    """Input to the booking-window slot retrieval / schedule planner."""

    chamber_id: str
    window_start: int
    window_end: int
    duration_min: int = 120
    request_id: str = "SCHED-REQ"
    planned_start_min: int | None = None
    proposed_start_min: int | None = None
    candidate_slots: tuple[tuple[int, int], ...] = ()
    changeovers: tuple[ChangeoverArrangement, ...] = ()
    faults: tuple[Any, ...] = ()
    occupied_slots: tuple[tuple[int, int], ...] = ()
    extra_blockers: tuple["ScheduleBlocker", ...] = ()
    top_k: int = 10
    ranking: str = "NEAREST_PLANNED"
    allow_shift: bool = True
    changeover_policy: str = "nearest"  # "nearest" | "preserve_adjacency"
    note: str = ""

    @staticmethod
    def _pair(raw: Any) -> tuple[int, int]:
        if isinstance(raw, (list, tuple)) and len(raw) >= 2:
            return int(raw[0]), int(raw[1])
        if isinstance(raw, dict):
            return int(raw.get("start_min", raw.get("start"))), int(raw.get("end_min", raw.get("end")))
        raise ValueError(f"invalid interval: {raw!r}")

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> "SchedulePlanRequest":
        if not isinstance(raw, dict):
            raise SchedulePlanError(INVALID_WINDOW, "request must be a JSON object")

        def pick(*keys: str, default: Any = None) -> Any:
            for key in keys:
                if key in raw and raw[key] is not None:
                    return raw[key]
            return default

        window_start = pick("window_start", "booking_window_start", "reservation_window_start", "windowStart")
        window_end = pick("window_end", "booking_window_end", "reservation_window_end", "windowEnd")
        if window_start is None or window_end is None:
            raise SchedulePlanError(INVALID_WINDOW, "window_start/window_end are required (预约窗)")

        changeovers_raw = pick("changeovers", "changeover_windows", "vehicle_changeovers", "换装安排", default=[]) or []
        changeovers = tuple(
            c if isinstance(c, ChangeoverArrangement) else ChangeoverArrangement.from_dict(c, i)
            for i, c in enumerate(changeovers_raw)
        )
        candidates_raw = pick("candidate_slots", "slots", "schedule_slots", "candidate_windows", "档期", default=[]) or []
        candidate_slots = tuple(SchedulePlanRequest._pair(c) for c in candidates_raw)
        occupied_raw = pick("occupied_slots", "existing_bookings", "occupied", default=[]) or []
        occupied_slots = tuple(SchedulePlanRequest._pair(c) for c in occupied_raw)
        faults_raw = pick("faults", "fault_windows", "tombstones", "fault_segments", default=[]) or []

        extra_raw = pick("extra_blockers", "blockers", default=[]) or []
        extra_blockers: list[ScheduleBlocker] = []
        for i, item in enumerate(extra_raw):
            if isinstance(item, ScheduleBlocker):
                extra_blockers.append(item)
            elif isinstance(item, dict):
                extra_blockers.append(
                    ScheduleBlocker(
                        source=str(item.get("source") or "CUSTOM"),
                        blocker_id=str(item.get("blocker_id") or item.get("id") or f"BLK-{i:03d}"),
                        chamber_id=str(item.get("chamber_id") or "").strip().upper(),
                        start_min=int(item["start_min"] if item.get("start_min") is not None else item["start"]),
                        end_min=int(item["end_min"] if item.get("end_min") is not None else item["end"]),
                        reason_code=str(item.get("reason_code") or "CUSTOM_BLOCKER"),
                    )
                )

        duration = pick("duration_min", "required_duration_min", "required_continuous_minutes",
                        "continuous_minutes", "continuous_work_minutes", "work_minutes",
                        "required_work_minutes", "所需连续工时", default=120)
        return SchedulePlanRequest(
            request_id=str(pick("request_id", "plan_id", "schedule_request_id", default="SCHED-REQ")),
            chamber_id=str(pick("chamber_id", "chamber", default="") or "").strip().upper(),
            window_start=int(window_start),
            window_end=int(window_end),
            duration_min=int(duration),
            planned_start_min=(int(pick("planned_start_min", "planned_start", "original_start_min", "start_min",
                                       "开测时间")) if pick("planned_start_min", "planned_start", "original_start_min",
                                                           "start_min", "开测时间") is not None else None),
            proposed_start_min=(int(pick("proposed_start_min", "proposed_start", "shift_start_min", "requested_start_min"))
                                if pick("proposed_start_min", "proposed_start", "shift_start_min",
                                        "requested_start_min") is not None else None),
            candidate_slots=candidate_slots,
            changeovers=changeovers,
            faults=tuple(faults_raw),
            occupied_slots=occupied_slots,
            extra_blockers=tuple(extra_blockers),
            top_k=int(pick("top_k", "limit", default=10) or 0),
            ranking=str(pick("ranking", "sort", default="NEAREST_PLANNED")),
            allow_shift=bool(pick("allow_shift", "can_shift", default=True)),
            changeover_policy=str(pick("changeover_policy", "changeover_mode", default="nearest")),
            note=str(pick("note", default="") or ""),
        )

    def to_input_fingerprint(self) -> dict[str, Any]:
        return {
            "chamber_id": self.chamber_id,
            "window": [self.window_start, self.window_end],
            "duration_min": self.duration_min,
            "planned_start_min": self.planned_start_min,
            "proposed_start_min": self.proposed_start_min,
            "candidate_slots": [list(s) for s in self.candidate_slots],
            "changeovers": [c.to_dict() for c in self.changeovers],
            "occupied_slots": [list(s) for s in self.occupied_slots],
            "extra_blockers": [b.to_dict() for b in self.extra_blockers],
            "faults": [f.to_dict() if hasattr(f, "to_dict") else f for f in self.faults],
            "changeover_policy": self.changeover_policy,
        }


@dataclass(frozen=True)
class ScheduleSheet:
    """The published 排期单: a versioned, explicit start/end schedule sheet."""

    sheet_id: str
    request_id: str
    chamber_id: str
    window_start: int
    window_end: int
    duration_min: int
    entries: tuple[ScheduleEntry, ...]
    decision: ScheduleDecision
    rejected_candidates: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    version: int = 0
    config_hash: str = ""
    status: str = "DRAFT"
    withdrawal_id: str | None = None
    fault_digest: str = ""
    generated_at: str = field(default_factory=utc_now_iso)
    total_feasible_count: int = 0

    @property
    def recommended(self) -> ScheduleEntry | None:
        return self.entries[0] if self.entries else None

    @property
    def recommended_line(self) -> dict[str, Any] | None:
        return self.recommended.to_dict() if self.recommended else None

    def with_version(self, version: int, status: str = "PUBLISHED") -> "ScheduleSheet":
        return replace(self, version=version, status=status)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sheet_id": self.sheet_id,
            "version": self.version,
            "config_hash": self.config_hash,
            "status": self.status,
            "request_id": self.request_id,
            "chamber_id": self.chamber_id,
            "booking_window": {"start_min": self.window_start, "end_min": self.window_end,
                               "start": format_clock(self.window_start), "end": format_clock(self.window_end)},
            "window_start": self.window_start,
            "window_end": self.window_end,
            "window_start_label": format_clock(self.window_start),
            "window_end_label": format_clock(self.window_end),
            "duration_min": self.duration_min,
            "required_continuous_minutes": self.duration_min,
            "withdrawal_id": self.withdrawal_id,
            "fault_digest": self.fault_digest,
            "generated_at": self.generated_at,
            "total_feasible_count": self.total_feasible_count,
            "entry_count": len(self.entries),
            "entries": [e.to_dict() for e in self.entries],
            "lines": [e.to_dict() for e in self.entries],
            "recommended": self.recommended.to_dict() if self.recommended else None,
            "schedule_line": self.recommended.to_dict() if self.recommended else None,
            "decision": self.decision.to_dict(),
            "rejected_candidates": list(self.rejected_candidates),
        }


@dataclass(frozen=True)
class ScheduleWithdrawalCommand:
    """A 撤排 request. ``withdrawal_id`` is the idempotency key for one logical withdrawal."""

    withdrawal_id: str
    chamber_id: str = ""
    reason_code: str = "AMP_PA_FAULT"
    fault: Any = None
    tombstone_id: str | None = None
    request: SchedulePlanRequest | dict[str, Any] | None = None
    sheet_id: str | None = None
    note: str = ""
    raise_on_failure: bool = False

    @staticmethod
    def from_dict(raw: dict[str, Any]) -> "ScheduleWithdrawalCommand":
        if not isinstance(raw, dict):
            raise SchedulePlanError(INVALID_WINDOW, "withdrawal command must be a JSON object")

        def pick(*keys: str, default: Any = None) -> Any:
            for key in keys:
                if key in raw and raw[key] is not None:
                    return raw[key]
            return default

        req_raw = pick("request", "plan_request", "schedule_request", "query")
        request: Any = None
        if isinstance(req_raw, SchedulePlanRequest):
            request = req_raw
        elif isinstance(req_raw, dict):
            request = SchedulePlanRequest.from_dict(req_raw)
        elif req_raw is not None:
            request = req_raw

        fault = pick("fault", "fault_event", "tombstone", "fault_record")
        wid = pick("withdrawal_id", "idempotency_key", "request_id", "withdraw_id", "撤排单号")
        tombstone_id = pick("tombstone_id", default=None)
        if wid is None:
            if isinstance(fault, dict) and fault.get("tombstone_id"):
                wid = f"WD-{fault['tombstone_id']}"
            elif tombstone_id:
                wid = f"WD-{tombstone_id}"
            else:
                wid = f"WD-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}"
        return ScheduleWithdrawalCommand(
            withdrawal_id=str(wid),
            chamber_id=str(pick("chamber_id", "chamber", default="") or "").strip().upper(),
            reason_code=str(pick("reason_code", default="AMP_PA_FAULT") or "AMP_PA_FAULT").upper(),
            fault=fault,
            tombstone_id=(str(tombstone_id) if tombstone_id is not None else None),
            request=request,
            sheet_id=(str(pick("sheet_id", "schedule_id", "plan_id")) if pick("sheet_id", "schedule_id", "plan_id") else None),
            note=str(pick("note", default="") or ""),
            raise_on_failure=bool(pick("raise_on_failure", default=False)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "withdrawal_id": self.withdrawal_id,
            "chamber_id": self.chamber_id,
            "reason_code": self.reason_code,
            "tombstone_id": self.tombstone_id,
            "sheet_id": self.sheet_id,
            "note": self.note,
            "has_fault": self.fault is not None,
            "has_request": self.request is not None,
        }


@dataclass(frozen=True)
class WithdrawalResult:
    withdrawal_id: str
    status: str  # APPLIED | ALREADY_APPLIED | FAILED
    applied_once: bool
    version: int | None
    sheet: ScheduleSheet | None = None
    replay: bool = False
    reason_code: str = WITHDRAWAL_APPLIED
    fault_tombstone_id: str | None = None
    attempts: int = 1
    error: str | None = None
    active_version_after: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "withdrawal_id": self.withdrawal_id,
            "status": self.status,
            "applied_once": self.applied_once,
            "replay": self.replay,
            "version": self.version,
            "reason_code": self.reason_code,
            "fault_tombstone_id": self.fault_tombstone_id,
            "attempts": self.attempts,
            "error": self.error,
            "active_version_after": self.active_version_after,
            "sheet": self.sheet.to_dict() if self.sheet is not None else None,
        }


class PublishFailureGate:
    """Injectable publish failure gate used to exercise atomic version retention.

    Usage::

        gate = PublishFailureGate()
        gate.fail_for("WD-1", times=1)   # next publish for WD-1 raises once
        service = ScheduleWithdrawalService(publish_gate=gate)
    """

    def __init__(self) -> None:
        self._fail_once: SchedulePublishError | None = None
        self._fail_remaining: int = 0
        self._fail_for: dict[str, int] = {}
        self.calls: list[str | None] = []

    def fail_next(self, error: Exception | None = None) -> "PublishFailureGate":
        self._fail_once = error or SchedulePublishError("injected publish failure (fail_next)")
        self._fail_remaining = 1
        return self

    def fail_times(self, times: int, error: Exception | None = None) -> "PublishFailureGate":
        self._fail_remaining = max(int(times), 1)
        self._fail_once = error or SchedulePublishError(f"injected publish failure x{times}")
        return self

    def fail_for(self, withdrawal_id: str, times: int = 1, error: Exception | None = None) -> "PublishFailureGate":
        self._fail_for[withdrawal_id] = max(int(times), 1)
        return self

    def reset(self) -> None:
        self._fail_once = None
        self._fail_remaining = 0
        self._fail_for.clear()

    def __call__(self, sheet: ScheduleSheet, *, withdrawal_id: str | None = None) -> None:
        self.calls.append(withdrawal_id)
        if self._fail_remaining > 0:
            self._fail_remaining -= 1
            exc = self._fail_once or SchedulePublishError("injected publish failure")
            if self._fail_remaining == 0:
                self._fail_once = None
            raise exc
        if withdrawal_id is not None and withdrawal_id in self._fail_for:
            remaining = self._fail_for[withdrawal_id] - 1
            if remaining <= 0:
                del self._fail_for[withdrawal_id]
            else:
                self._fail_for[withdrawal_id] = remaining
            raise SchedulePublishError(
                f"injected publish failure for withdrawal {withdrawal_id}",
                withdrawal_id=withdrawal_id,
            )


# ---------------------------------------------------------------------------
# Submodule-level model naming aliases
# ---------------------------------------------------------------------------

ScheduleRequest = SchedulePlanRequest
ScheduleSearchRequest = SchedulePlanRequest
SlotSearchRequest = SchedulePlanRequest
ScheduleQuery = SchedulePlanRequest
BookingRequest = SchedulePlanRequest
SchedulePlan = SchedulePlanRequest

SchedulePlanSheet = ScheduleSheet
SchedulePlanResult = ScheduleSheet
SchedulePlanResponse = ScheduleSheet
ScheduleResult = ScheduleSheet
ScheduleOrder = ScheduleSheet
ScheduleSheetOrder = ScheduleSheet
ScheduleRetrievalResponse = ScheduleSheet

ScheduleSlot = ScheduleEntry
ScheduleLine = ScheduleEntry

WithdrawalRequest = ScheduleWithdrawalCommand
ScheduleWithdrawalRequest = ScheduleWithdrawalCommand
RevocationRequest = ScheduleWithdrawalCommand
WithdrawalOutcome = WithdrawalResult
WithdrawalResponse = WithdrawalResult
RevocationResult = WithdrawalResult
PublishFailureInjector = PublishFailureGate
