"""Engine Lab read endpoints (Phase 14.1, #96).

The dedicated accuracy surface: champion vs challengers, each with its latest
evaluation (rank IC / paired diff + CI / turnover / decision). Read-only — the
promote/retire writes live under /suggestions/variants/{slug}/....
"""

from __future__ import annotations

from fastapi import APIRouter, Query

from app.routers.suggestions import _decimal_to_jsonable
from app.services import variant_service

router = APIRouter(prefix="/engine-lab", tags=["engine-lab"])


@router.get("")
def get_engine_lab(direction: str = Query("buy", pattern="^(buy|sell)$")) -> dict:
    """Engine Lab summary for one direction (#96)."""
    return _decimal_to_jsonable(variant_service.engine_lab_summary(direction))
