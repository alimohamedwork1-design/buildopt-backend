"""Spatial AI Core client for the BuildOpt backend (server-side only; stdlib only).

Scope: BACKTEST EVALUATION of classical forecasting baselines against recorded building metrics. This is deliberately NOT a live
prediction: app.services.live_data_service.get_energy_forecast keeps returning an empty forecast for live accounts because no
validated model with calibrated uncertainty exists. Learned forecasters (Chronos, TimesFM) are reported as unavailable, never replaced.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

PIPELINE = "buildopt_forecast"
MIN_POINTS = 48
MAX_POINTS = 20_000
RESPONSE_CAP = 4 * 1024 * 1024
HEX32 = re.compile(r"[0-9a-f]{32}")
REF_TTL_S = 24 * 3600


class SpatialCoreError(Exception):
    def __init__(self, code: str, status: int = 502):
        super().__init__(code)
        self.code = code
        self.status = status


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # a redirect could carry the bearer token elsewhere
        raise SpatialCoreError("spatial_core_redirect_denied")


class CoreClient:
    def __init__(self, base_url: str, token: str, timeout: float = 30.0):
        u = urlsplit(base_url or "")
        loopback = u.hostname in ("127.0.0.1", "localhost")
        if not base_url or not token or not 32 <= len(token) <= 512 or any(not 33 <= ord(c) <= 126 for c in token):
            raise SpatialCoreError("spatial_core_not_configured", 503)
        if u.scheme != "https" and not (u.scheme == "http" and loopback):
            raise SpatialCoreError("spatial_core_insecure_endpoint", 503)
        if u.username or u.password or u.query or u.fragment or u.path not in ("", "/"):
            raise SpatialCoreError("spatial_core_invalid_endpoint", 503)
        self.base = f"{u.scheme}://{u.netloc}"
        self._token = token
        self.timeout = timeout
        self._opener = build_opener(ProxyHandler({}) if loopback else ProxyHandler(), _NoRedirect())

    def _call(self, path: str, *, method: str = "GET", json_body: Any = None, raw: Optional[bytes] = None, cap: int = RESPONSE_CAP) -> Any:
        headers = {"Authorization": "Bearer " + self._token}
        data = None
        if json_body is not None:
            data, headers["Content-Type"] = json.dumps(json_body).encode(), "application/json"
        elif raw is not None:
            data, headers["Content-Type"] = raw, "application/octet-stream"
        try:
            with self._opener.open(Request(self.base + path, data=data, headers=headers, method=method), timeout=self.timeout) as r:
                body = r.read(cap + 1)
        except HTTPError as e:
            raise SpatialCoreError({403: "spatial_core_not_granted", 404: "spatial_core_not_found", 409: "spatial_core_conflict"}.get(e.code, "spatial_core_error"), 404 if e.code == 404 else 502)
        except (URLError, TimeoutError, OSError):
            raise SpatialCoreError("spatial_core_unreachable")  # no address, no token, no inner error text
        if len(body) > cap:
            raise SpatialCoreError("spatial_core_response_too_large")
        return json.loads(body)

    def upload(self, data: bytes) -> str:
        if not 0 < len(data) <= 16 * 1024 * 1024:
            raise SpatialCoreError("series_size_out_of_range", 422)
        ref = self._call("/v1/inputs", method="POST", raw=data)["input"]
        if not re.fullmatch(r"[0-9a-f]{64}", ref):
            raise SpatialCoreError("spatial_core_bad_reply")
        return ref

    def start(self, name: str, inputs: Dict[str, str], run_key: str, params: Optional[Dict[str, Dict[str, Any]]] = None) -> str:
        rid = self._call("/v1/pipelines", method="POST", json_body={"name": name, "inputs": inputs, "run_key": run_key, **({"params": params} if params else {})})["id"]
        if not HEX32.fullmatch(rid):
            raise SpatialCoreError("spatial_core_bad_reply")
        return rid

    def status(self, run_id: str) -> Dict[str, Any]:
        self._check(run_id)
        return self._call(f"/v1/pipelines/{run_id}")

    def cancel(self, run_id: str) -> str:
        self._check(run_id)
        return self._call(f"/v1/pipelines/{run_id}/cancel", method="POST", json_body={})["state"]

    def artifact_json(self, run_id: str, stage: str, name: str) -> Dict[str, Any]:
        self._check(run_id)
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,40}", stage) or not re.fullmatch(r"[A-Za-z0-9_./-]{1,200}", name) or ".." in name.split("/"):
            raise SpatialCoreError("invalid_identifier", 400)
        return self._call(f"/v1/pipelines/{run_id}/artifacts/{stage}/{name}")

    @staticmethod
    def _check(run_id: str) -> None:
        if not isinstance(run_id, str) or not HEX32.fullmatch(run_id):
            raise SpatialCoreError("invalid_identifier", 400)


# ---------------------------------------------------------------- series preparation (pure)
def metrics_to_csv(points: Sequence[Any], metric: Optional[str] = None) -> Dict[str, Any]:
    """MetricPoint-like objects (.timestamp datetime, .value float, .metric str) -> 't,v' CSV with t in seconds from the first sample.
    Refuses short, non-finite or mixed-metric input; duplicates are dropped (first wins), order is by time."""
    pts = [p for p in points if metric is None or p.metric == metric]
    names = {p.metric for p in pts}
    if len(names) != 1:
        raise SpatialCoreError("choose_exactly_one_metric", 422)
    rows: Dict[float, float] = {}
    for p in pts:
        ts = p.timestamp.timestamp() if isinstance(p.timestamp, datetime) else float(p.timestamp)
        if not (math.isfinite(ts) and math.isfinite(p.value)):
            raise SpatialCoreError("non_finite_value", 422)
        rows.setdefault(ts, float(p.value))
    ts_sorted = sorted(rows)
    if not MIN_POINTS <= len(ts_sorted) <= MAX_POINTS:
        raise SpatialCoreError("series_length_out_of_range", 422)
    t0 = ts_sorted[0]
    steps = sorted(b - a for a, b in zip(ts_sorted, ts_sorted[1:]))
    step = steps[len(steps) // 2]
    if step <= 0:
        raise SpatialCoreError("series_not_increasing", 422)
    csv = "t,v\n" + "\n".join(f"{t - t0:.3f},{rows[t]!r}" for t in ts_sorted)
    return {"csv": csv.encode(), "metric": next(iter(names)), "points": len(ts_sorted), "step_s": step, "start": t0}


# ---------------------------------------------------------------- signed run references (stateless ownership)
def _sig(secret: str, payload: bytes) -> str:
    return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()[:32]


def make_run_ref(secret: str, run_id: str, user_id: Optional[str], building_id: str, now: Optional[float] = None) -> str:
    payload = json.dumps({"r": run_id, "u": user_id or "", "b": building_id, "e": int((now or time.time()) + REF_TTL_S)}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=") + "." + _sig(secret, payload)


def open_run_ref(secret: str, ref: str, user_id: Optional[str], now: Optional[float] = None) -> Dict[str, str]:
    try:
        body, sig = ref.rsplit(".", 1)
        payload = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        d = json.loads(payload)
    except Exception:
        raise SpatialCoreError("invalid_run_ref", 400)
    if not hmac.compare_digest(sig, _sig(secret, payload)) or d.get("e", 0) < (now or time.time()) or d.get("u", "") != (user_id or "") or not HEX32.fullmatch(str(d.get("r", ""))):
        raise SpatialCoreError("run_not_found", 404)  # same answer for forged, expired and someone else's reference
    return {"run_id": d["r"], "building_id": d["b"]}


# ---------------------------------------------------------------- presentation
def start_evaluation(client: CoreClient, csv: Dict[str, Any], horizon_points: int, run_key: str) -> str:
    if not 1 <= horizon_points <= 500 or not re.fullmatch(r"[A-Za-z0-9_.:-]{8,64}", run_key):
        raise SpatialCoreError("invalid_request", 422)
    ref = client.upload(csv["csv"])
    step = float(csv["step_s"])
    ov = {"prep": {"step": step, "max_gap": 3 * step}, "baseline": {"horizon": horizon_points}, "evaluate": {"horizon": horizon_points}, "chronos": {"horizon": horizon_points}, "timesfm": {"horizon": horizon_points}}
    return client.start(PIPELINE, {"series": ref}, run_key, ov)


def present(client: CoreClient, run_id: str) -> Dict[str, Any]:
    """Public view of a run: state, labelled baselines + backtest evidence, learned models as unavailable. Never a live prediction."""
    st = client.status(run_id)
    stages = st.get("stages", {})
    learned = {k: {"state": stages[k]["state"], "reasons": stages[k].get("reasons", [])} for k in ("chronos", "timesfm") if k in stages}
    out: Dict[str, Any] = {"state": st["state"], "stages": {k: v["state"] for k, v in stages.items()}, "learned_models": learned, "baseline_only": True, "is_prediction": False,
                           "notice": "Backtest of classical baselines on recorded history. Not a validated live forecast; learned models are not available and were not substituted."}
    if st["state"] in ("partial", "succeeded"):
        out["evaluation"] = client.artifact_json(run_id, "evaluate", "evaluation.json")
        out["baseline_forecast"] = client.artifact_json(run_id, "baseline", "forecast.json")
        out["series_quality"] = client.artifact_json(run_id, "prep", "report.json")
    return out
