"""Compatibility alias package for ``anechoic_lab_index.schedule_planner``.

This package re-exports the single canonical implementation so callers/tests can
import the schedule planning and idempotent withdrawal API under this name.
``chamber_schedule_search.contracts`` and ``chamber_schedule_search.service`` resolve to the canonical submodules.
"""

from __future__ import annotations

import sys as _sys

from anechoic_lab_index import schedule_planner as _canonical

_sys.modules[__name__ + ".contracts"] = _canonical.contracts
_sys.modules[__name__ + ".service"] = _canonical.service

from anechoic_lab_index.schedule_planner import *  # noqa: E402,F401,F403
from anechoic_lab_index.schedule_planner import __all__ as _canonical_all  # noqa: E402

__all__ = list(_canonical_all)
