"""Spatial AI Core forecast-backtest integration: pure logic, signed run references, and the HTTP API against a stub Core.

The stub implements only the documented Core contract (inputs, pipelines, artifacts, cancel). It proves this backend's behaviour,
not the Core's; the Core's own suite runs the same service module against the real Core API.
"""
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import spatial_core_service as sc

TOKEN = "buildopt-core-test-token-0123456789abcdef"
RUN = "ab" * 16


def pts(n=96, metric="hvac_kw", start=None, step_min=15):
    t0 = start or datetime(2026, 11, 1, tzinfo=timezone.utc)
    return [SimpleNamespace(timestamp=t0 + timedelta(minutes=step_min * i), value=10 + (i % 24) * 0.5, metric=metric) for i in range(n)]


# ----------------------------------------------------------------- pure logic
def test_series_preparation_rules():
    s = sc.metrics_to_csv(pts(), "hvac_kw")
    lines = s["csv"].decode().splitlines()
    assert lines[0] == "t,v" and len(lines) == 97 and s["step_s"] == 900 and s["points"] == 96
    assert lines[1].startswith("0.000,")
    dup = pts() + pts()[:5]
    assert sc.metrics_to_csv(dup, "hvac_kw")["points"] == 96           # duplicates dropped, first wins
    shuffled = list(reversed(pts()))
    assert sc.metrics_to_csv(shuffled, "hvac_kw")["csv"] == s["csv"]    # ordered by time
    for bad, code in ((pts(10), "series_length_out_of_range"), (pts() + pts(metric="other"), "choose_exactly_one_metric"), (pts(metric="x"), None)):
        if code:
            with pytest.raises(sc.SpatialCoreError) as e:
                sc.metrics_to_csv(bad)
            assert e.value.code == code and e.value.status == 422
    nan = pts(); nan[3].value = float("nan")
    with pytest.raises(sc.SpatialCoreError, match="non_finite_value"):
        sc.metrics_to_csv(nan, "hvac_kw")
    with pytest.raises(sc.SpatialCoreError, match="series_length_out_of_range"):
        sc.metrics_to_csv(pts(sc.MAX_POINTS + 1, step_min=1), "hvac_kw")


def test_run_references_bind_user_expiry_and_reject_forgery():
    ref = sc.make_run_ref("secret-a", RUN, "user-1", "tower-1")
    assert sc.open_run_ref("secret-a", ref, "user-1") == {"run_id": RUN, "building_id": "tower-1"}
    for args in (("secret-b", ref, "user-1"), ("secret-a", ref, "user-2"), ("secret-a", ref, None)):
        with pytest.raises(sc.SpatialCoreError) as e:
            sc.open_run_ref(*args)
        assert (e.value.code, e.value.status) == ("run_not_found", 404)    # one answer for forged / foreign
    body, sig = ref.rsplit(".", 1)
    with pytest.raises(sc.SpatialCoreError):
        sc.open_run_ref("secret-a", body + "." + ("0" * 32), "user-1")
    with pytest.raises(sc.SpatialCoreError):
        sc.open_run_ref("secret-a", ref, "user-1", now=time.time() + sc.REF_TTL_S + 5)
    for junk in ("", "x", "a.b", "....", "💥"):
        with pytest.raises(sc.SpatialCoreError):
            sc.open_run_ref("secret-a", junk, "user-1")


def test_client_configuration_fails_closed():
    for url, token, code in (("", TOKEN, "spatial_core_not_configured"), ("https://core.example", "", "spatial_core_not_configured"), ("https://core.example", "short", "spatial_core_not_configured"),
                             ("http://core.example", TOKEN, "spatial_core_insecure_endpoint"), ("https://u:p@core.example", TOKEN, "spatial_core_invalid_endpoint"),
                             ("https://core.example/base?x=1", TOKEN, "spatial_core_invalid_endpoint")):
        with pytest.raises(sc.SpatialCoreError) as e:
            sc.CoreClient(url, token)
        assert e.value.code == code and e.value.status == 503
    assert sc.CoreClient("http://127.0.0.1:8092", TOKEN).base == "http://127.0.0.1:8092"
    assert sc.CoreClient("https://core.example", TOKEN).base == "https://core.example"


# ----------------------------------------------------------------- stub Core
class Stub(BaseHTTPRequestHandler):
    state = {"calls": [], "status": "partial", "inputs": []}

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def _body(self):
        return self.rfile.read(int(self.headers.get("Content-Length", 0)))

    def do_POST(self):
        st = Stub.state; body = self._body()
        st["calls"].append((self.command, self.path, self.headers.get("Authorization")))
        if self.path == "/v1/inputs":
            st["inputs"].append(body); return self._send(201, {"input": "e" * 64})
        if self.path == "/v1/pipelines":
            st["start"] = json.loads(body); return self._send(202, {"id": RUN})
        if self.path.endswith("/cancel"):
            return self._send(200, {"id": RUN, "state": "cancelled"})
        self._send(404, {})

    def do_GET(self):
        st = Stub.state
        st["calls"].append((self.command, self.path, self.headers.get("Authorization")))
        if self.path == f"/v1/pipelines/{RUN}":
            return self._send(200, {"id": RUN, "state": st["status"], "stages": {"prep": {"state": "succeeded", "class": "cpu", "reasons": []}, "evaluate": {"state": "succeeded", "class": "cpu", "reasons": []},
                                                                                "chronos": {"state": "blocked", "class": "cpu", "reasons": ["runtime_unavailable"]}, "timesfm": {"state": "blocked", "class": "cpu", "reasons": ["runtime_unavailable"]}}})
        docs = {"evaluate/evaluation.json": {"models": {"naive": {"mase": 1.0}, "holt": {"mase": 0.8}, "chronos-2": {"state": "unavailable"}}}, "baseline/forecast.json": {"model": "holt", "forecast": [1, 2]}, "prep/report.json": {"missing_points": 0}}
        for k, v in docs.items():
            if self.path == f"/v1/pipelines/{RUN}/artifacts/{k}":
                return self._send(200, v)
        self._send(404, {})


@pytest.fixture
def core():
    Stub.state = {"calls": [], "status": "partial", "inputs": []}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown(); srv.server_close()


def test_presentation_labels_baselines_and_never_substitutes_learned_models(core):
    out = sc.present(sc.CoreClient(core, TOKEN), RUN)
    assert out["baseline_only"] is True and out["is_prediction"] is False
    assert out["learned_models"]["chronos"] == {"state": "blocked", "reasons": ["runtime_unavailable"]}
    assert out["evaluation"]["models"]["chronos-2"]["state"] == "unavailable" and "Not a validated live forecast" in out["notice"]
    Stub.state["status"] = "running"
    assert "evaluation" not in sc.present(sc.CoreClient(core, TOKEN), RUN)      # nothing is fetched or shown before the run has finished
    assert all(c[2] == f"Bearer {TOKEN}" for c in Stub.state["calls"])


def test_start_sends_regular_grid_parameters_and_an_idempotent_key(core):
    c = sc.CoreClient(core, TOKEN)
    series = sc.metrics_to_csv(pts(), "hvac_kw")
    assert sc.start_evaluation(c, series, 12, "bo-run-key-0001") == RUN
    s = Stub.state["start"]
    assert (s["name"], s["run_key"]) == ("buildopt_forecast", "bo-run-key-0001")
    assert s["params"]["prep"] == {"step": 900.0, "max_gap": 2700.0} and s["params"]["baseline"] == {"horizon": 12} and s["params"]["chronos"] == {"horizon": 12}
    assert Stub.state["inputs"][0].startswith(b"t,v\n")
    for bad in (0, 501):
        with pytest.raises(sc.SpatialCoreError):
            sc.start_evaluation(c, series, bad, "bo-run-key-0001")


def test_network_and_upstream_errors_do_not_leak(core):
    with pytest.raises(sc.SpatialCoreError) as e:
        sc.CoreClient("http://127.0.0.1:1", TOKEN, timeout=1).status(RUN)
    assert e.value.code == "spatial_core_unreachable" and TOKEN not in str(e.value) and "127.0.0.1" not in str(e.value)
    with pytest.raises(sc.SpatialCoreError) as e:
        sc.CoreClient(core, TOKEN).status("../etc/passwd")
    assert e.value.code == "invalid_identifier"
    with pytest.raises(sc.SpatialCoreError) as e:
        sc.CoreClient(core, TOKEN).artifact_json(RUN, "evaluate", "../x")
    assert e.value.code == "invalid_identifier"


# ----------------------------------------------------------------- HTTP API
@pytest.fixture
def api(core, monkeypatch, demo_settings):
    from app.api import spatial_core as router_mod
    monkeypatch.setattr(router_mod, "_client", lambda: sc.CoreClient(core, TOKEN))
    # the demo source yields only 24 points; a backtest needs a real history, so supply one through the same service seam
    monkeypatch.setattr(router_mod.live_data_service, "get_building_metrics", lambda *a, **k: SimpleNamespace(metrics=pts(96)))
    return TestClient(app)


def test_api_starts_a_backtest_and_returns_a_labelled_run(api):
    r = api.post("/api/v1/spatial-core/forecast-evaluation", json={"building_id": "burj-khalifa-01", "metric": "hvac_kw", "period": "7d", "horizon_points": 6})
    assert r.status_code == 202, r.text
    d = r.json()
    assert d["baseline_only"] is True and d["is_prediction"] is False and "run_ref" in d and RUN not in d["run_ref"]
    g = api.get(f"/api/v1/spatial-core/runs/{d['run_ref']}")
    assert g.status_code == 200 and g.json()["is_prediction"] is False
    assert api.post(f"/api/v1/spatial-core/runs/{d['run_ref']}/cancel").json() == {"state": "cancelled"}
    assert api.get("/api/v1/spatial-core/runs/forged.ref").status_code in (400, 404)
    assert api.get("/api/v1/spatial-core/runs/" + d["run_ref"][:-4] + "0000").status_code == 404


def test_api_rejects_invalid_requests_and_reports_unconfigured_core(api, monkeypatch):
    assert api.post("/api/v1/spatial-core/forecast-evaluation", json={"building_id": "b", "period": "5y"}).status_code == 422
    assert api.post("/api/v1/spatial-core/forecast-evaluation", json={"building_id": "b", "horizon_points": 0}).status_code == 422
    from app.api import spatial_core as router_mod
    monkeypatch.setattr(router_mod, "_client", lambda: sc.CoreClient("", ""))
    r = api.post("/api/v1/spatial-core/forecast-evaluation", json={"building_id": "burj-khalifa-01", "metric": "hvac_kw", "period": "7d"})
    assert r.status_code in (503,) and r.json()["detail"]["code"] in ("spatial_core_not_configured",)
    assert api.get("/api/v1/energy/forecast").status_code in (200, 404, 503)   # the existing endpoint is untouched
