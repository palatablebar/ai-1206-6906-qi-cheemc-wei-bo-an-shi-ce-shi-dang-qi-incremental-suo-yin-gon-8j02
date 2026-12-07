"""Booking-window schedule retrieval, continuous-work/changeover-aware shift decisions,
and versioned withdrawal publication with atomic retention of the previous schedule.

The planner is pure with respect to time intervals: active PA-fault tombstones (via
``AmpFaultRevokerService``), pre-booked whole-vehicle changeovers and ordinary occupied
blocks are all treated as hard half-open blockers.  Candidate test blocks must be fully
inside the booking window and cover the required continuous work minutes without overlap.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Iterable

from anechoic_lab_index.amp_fault_revoker.service import AmpFaultRevokerService

from .contracts import (
    ANCHOR_CANDIDATE,
    ANCHOR_GAP_EARLIEST,
    ANCHOR_GAP_NEAREST,
    ANCHOR_PLANNED,
    ANCHOR_PROPOSED,
    ACTIVE_FAULT_OVERLAP,
    BLOCKER_ACTIVE_FAULT,
    BLOCKER_CHANGEOVER,
    BLOCKER_OCCUPIED,
    BOOKABLE_SLOTS_RANKED,
    CHANGEOVER_CONFLICT,
    CHANGEOVER_ARRANGEMENT_LOCKED,
    DECISION_HOLD,
    DECISION_KEEP,
    DECISION_NONE,
    DECISION_SEARCH,
    DECISION_SHIFT,
    INSUFFICIENT_CONTINUOUS_TIME,
    INVALID_DURATION,
    INVALID_WINDOW,
    KEEP_ORIGINAL_START,
    NO_FEASIBLE_CONTINUOUS_SLOT,
    OCCUPIED_CONFLICT,
    OUTSIDE_BOOKING_WINDOW,
    RESCHEDULED_SHIFT_START,
    SCHEDULE_PUBLISH_FAILED,
    WITHDRAWAL_ALREADY_APPLIED,
    WITHDRAWAL_APPLIED,
    ChangeoverArrangement,
    PublishFailureGate,
    ScheduleBlocker,
    ScheduleDecision,
    ScheduleEntry,
    SchedulePlanError,
    SchedulePlanRequest,
    SchedulePublishError,
    ScheduleSheet,
    ScheduleWithdrawalCommand,
    WithdrawalResult,
    format_clock,
    canonical_config_hash,
    utc_now_iso,
)

# A publish gate is any callable ``(sheet, *, withdrawal_id) -> None`` that may raise.
PublishGate = Callable[..., None]


# ---------------------------------------------------------------------------
# Half-open interval algebra
# ---------------------------------------------------------------------------


def intervals_overlap(start_a: int, end_a: int, start_b: int, end_b: int) -> bool:
    """Half-open overlap iff ``s1 < e2 and s2 < e1``; invalid intervals never overlap."""
    if start_a >= end_a or start_b >= end_b:
        return False
    return start_a < end_b and start_b < end_a


def merge_intervals(intervals: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping or directly adjacent half-open intervals into sorted disjoint spans."""
    cleaned = sorted((int(s), int(e)) for s, e in intervals if int(s) < int(e))
    merged: list[tuple[int, int]] = []
    for start, end in cleaned:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])  # type: ignore[list-item]
        else:
            merged[-1][1] = max(merged[-1][1], end)  # type: ignore[index]
    return [(s, e) for s, e in merged]


def subtract_intervals(
    base: tuple[int, int],
    blockers: Iterable[tuple[int, int]],
) -> list[tuple[int, int]]:
    """Return the free half-open gaps inside ``base`` after removing merged blocker spans."""
    base_start, base_end = int(base[0]), int(base[1])
    if base_start >= base_end:
        return []
    clipped: list[tuple[int, int]] = []
    for start, end in blockers:
        cs, ce = max(int(start), base_start), min(int(end), base_end)
        if cs < ce:
            clipped.append((cs, ce))
    free: list[tuple[int, int]] = []
    cursor = base_start
    for b_start, b_end in merge_intervals(clipped):
        if b_start > cursor:
            free.append((cursor, b_start))
        cursor = max(cursor, b_end)
    if cursor < base_end:
        free.append((cursor, base_end))
    return free


def enumerate_feasible_starts(
    window_start: int,
    window_end: int,
    duration_min: int,
    blockers: Iterable[ScheduleBlocker | tuple[int, int]],
) -> list[int]:
    """Enumerate every integer-minute start ``s`` for a length-``duration_min`` block
    that stays inside the booking window and is disjoint from all blockers."""
    if window_start >= window_end or duration_min <= 0:
        return []
    spans = [_blocker_span(b) for b in blockers]
    latest = window_end - duration_min
    starts: list[int] = []
    for start in range(window_start, latest + 1):
        end = start + duration_min
        if not any(intervals_overlap(start, end, bs, be) for bs, be in spans):
            starts.append(start)
    return starts


def _blocker_span(blocker: ScheduleBlocker | tuple[int, int]) -> tuple[int, int]:
    if isinstance(blocker, ScheduleBlocker):
        return blocker.start_min, blocker.end_min
    return int(blocker[0]), int(blocker[1])


def blocking_for_block(
    start_min: int,
    end_min: int,
    blockers: Iterable[ScheduleBlocker],
) -> list[ScheduleBlocker]:
    return [b for b in blockers if intervals_overlap(start_min, end_min, b.start_min, b.end_min)]


# ---------------------------------------------------------------------------
# Planner
# ---------------------------------------------------------------------------


class SchedulePlannerService:
    """Plan truly-startable continuous test blocks inside a booking window."""

    def __init__(self, revoker: AmpFaultRevokerService | None = None) -> None:
        self.revoker = revoker or AmpFaultRevokerService()

    # -- input normalization -------------------------------------------------

    def collect_blockers(self, request: SchedulePlanRequest) -> list[ScheduleBlocker]:
        """Collect active faults + fixed changeovers + occupied blocks for the chamber."""
        blockers: list[ScheduleBlocker] = []
        cid = request.chamber_id.upper()

        # 1) Already-effective PA fault tombstones from the revoker (active only).
        if self.revoker is not None:
            for tomb in self.revoker.active_tombstones(cid or None):
                if cid and tomb.chamber_id.upper() != cid:
                    continue
                blockers.append(
                    ScheduleBlocker(
                        source=BLOCKER_ACTIVE_FAULT,
                        blocker_id=tomb.tombstone_id,
                        chamber_id=tomb.chamber_id,
                        start_min=tomb.start_min,
                        end_min=tomb.end_min,
                        reason_code=tomb.reason_code or ACTIVE_FAULT_OVERLAP,
                    )
                )

        # 2) Explicit fault segments supplied with the request (dicts or records).
        for idx, fault in enumerate(request.faults):
            record = self._coerce_fault(fault, idx, cid)
            if record is None:
                continue
            blockers.append(record)

        # 3) Pre-booked whole-vehicle changeover arrangements (hard, non-movable).
        for co in request.changeovers:
            co_cid = co.chamber_id.upper()
            if cid and co_cid and co_cid != cid:
                continue
            if co.start_min >= co.end_min:
                continue
            blockers.append(
                ScheduleBlocker(
                    source=BLOCKER_CHANGEOVER,
                    blocker_id=co.changeover_id,
                    chamber_id=co_cid or cid,
                    start_min=co.start_min,
                    end_min=co.end_min,
                    reason_code=CHANGEOVER_CONFLICT,
                )
            )

        # 4) Other already-occupied schedule blocks.
        for idx, (start, end) in enumerate(request.occupied_slots):
            if start >= end:
                continue
            blockers.append(
                ScheduleBlocker(
                    source=BLOCKER_OCCUPIED,
                    blocker_id=f"OCC-{cid or 'CHAMBER'}-{idx:03d}",
                    chamber_id=cid,
                    start_min=start,
                    end_min=end,
                    reason_code=OCCUPIED_CONFLICT,
                )
            )

        # 5) Caller-supplied explicit blockers (advanced/functional API).
        for blocker in request.extra_blockers:
            if blocker.start_min < blocker.end_min:
                blockers.append(blocker)

        blockers.sort(key=lambda b: (b.start_min, b.end_min, b.source, b.blocker_id))
        return blockers

    @staticmethod
    def _coerce_fault(fault: Any, idx: int, cid: str) -> ScheduleBlocker | None:
        if isinstance(fault, ScheduleBlocker):
            return fault
        active = True
        tombstone_id = f"FAULT-REQ-{idx:03d}"
        chamber_id = cid
        reason = ACTIVE_FAULT_OVERLAP
        start = end = 0
        if hasattr(fault, "to_dict") and not isinstance(fault, dict):
            data = fault.to_dict()
        elif isinstance(fault, dict):
            data = fault
        else:
            return None
        tombstone_id = str(data.get("tombstone_id") or data.get("fault_id") or tombstone_id)
        chamber_id = str(data.get("chamber_id") or chamber_id or "").strip().upper()
        reason = str(data.get("reason_code") or "AMP_PA_FAULT").upper()
        active = bool(data.get("active", True))
        try:
            start = int(data["start_min"] if data.get("start_min") is not None else data.get("start"))
            end = int(data["end_min"] if data.get("end_min") is not None else data.get("end"))
        except (KeyError, TypeError, ValueError):
            return None
        # Only already-effective (active) fault segments participate in blocking.
        if not active or start >= end:
            return None
        if cid and chamber_id and chamber_id != cid:
            return None
        return ScheduleBlocker(
            source=BLOCKER_ACTIVE_FAULT,
            blocker_id=tombstone_id,
            chamber_id=chamber_id or cid,
            start_min=start,
            end_min=end,
            reason_code=reason,
        )

    # -- single-block verdict -----------------------------------------------

    def evaluate_start(
        self,
        request: SchedulePlanRequest,
        start_min: int,
        blockers: list[ScheduleBlocker] | None = None,
    ) -> dict[str, Any]:
        """Return a verdict for one proposed test start against window/duration/blockers."""
        blockers = blockers if blockers is not None else self.collect_blockers(request)
        duration = request.duration_min
        end_min = int(start_min) + duration
        in_window = request.window_start <= int(start_min) and end_min <= request.window_end
        hits = blocking_for_block(int(start_min), end_min, blockers)
        feasible = in_window and not hits and duration > 0 and request.window_start < request.window_end
        if not in_window:
            reason = OUTSIDE_BOOKING_WINDOW
        elif hits:
            reason = hits[0].reason_code
        elif duration <= 0:
            reason = INVALID_DURATION
        else:
            reason = KEEP_ORIGINAL_START
        return {
            "chamber_id": request.chamber_id,
            "start_min": int(start_min),
            "end_min": end_min,
            "start": format_clock(start_min),
            "end": format_clock(end_min),
            "duration_min": duration,
            "in_booking_window": in_window,
            "feasible": feasible,
            "reason_code": reason,
            "blockers": [b.to_dict() for b in hits],
            "blocker_ids": [b.blocker_id for b in hits],
        }

    # -- main planning entry ------------------------------------------------

    def plan(self, request: SchedulePlanRequest | dict[str, Any] | None) -> ScheduleSheet:
        if isinstance(request, dict):
            req = SchedulePlanRequest.from_dict(request)
        elif isinstance(request, SchedulePlanRequest):
            req = request
        else:
            raise SchedulePlanError(INVALID_WINDOW, "schedule plan request is required")
        self._validate_request(req)

        blockers = self.collect_blockers(req)
        gaps = subtract_intervals((req.window_start, req.window_end), [(b.start_min, b.end_min) for b in blockers])
        feasible_starts = enumerate_feasible_starts(
            req.window_start, req.window_end, req.duration_min, blockers
        )
        feasible_set = set(feasible_starts)

        # start -> (anchor, nominal_start, nominal_end); the most specific anchor wins.
        anchor_meta: dict[int, tuple[str, int | None, int | None]] = {}
        anchor_priority = {
            ANCHOR_PLANNED: 0,
            ANCHOR_PROPOSED: 1,
            ANCHOR_CANDIDATE: 2,
            ANCHOR_GAP_NEAREST: 3,
            ANCHOR_GAP_EARLIEST: 4,
        }

        def add_anchor(start: int, anchor: str, nominal: tuple[int, int] | None = None) -> None:
            if start not in feasible_set:
                return
            meta = (anchor, nominal[0] if nominal else None, nominal[1] if nominal else None)
            existing = anchor_meta.get(start)
            if existing is None or anchor_priority.get(anchor, 9) < anchor_priority.get(existing[0], 9):
                anchor_meta[start] = meta

        # 1) The currently booked 开测时间 (the anchor the changeover arrangement is tied to).
        if req.planned_start_min is not None:
            add_anchor(req.planned_start_min, ANCHOR_PLANNED)

        # 2) An explicitly proposed reschedule start.
        if req.proposed_start_min is not None:
            add_anchor(req.proposed_start_min, ANCHOR_PROPOSED)

        # 3) Nominal candidate 档期 supplied by the caller (chamber rounds / existing sheet lines).
        rejected: list[dict[str, Any]] = []
        for idx, nominal in enumerate(req.candidate_slots):
            cs, ce = nominal
            cid = req.chamber_id or "CHAMBER"
            if cs >= ce:
                rejected.append({
                    "slot_index": idx, "chamber_id": cid,
                    "start_min": cs, "end_min": ce,
                    "start": format_clock(cs), "end": format_clock(ce),
                    "reason_code": INVALID_WINDOW,
                })
                continue
            # 预约窗外的档期不参与排序：完全不相交的候选直接剔除。
            if ce <= req.window_start or cs >= req.window_end:
                rejected.append({
                    "slot_index": idx, "chamber_id": cid,
                    "start_min": cs, "end_min": ce,
                    "start": format_clock(cs), "end": format_clock(ce),
                    "reason_code": OUTSIDE_BOOKING_WINDOW,
                    "detail": f"档期 [{format_clock(cs)}, {format_clock(ce)}) 在预约窗 "
                              f"[{format_clock(req.window_start)}, {format_clock(req.window_end)}) 之外，不参与排序",
                })
                continue
            add_anchor(cs, ANCHOR_CANDIDATE, nominal=nominal)
            # If the nominal start cannot host the full continuous block, try the nearest
            # feasible anchor inside the clipped nominal span (a bounded 改时 within the 档期).
            clip_lo = max(cs, req.window_start)
            clip_hi = min(ce, req.window_end) - req.duration_min
            if clip_lo <= clip_hi:
                nearest = min(
                    (s for s in feasible_starts if clip_lo <= s <= clip_hi),
                    key=lambda s: (abs(s - cs), s),
                    default=None,
                )
                if nearest is not None:
                    add_anchor(nearest, ANCHOR_CANDIDATE, nominal=nominal)

        # 4) Gap-anchored canonical starts so salvageable segments are always surfaced,
        #    even without an explicit candidate-slot list.
        for gap_start, gap_end in gaps:
            if gap_end - gap_start < req.duration_min:
                continue
            add_anchor(gap_start, ANCHOR_GAP_EARLIEST)
            if req.planned_start_min is not None:
                clamped = min(max(req.planned_start_min, gap_start), gap_end - req.duration_min)
                add_anchor(clamped, ANCHOR_GAP_NEAREST)
            if req.proposed_start_min is not None:
                clamped_q = min(max(req.proposed_start_min, gap_start), gap_end - req.duration_min)
                add_anchor(clamped_q, ANCHOR_GAP_NEAREST)

        # Build entries with deterministic ranking.
        planned = req.planned_start_min
        ranked_starts = sorted(
            anchor_meta.keys(),
            key=lambda s: self._rank_key(s, req.ranking, planned, req.window_start),
        )
        all_entries: list[ScheduleEntry] = []
        for rank, start in enumerate(ranked_starts, start=1):
            end = start + req.duration_min
            anchor, nom_start, nom_end = anchor_meta[start]
            hits = blocking_for_block(start, end, blockers)
            distance = abs(start - planned) if planned is not None else (start - req.window_start)
            score = round(1.0 / (1.0 + distance / max(req.duration_min, 1)), 6)
            shifted = planned is not None and start != planned
            reason = KEEP_ORIGINAL_START if (planned is not None and start == planned) else BOOKABLE_SLOTS_RANKED
            all_entries.append(
                ScheduleEntry(
                    slot_id=f"{req.request_id}-L{rank:02d}",
                    chamber_id=req.chamber_id,
                    start_min=start,
                    end_min=end,
                    duration_min=req.duration_min,
                    rank=rank,
                    score=score,
                    anchor=anchor,
                    shifted=shifted,
                    planned_start_min=planned,
                    distance_min=distance,
                    feasible=True,
                    reason_code=reason,
                    blocker_ids=tuple(b.blocker_id for b in hits),
                    nominal_start_min=nom_start,
                    nominal_end_min=nom_end,
                )
            )

        total_feasible = len(all_entries)
        # Decision is judged over the full ranked set; output lines honour top_k afterwards.
        decision = self._build_decision(req, blockers, all_entries, feasible_set)
        entries = all_entries[: req.top_k] if req.top_k and req.top_k > 0 else all_entries

        fingerprint = canonical_config_hash(req.to_input_fingerprint())
        sheet_id = f"SHEET-{req.request_id}-{fingerprint[:8]}"
        fault_digest = self.revoker.tombstone_digest() if self.revoker is not None else ""
        return ScheduleSheet(
            sheet_id=sheet_id,
            request_id=req.request_id,
            chamber_id=req.chamber_id,
            window_start=req.window_start,
            window_end=req.window_end,
            duration_min=req.duration_min,
            entries=tuple(entries),
            decision=decision,
            rejected_candidates=tuple(rejected),
            version=0,
            config_hash=fingerprint,
            status="DRAFT",
            fault_digest=fault_digest,
            generated_at=utc_now_iso(),
            total_feasible_count=total_feasible,
        )

    # -- decision -------------------------------------------------------------

    @staticmethod
    def _validate_request(req: SchedulePlanRequest) -> None:
        if req.window_start is None or req.window_end is None:
            raise SchedulePlanError(INVALID_WINDOW, "booking window is required")
        if req.window_start >= req.window_end:
            raise SchedulePlanError(
                INVALID_WINDOW,
                f"booking window requires window_start < window_end, got "
                f"[{req.window_start}, {req.window_end})",
            )
        if req.duration_min <= 0:
            raise SchedulePlanError(INVALID_DURATION, f"required continuous duration must be positive, got {req.duration_min}")
        if req.duration_min > req.window_end - req.window_start:
            # Not an input error per se: the decision will be NO_FEASIBLE. But flag early
            # only when no block can ever fit; planner still returns an empty sheet.
            pass

    @staticmethod
    def _rank_key(start: int, ranking: str, planned: int | None, window_start: int) -> tuple[int, int, str]:
        if ranking.upper() == "EARLIEST":
            return (start, 0, str(start))
        # Default NEAREST_PLANNED (closest to the already-booked 开测时间 minimizes disruption).
        anchor = planned if planned is not None else window_start
        return (abs(start - anchor), start, str(start))

    def _build_decision(
        self,
        req: SchedulePlanRequest,
        blockers: list[ScheduleBlocker],
        entries: list[ScheduleEntry],
        feasible_set: set[int],
    ) -> ScheduleDecision:
        cid = req.chamber_id
        duration = req.duration_min
        planned = req.planned_start_min

        def adjacent_changeover_ids(start: int, end: int) -> tuple[str, ...]:
            ids: list[str] = []
            for b in blockers:
                if b.source != BLOCKER_CHANGEOVER:
                    continue
                if b.end_min == start or b.start_min == end:
                    ids.append(b.blocker_id)
            return tuple(sorted(set(ids)))

        if planned is None:
            rec = entries[0] if entries else None
            if rec is None:
                return ScheduleDecision(
                    chamber_id=cid, decision=DECISION_NONE, reason_code=NO_FEASIBLE_CONTINUOUS_SLOT,
                    message="预约窗内没有满足连续工时且避开故障/换装的时段",
                )
            return ScheduleDecision(
                chamber_id=cid, decision=DECISION_SEARCH, reason_code=BOOKABLE_SLOTS_RANKED,
                recommended_start_min=rec.start_min, recommended_end_min=rec.end_min,
                adjacent_changeover_ids=adjacent_changeover_ids(rec.start_min, rec.end_min),
                message=f"检索到 {len(entries)} 个可开测时段，首选 [{rec.start_time}, {rec.end_time})",
            )

        planned_end = planned + duration
        planned_hits = blocking_for_block(planned, planned_end, blockers)
        planned_in_window = req.window_start <= planned and planned_end <= req.window_end

        if planned_in_window and not planned_hits and planned in feasible_set:
            rec = next((e for e in entries if e.start_min == planned), entries[0] if entries else None)
            return ScheduleDecision(
                chamber_id=cid,
                decision=DECISION_KEEP,
                reason_code=KEEP_ORIGINAL_START,
                planned_start_min=planned,
                planned_end_min=planned_end,
                recommended_start_min=planned,
                recommended_end_min=planned_end,
                shift_min=0,
                shift_label="不改时",
                preserved_changeover_ids=adjacent_changeover_ids(planned, planned_end),
                adjacent_changeover_ids=adjacent_changeover_ids(planned, planned_end),
                blocking_ids=(),
                message=f"原排期开测 [{format_clock(planned)}, {format_clock(planned_end)}) "
                        f"满足连续 {duration} 分钟且不与生效故障/整车换装重叠，保持原开测时间",
            )

        blocking_ids = tuple(sorted({b.blocker_id for b in planned_hits}))
        # Booked changeovers directly adjacent to the original block are the fixed
        # 整车换装 arrangement that the original 开测时间 is anchored to.
        locked_co = tuple(
            sorted({
                b.blocker_id
                for b in blockers
                if b.source == BLOCKER_CHANGEOVER and (b.end_min == planned or b.start_min == planned_end)
            })
        )

        if not req.allow_shift:
            return ScheduleDecision(
                chamber_id=cid, decision=DECISION_HOLD, reason_code=CHANGEOVER_ARRANGEMENT_LOCKED,
                planned_start_min=planned, planned_end_min=planned_end,
                blocking_ids=blocking_ids, locked_changeover_ids=locked_co,
                message="原开测时间不可行且策略禁止改时，保留上一版排期",
            )

        if not entries:
            reason = NO_FEASIBLE_CONTINUOUS_SLOT
            if not planned_in_window:
                reason = OUTSIDE_BOOKING_WINDOW
            elif any(b.source == BLOCKER_CHANGEOVER for b in planned_hits):
                reason = CHANGEOVER_CONFLICT
            elif any(b.source == BLOCKER_ACTIVE_FAULT for b in planned_hits):
                reason = ACTIVE_FAULT_OVERLAP
            elif duration > req.window_end - req.window_start:
                reason = INSUFFICIENT_CONTINUOUS_TIME
            return ScheduleDecision(
                chamber_id=cid, decision=DECISION_NONE, reason_code=reason,
                planned_start_min=planned, planned_end_min=planned_end,
                blocking_ids=blocking_ids, locked_changeover_ids=locked_co,
                message=f"原排期 [{format_clock(planned)}, {format_clock(planned_end)}) 受阻"
                        f"（{', '.join(blocking_ids) or '窗口/工时不足'}），预约窗内无连续 {duration} 分钟可开测时段",
            )

        # Changeover-preserving policy: only accept a shift that keeps the same booked
        # changeover adjacency as the original start (so the 整车换装 arrangement is not打乱).
        candidates = list(entries)
        if req.changeover_policy == "preserve_adjacency" and locked_co:
            aligned = [
                e for e in candidates
                if set(adjacent_changeover_ids(e.start_min, e.end_min)) & set(locked_co)
            ]
            if not aligned:
                return ScheduleDecision(
                    chamber_id=cid, decision=DECISION_HOLD,
                    reason_code=CHANGEOVER_ARRANGEMENT_LOCKED,
                    planned_start_min=planned, planned_end_min=planned_end,
                    blocking_ids=blocking_ids, locked_changeover_ids=locked_co,
                    message="可移时段均无法保持已约整车换装的衔接关系，按换装安排不改动开测时间",
                )
            aligned.sort(key=lambda e: (abs(e.start_min - planned), e.start_min))
            candidates = aligned

        rec = candidates[0]
        shift = rec.start_min - planned
        rec_co = adjacent_changeover_ids(rec.start_min, rec.end_min)
        preserved = tuple(sorted(set(locked_co) & set(rec_co)))
        planned_hit_blockers = [
            b for b in blockers
            if intervals_overlap(planned, planned_end, b.start_min, b.end_min)
        ]
        fault_ids = tuple(sorted({
            b.blocker_id for b in planned_hit_blockers if b.source == BLOCKER_ACTIVE_FAULT
        }))
        blocker_desc = ", ".join(f"{b.blocker_id}[{b.source}]" for b in planned_hit_blockers) or "窗口/工时不足"
        reason = RESCHEDULED_SHIFT_START
        if not planned_in_window:
            reason = OUTSIDE_BOOKING_WINDOW
        return ScheduleDecision(
            chamber_id=cid,
            decision=DECISION_SHIFT,
            reason_code=reason,
            planned_start_min=planned,
            planned_end_min=planned_end,
            recommended_start_min=rec.start_min,
            recommended_end_min=rec.end_min,
            shift_min=shift,
            shift_label=("提前" if shift < 0 else "推迟") + f"{abs(shift)} 分钟",
            preserved_changeover_ids=preserved,
            adjacent_changeover_ids=rec_co,
            locked_changeover_ids=locked_co,
            blocking_ids=fault_ids or blocking_ids,
            message=(
                f"原开测 [{format_clock(planned)}, {format_clock(planned_end)}) 受阻于 {blocker_desc}；"
                f"按所需连续 {duration} 分钟工时与已约整车换装安排判断，改时至 "
                f"[{rec.start_time}, {rec.end_time})（{'提前' if shift < 0 else '推迟'}{abs(shift)} 分钟），"
                f"新时段完全位于预约窗内且不与生效故障/换装重叠"
            ),
        )

    # -- dict convenience -----------------------------------------------------

    def plan_dict(self, raw: dict[str, Any]) -> dict[str, Any]:
        return self.plan(raw).to_dict()

    # Common alias used by callers that think of this as the slot search service.
    def search(self, request: SchedulePlanRequest | dict[str, Any]) -> ScheduleSheet:
        return self.plan(request)


# ---------------------------------------------------------------------------
# Versioned schedule store (atomic pointer swap; failed publish keeps old sheet)
# ---------------------------------------------------------------------------


class ScheduleVersionStore:
    """In-memory monotonic schedule-sheet versions with an atomic active pointer.

    A publish gate may raise before the pointer is advanced, which guarantees that a
    failed 撤排发布 leaves retrieval serving the previous version.
    """

    def __init__(self, gate: PublishGate | None = None) -> None:
        self._lock = threading.RLock()
        self._versions: dict[int, ScheduleSheet] = {}
        self._active_version = 0
        self._gate = gate

    @property
    def active_version(self) -> int:
        return self._active_version

    @property
    def version_count(self) -> int:
        return len(self._versions)

    def set_gate(self, gate: PublishGate | None) -> None:
        self._gate = gate

    def active_sheet(self) -> ScheduleSheet | None:
        with self._lock:
            if self._active_version == 0:
                return None
            return self._versions.get(self._active_version)

    def get_version(self, version: int) -> ScheduleSheet | None:
        with self._lock:
            return self._versions.get(int(version))

    def list_versions(self) -> list[int]:
        with self._lock:
            return sorted(self._versions)

    def publish(
        self,
        sheet: ScheduleSheet,
        *,
        withdrawal_id: str | None = None,
        gate: PublishGate | None = None,
    ) -> int:
        """Validate via gate, then atomically allocate the next version and switch pointer."""
        active_gate = gate if gate is not None else self._gate
        if active_gate is not None:
            # Failure happens BEFORE any state mutation -> previous version stays active.
            active_gate(sheet, withdrawal_id=withdrawal_id)
        with self._lock:
            new_version = self._active_version + 1
            stamped = sheet.with_version(new_version, status="PUBLISHED")
            self._versions[new_version] = stamped
            self._active_version = new_version
            return new_version

    def reset(self) -> None:
        with self._lock:
            self._versions.clear()
            self._active_version = 0


# ---------------------------------------------------------------------------
# Idempotent withdrawal service
# ---------------------------------------------------------------------------


class ScheduleWithdrawalService:
    """Publishes schedule withdrawals (撤排) with version retention and exactly-once retry.

    * The retrieval path (``retrieve`` / ``active_sheet``) always reads the active published
      sheet, so a failed withdrawal publish keeps serving the previous 排期单.
    * ``withdrawal_id`` is the idempotency key: a successful withdrawal is recorded and every
      retry with the same id returns ``ALREADY_APPLIED`` without a second tombstone/version.
    * A failed attempt has no lasting effect: the revoker snapshot is restored and no version
      is allocated, so the same withdrawal id may be retried and then takes effect once.
    """

    def __init__(
        self,
        planner: SchedulePlannerService | None = None,
        revoker: AmpFaultRevokerService | None = None,
        store: ScheduleVersionStore | None = None,
        ledger: Any | None = None,
        publish_gate: PublishGate | PublishFailureGate | None = None,
    ) -> None:
        if planner is not None:
            self.planner = planner
            if revoker is not None:
                self.planner.revoker = revoker
            self.revoker = self.planner.revoker
        else:
            self.revoker = revoker or AmpFaultRevokerService()
            self.planner = SchedulePlannerService(revoker=self.revoker)
        self.store = store or ScheduleVersionStore(gate=publish_gate)
        self.ledger = ledger
        self._lock = threading.RLock()
        self._completed: dict[str, WithdrawalResult] = {}
        self._failed_attempts: dict[str, int] = {}

    # -- retrieval (always the last successfully published version) ------------

    def retrieve(self) -> ScheduleSheet | None:
        return self.store.active_sheet()

    def active_sheet(self) -> ScheduleSheet | None:
        return self.store.active_sheet()

    def search(self, request: SchedulePlanRequest | dict[str, Any] | None = None) -> ScheduleSheet | None:
        """Retrieve the active 排期单; if no version exists yet and a request is given,
        plan and publish an initial sheet."""
        active = self.store.active_sheet()
        if active is not None or request is None:
            return active
        return self.publish_initial(request)

    def publish_initial(self, request: SchedulePlanRequest | dict[str, Any]) -> ScheduleSheet:
        req = SchedulePlanRequest.from_dict(request) if isinstance(request, dict) else request
        sheet = self.planner.plan(req)
        version = self.store.publish(sheet)
        return self.store.get_version(version) or sheet.with_version(version)

    # -- withdrawal -----------------------------------------------------------

    def withdraw(self, command: ScheduleWithdrawalCommand | dict[str, Any]) -> WithdrawalResult:
        cmd = (
            ScheduleWithdrawalCommand.from_dict(command)
            if isinstance(command, dict)
            else command
        )
        wid = cmd.withdrawal_id
        with self._lock:
            completed = self._completed.get(wid)
            if completed is not None:
                # Same logical withdrawal retried: effect happens exactly once.
                return WithdrawalResult(
                    withdrawal_id=wid,
                    status=WITHDRAWAL_ALREADY_APPLIED,
                    applied_once=False,
                    replay=True,
                    version=completed.version,
                    sheet=completed.sheet,
                    reason_code=WITHDRAWAL_ALREADY_APPLIED,
                    fault_tombstone_id=completed.fault_tombstone_id,
                    attempts=completed.attempts + 1,
                    active_version_after=self.store.active_version,
                )

            snapshot = self.revoker.export_tombstones_dicts()
            registered_ids: list[str] = []
            try:
                if cmd.fault is not None:
                    fault_payload = self._fault_payload(cmd.fault, cmd)
                    batch = self.revoker.register_faults([fault_payload])
                    registered_ids = [t.tombstone_id for t in batch.applied_tombstones]
                    if batch.rejected_faults and not registered_ids:
                        rejected = batch.rejected_faults[0]
                        raise SchedulePublishError(
                            f"fault rejected: {rejected.get('reason_code')} "
                            f"{rejected.get('detail', '')}".strip(),
                            withdrawal_id=wid,
                        )
                elif cmd.tombstone_id:
                    # Withdrawal against an already-registered tombstone: verify it exists.
                    existing = next(
                        (t for t in self.revoker.export_tombstones_dicts()
                         if str(t.get("tombstone_id")) == cmd.tombstone_id),
                        None,
                    )
                    if existing is None:
                        raise SchedulePublishError(
                            f"tombstone not found: {cmd.tombstone_id}", withdrawal_id=wid
                        )

                req = self._build_replan_request(cmd)
                sheet = self.planner.plan(req)
                sheet = ScheduleSheet(
                    sheet_id=sheet.sheet_id,
                    request_id=sheet.request_id,
                    chamber_id=sheet.chamber_id,
                    window_start=sheet.window_start,
                    window_end=sheet.window_end,
                    duration_min=sheet.duration_min,
                    entries=sheet.entries,
                    decision=sheet.decision,
                    rejected_candidates=sheet.rejected_candidates,
                    version=0,
                    config_hash=sheet.config_hash,
                    status="DRAFT",
                    withdrawal_id=wid,
                    fault_digest=sheet.fault_digest,
                    generated_at=sheet.generated_at,
                    total_feasible_count=sheet.total_feasible_count,
                )
                version = self.store.publish(sheet, withdrawal_id=wid)
                published = self.store.get_version(version) or sheet.with_version(version)
            except Exception as exc:  # publish/validation failure: atomic retention
                self.revoker.load_snapshot(snapshot)
                self._failed_attempts[wid] = self._failed_attempts.get(wid, 0) + 1
                result = WithdrawalResult(
                    withdrawal_id=wid,
                    status="FAILED",
                    applied_once=False,
                    version=self.store.active_version or None,
                    sheet=self.store.active_sheet(),
                    reason_code=SCHEDULE_PUBLISH_FAILED,
                    fault_tombstone_id=registered_ids[0] if registered_ids else cmd.tombstone_id,
                    attempts=self._failed_attempts[wid],
                    error=f"{type(exc).__name__}: {exc}",
                    active_version_after=self.store.active_version,
                )
                if cmd.raise_on_failure:
                    raise SchedulePublishError(str(exc), withdrawal_id=wid) from exc
                return result

            result = WithdrawalResult(
                withdrawal_id=wid,
                status=WITHDRAWAL_APPLIED,
                applied_once=True,
                version=version,
                sheet=published,
                replay=False,
                reason_code=cmd.reason_code or WITHDRAWAL_APPLIED,
                fault_tombstone_id=registered_ids[0] if registered_ids else cmd.tombstone_id,
                attempts=self._failed_attempts.get(wid, 0) + 1,
                active_version_after=version,
            )
            self._completed[wid] = result
            if self.ledger is not None:
                try:
                    self.ledger.append_receipt(
                        action="REVOKE_PA_FAULT",
                        generation=version,
                        config_hash=published.config_hash or f"schedule-v{version}",
                        chamber_ids=[published.chamber_id] if published.chamber_id else [],
                        reason_code=cmd.reason_code or WITHDRAWAL_APPLIED,
                        detail={
                            "withdrawal_id": wid,
                            "schedule_version": version,
                            "fault_tombstone_id": result.fault_tombstone_id,
                            "decision": published.decision.decision,
                            "recommended_start_min": published.decision.recommended_start_min,
                            "recommended_end_min": published.decision.recommended_end_min,
                        },
                    )
                except Exception:
                    # Ledger failure must not undo an already published schedule version.
                    pass
            return result

    # -- helpers --------------------------------------------------------------

    def replay(self, withdrawal_id: str, command: ScheduleWithdrawalCommand | dict[str, Any] | None = None) -> WithdrawalResult:
        """Explicit retry entrypoint: same idempotency semantics as ``withdraw``."""
        if command is None:
            command = ScheduleWithdrawalCommand(withdrawal_id=withdrawal_id)
        if isinstance(command, dict):
            command = dict(command)
            command.setdefault("withdrawal_id", withdrawal_id)
        elif command.withdrawal_id != withdrawal_id:
            command = ScheduleWithdrawalCommand(
                withdrawal_id=withdrawal_id,
                chamber_id=command.chamber_id,
                reason_code=command.reason_code,
                fault=command.fault,
                tombstone_id=command.tombstone_id,
                request=command.request,
                sheet_id=command.sheet_id,
                note=command.note,
                raise_on_failure=command.raise_on_failure,
            )
        return self.withdraw(command)

    def completed_withdrawal_ids(self) -> list[str]:
        return sorted(self._completed)

    def failure_count(self, withdrawal_id: str) -> int:
        return self._failed_attempts.get(withdrawal_id, 0)

    @staticmethod
    def _fault_payload(fault: Any, cmd: ScheduleWithdrawalCommand) -> dict[str, Any]:
        if isinstance(fault, dict):
            payload = dict(fault)
        elif hasattr(fault, "to_dict"):
            payload = fault.to_dict()
        else:
            raise SchedulePublishError(f"unsupported fault payload: {type(fault)!r}", withdrawal_id=cmd.withdrawal_id)
        payload.setdefault("chamber_id", cmd.chamber_id)
        payload.setdefault("reason_code", cmd.reason_code)
        payload.setdefault("active", True)
        return payload

    @staticmethod
    def _build_replan_request(cmd: ScheduleWithdrawalCommand) -> SchedulePlanRequest:
        if isinstance(cmd.request, SchedulePlanRequest):
            return cmd.request
        if isinstance(cmd.request, dict):
            raw = dict(cmd.request)
            raw.setdefault("chamber_id", cmd.chamber_id)
            return SchedulePlanRequest.from_dict(raw)
        # Minimal request derived from the command itself.
        fault = cmd.fault if isinstance(cmd.fault, dict) else (cmd.fault.to_dict() if hasattr(cmd.fault, "to_dict") else {})
        window_start = fault.get("window_start") if isinstance(fault, dict) else None
        window_end = fault.get("window_end") if isinstance(fault, dict) else None
        return SchedulePlanRequest(
            request_id=f"SCHED-AFTER-{cmd.withdrawal_id}",
            chamber_id=cmd.chamber_id,
            window_start=int(window_start or 0),
            window_end=int(window_end or 1440),
            duration_min=int(fault.get("duration_min", 120)) if isinstance(fault, dict) else 120,
        )


# ---------------------------------------------------------------------------
# Module-level functional API (convenience / alternate import surface)
# ---------------------------------------------------------------------------


def plan_schedule(
    request: SchedulePlanRequest | dict[str, Any],
    revoker: AmpFaultRevokerService | None = None,
) -> ScheduleSheet:
    """One-shot planning with a fresh or supplied revoker service."""
    return SchedulePlannerService(revoker=revoker).plan(request)


def search_bookable_slots(
    window_start: int,
    window_end: int,
    duration_min: int,
    *,
    chamber_id: str = "",
    blockers: Iterable[ScheduleBlocker] = (),
    planned_start_min: int | None = None,
    candidate_slots: Iterable[tuple[int, int]] = (),
    changeovers: Iterable[ChangeoverArrangement] = (),
    revoker: AmpFaultRevokerService | None = None,
    top_k: int = 10,
) -> ScheduleSheet:
    """Functional shortcut for the core 档期检索 rule."""
    req = SchedulePlanRequest(
        chamber_id=chamber_id,
        window_start=window_start,
        window_end=window_end,
        duration_min=duration_min,
        planned_start_min=planned_start_min,
        candidate_slots=tuple(candidate_slots),
        changeovers=tuple(changeovers),
        extra_blockers=tuple(blockers),
        top_k=top_k,
    )
    return SchedulePlannerService(revoker=revoker).plan(req)


# ---------------------------------------------------------------------------
# Submodule-level naming aliases (so ``from ...schedule_planner.service import X``
# works under the alternate class names used by callers/tests)
# ---------------------------------------------------------------------------

SchedulePlanner = SchedulePlannerService
ScheduleSearchService = SchedulePlannerService
ScheduleSlotSearchService = SchedulePlannerService
ScheduleSheetPlanner = SchedulePlannerService
BookingSchedulePlanner = SchedulePlannerService
ChamberSchedulePlanner = SchedulePlannerService
BookingSlotPlanner = SchedulePlannerService
ScheduleAvailabilityService = SchedulePlannerService

SchedulePublishService = ScheduleWithdrawalService
ScheduleRevocationService = ScheduleWithdrawalService
ScheduleWithdrawalPublisher = ScheduleWithdrawalService
WithdrawalService = ScheduleWithdrawalService
ScheduleBookkeepingService = ScheduleWithdrawalService
ScheduleManager = ScheduleWithdrawalService
ScheduleRegistry = ScheduleWithdrawalService
ScheduleVersionManager = ScheduleWithdrawalService
WithdrawalManager = ScheduleWithdrawalService

SchedulePublisher = ScheduleVersionStore
ScheduleVersionedStore = ScheduleVersionStore
ScheduleSheetStore = ScheduleVersionStore
ScheduleVersionRegistry = ScheduleVersionStore
ScheduleSnapshotStore = ScheduleVersionStore
