"""Spatial AI Core: forecast BACKTEST evaluation for building metrics (additive; /energy/forecast is unchanged).

Classical baselines are scored against recorded history; learned models (Chronos, TimesFM) are reported as unavailable and are never
substituted. Responses are labelled baseline_only / is_prediction=false so they cannot be mistaken for a validated live forecast.
"""
import hashlib
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.config import get_settings
from app.deps.auth import UserContext
from app.deps.guards import assert_building_access, empty_no_building, require_module_enabled
from app.models.errors import ErrorCode, api_error
from app.services import live_data_service
from app.services import spatial_core_service as sc
from app.utils.arabic_utils import bilingual_error

router = APIRouter(prefix="/spatial-core", tags=["spatial-core"])

_MESSAGES = {
    "spatial_core_not_configured": ("The analysis service is not configured", "خدمة التحليل غير مفعلة"),
    "spatial_core_unreachable": ("The analysis service could not be reached", "تعذر الوصول إلى خدمة التحليل"),
    "spatial_core_not_granted": ("This analysis is not enabled for your account", "هذا التحليل غير مفعل لحسابك"),
    "series_length_out_of_range": ("Not enough recorded history for a backtest", "لا يوجد سجل كافٍ لإجراء الاختبار"),
    "choose_exactly_one_metric": ("Choose exactly one metric", "اختر مقياسًا واحدًا فقط"),
    "run_not_found": ("Run not found", "التشغيل غير موجود"),
}


def _http(e: sc.SpatialCoreError) -> HTTPException:
    en, ar = _MESSAGES.get(e.code, ("The analysis could not be completed", "تعذر إكمال التحليل"))
    return HTTPException(status_code=e.status, detail={**bilingual_error(en, ar), "code": e.code})


def _client() -> sc.CoreClient:
    s = get_settings()
    return sc.CoreClient(getattr(s, "spatial_core_url", ""), getattr(s, "spatial_core_token", ""))


class EvaluationRequest(BaseModel):
    building_id: str = Field(min_length=1, max_length=80)
    metric: Optional[str] = Field(default=None, max_length=80, description="metric name; required when the building has several")
    period: str = Field(default="7d", pattern=r"^(24h|7d|30d)$")
    horizon_points: int = Field(default=24, ge=1, le=500)


@router.post("/forecast-evaluation", status_code=202)
async def start_forecast_evaluation(body: EvaluationRequest, user: UserContext = Depends(require_module_enabled("energy"))) -> Dict[str, Any]:
    if user.is_live_account and not user.has_buildings:
        raise HTTPException(status_code=404, detail=empty_no_building())
    assert_building_access(user, body.building_id)
    metrics = live_data_service.get_building_metrics(body.building_id, body.period, user=user)
    if not metrics or not metrics.metrics:
        raise api_error(ErrorCode.NO_TELEMETRY, "No recorded metrics for this building", "لا توجد مقاييس مسجلة لهذا المبنى", status_code=503)
    try:
        series = sc.metrics_to_csv(metrics.metrics, body.metric)
        client = _client()
        # identical request over identical data maps to the same run (idempotent), scoped to the user
        key = "bo-" + hashlib.sha256(f"{user.user_id}|{body.building_id}|{series['metric']}|{body.horizon_points}|".encode() + series["csv"]).hexdigest()[:40]
        run_id = sc.start_evaluation(client, series, body.horizon_points, key)
    except sc.SpatialCoreError as e:
        raise _http(e)
    return {"run_ref": sc.make_run_ref(get_settings().secret_key, run_id, user.user_id, body.building_id), "metric": series["metric"], "points": series["points"],
            "step_seconds": series["step_s"], "simulated_data": user.allows_demo_data(), "baseline_only": True, "is_prediction": False}


def _open(run_ref: str, user: UserContext) -> Dict[str, str]:
    try:
        ref = sc.open_run_ref(get_settings().secret_key, run_ref, user.user_id)
    except sc.SpatialCoreError as e:
        raise _http(e)
    assert_building_access(user, ref["building_id"])  # access may have been revoked since the run started
    return ref


@router.get("/runs/{run_ref}")
async def get_run(run_ref: str, user: UserContext = Depends(require_module_enabled("energy"))) -> Dict[str, Any]:
    ref = _open(run_ref, user)
    try:
        return {**sc.present(_client(), ref["run_id"]), "simulated_data": user.allows_demo_data()}
    except sc.SpatialCoreError as e:
        raise _http(e)


@router.post("/runs/{run_ref}/cancel")
async def cancel_run(run_ref: str, user: UserContext = Depends(require_module_enabled("energy"))) -> Dict[str, str]:
    ref = _open(run_ref, user)
    try:
        return {"state": _client().cancel(ref["run_id"])}
    except sc.SpatialCoreError as e:
        raise _http(e)
