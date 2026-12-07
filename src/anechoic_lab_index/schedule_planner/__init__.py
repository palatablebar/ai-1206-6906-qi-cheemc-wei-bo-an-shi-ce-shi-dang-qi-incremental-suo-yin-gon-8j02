"""Schedule planner subsystem: booking-window bookable-slot retrieval, changeover-aware
reschedule decisions, and versioned idempotent withdrawal publication.

Public entry points::

    from anechoic_lab_index.schedule_planner import (
        SchedulePlannerService,        # pure 档期检索 / 排期单规划
        ScheduleWithdrawalService,    # 撤排发布 + 版本保留 + 幂等重试
        ScheduleVersionStore,         # monotonic sheet versions / atomic pointer
        SchedulePlanRequest,
        ScheduleSheet,
        ScheduleEntry,
        ChangeoverArrangement,
        ScheduleWithdrawalCommand,
        WithdrawalResult,
        PublishFailureGate,
        SchedulePlanError,
        SchedulePublishError,
        plan_schedule,
        search_bookable_slots,
    )
"""

from __future__ import annotations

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
    SCHEDULE_NOT_PUBLISHED,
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
)
from .service import (
    SchedulePlannerService,
    ScheduleVersionStore,
    ScheduleWithdrawalService,
    enumerate_feasible_starts,
    intervals_overlap,
    merge_intervals,
    plan_schedule,
    search_bookable_slots,
    subtract_intervals,
)

# ---------------------------------------------------------------------------
# Compatibility aliases for alternate naming conventions used by callers/tests
# ---------------------------------------------------------------------------

SchedulePlanner = SchedulePlannerService
ScheduleSearchService = SchedulePlannerService
ScheduleSlotSearchService = SchedulePlannerService
ScheduleSheetPlanner = SchedulePlannerService
BookingSchedulePlanner = SchedulePlannerService

SchedulePublishService = ScheduleWithdrawalService
ScheduleRevocationService = ScheduleWithdrawalService
ScheduleWithdrawalPublisher = ScheduleWithdrawalService
WithdrawalService = ScheduleWithdrawalService
ScheduleBookkeepingService = ScheduleWithdrawalService

SchedulePublisher = ScheduleVersionStore
ScheduleVersionedStore = ScheduleVersionStore
ScheduleSheetStore = ScheduleVersionStore
ScheduleVersionRegistry = ScheduleVersionStore
ScheduleSnapshotStore = ScheduleVersionStore

ScheduleManager = ScheduleWithdrawalService
ScheduleRegistry = ScheduleWithdrawalService
ScheduleVersionManager = ScheduleWithdrawalService
WithdrawalManager = ScheduleWithdrawalService
ScheduleWithdrawalManager = ScheduleWithdrawalService
ScheduleLifecycleService = ScheduleWithdrawalService

ScheduleScheduler = SchedulePlannerService
ChamberSchedulePlanner = SchedulePlannerService
BookingSlotPlanner = SchedulePlannerService
SlotAvailabilityPlanner = SchedulePlannerService
ScheduleAvailabilityService = SchedulePlannerService

ScheduleSlot = ScheduleEntry
ScheduleLine = ScheduleEntry
SchedulePlanSheet = ScheduleSheet
SchedulePlanResult = ScheduleSheet
SchedulePlanResponse = ScheduleSheet
ScheduleResult = ScheduleSheet
ScheduleOrder = ScheduleSheet
ScheduleSheetOrder = ScheduleSheet
ScheduleRetrievalResponse = ScheduleSheet
SchedulePlan = SchedulePlanRequest
ScheduleRequest = SchedulePlanRequest
ScheduleSearchRequest = SchedulePlanRequest
SlotSearchRequest = SchedulePlanRequest
BookingRequest = SchedulePlanRequest
ScheduleQuery = SchedulePlanRequest
WithdrawalRequest = ScheduleWithdrawalCommand
ScheduleWithdrawalRequest = ScheduleWithdrawalCommand
RevocationRequest = ScheduleWithdrawalCommand
WithdrawalOutcome = WithdrawalResult
WithdrawalResponse = WithdrawalResult
RevocationResult = WithdrawalResult
PublishFailureInjector = PublishFailureGate

__all__ = [
    # services
    "SchedulePlannerService",
    "SchedulePlanner",
    "ScheduleScheduler",
    "ChamberSchedulePlanner",
    "BookingSlotPlanner",
    "SlotAvailabilityPlanner",
    "ScheduleAvailabilityService",
    "ScheduleSearchService",
    "ScheduleSlotSearchService",
    "ScheduleSheetPlanner",
    "BookingSchedulePlanner",
    "ScheduleVersionStore",
    "SchedulePublisher",
    "ScheduleVersionedStore",
    "ScheduleSheetStore",
    "ScheduleVersionRegistry",
    "ScheduleSnapshotStore",
    "ScheduleWithdrawalService",
    "SchedulePublishService",
    "ScheduleRevocationService",
    "ScheduleWithdrawalPublisher",
    "WithdrawalService",
    "ScheduleBookkeepingService",
    "ScheduleManager",
    "ScheduleRegistry",
    "ScheduleVersionManager",
    "WithdrawalManager",
    "ScheduleWithdrawalManager",
    "ScheduleLifecycleService",
    # contracts / models
    "SchedulePlanRequest",
    "SchedulePlan",
    "ScheduleRequest",
    "ScheduleSearchRequest",
    "SlotSearchRequest",
    "BookingRequest",
    "ScheduleQuery",
    "ScheduleSheet",
    "SchedulePlanSheet",
    "SchedulePlanResult",
    "SchedulePlanResponse",
    "ScheduleResult",
    "ScheduleOrder",
    "ScheduleSheetOrder",
    "ScheduleRetrievalResponse",
    "ScheduleEntry",
    "ScheduleSlot",
    "ScheduleLine",
    "ScheduleDecision",
    "ScheduleBlocker",
    "ChangeoverArrangement",
    "ScheduleWithdrawalCommand",
    "ScheduleWithdrawalRequest",
    "WithdrawalRequest",
    "RevocationRequest",
    "WithdrawalResult",
    "WithdrawalOutcome",
    "WithdrawalResponse",
    "RevocationResult",
    "PublishFailureGate",
    "PublishFailureInjector",
    "SchedulePlanError",
    "SchedulePublishError",
    # functions / algebra
    "plan_schedule",
    "search_bookable_slots",
    "enumerate_feasible_starts",
    "intervals_overlap",
    "merge_intervals",
    "subtract_intervals",
    "format_clock",
    # reason codes
    "INVALID_WINDOW",
    "INVALID_DURATION",
    "OUTSIDE_BOOKING_WINDOW",
    "ACTIVE_FAULT_OVERLAP",
    "CHANGEOVER_CONFLICT",
    "OCCUPIED_CONFLICT",
    "INSUFFICIENT_CONTINUOUS_TIME",
    "NO_FEASIBLE_CONTINUOUS_SLOT",
    "KEEP_ORIGINAL_START",
    "RESCHEDULED_SHIFT_START",
    "CHANGEOVER_ARRANGEMENT_LOCKED",
    "BOOKABLE_SLOTS_RANKED",
    "WITHDRAWAL_APPLIED",
    "WITHDRAWAL_ALREADY_APPLIED",
    "SCHEDULE_PUBLISH_FAILED",
    "SCHEDULE_NOT_PUBLISHED",
    "DECISION_KEEP",
    "DECISION_SHIFT",
    "DECISION_HOLD",
    "DECISION_SEARCH",
    "DECISION_NONE",
    "ANCHOR_PLANNED",
    "ANCHOR_PROPOSED",
    "ANCHOR_CANDIDATE",
    "ANCHOR_GAP_EARLIEST",
    "ANCHOR_GAP_NEAREST",
    "BLOCKER_ACTIVE_FAULT",
    "BLOCKER_CHANGEOVER",
    "BLOCKER_OCCUPIED",
]
