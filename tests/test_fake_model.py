import json
import math
from pathlib import Path

import requests

from slacathon.dev import fake_model
from slacathon.tasks import cuinj, fel


def test_fake_model_endpoints(fake_model_server):
    base = f"{fake_model_server}/cuinj"
    assert requests.get(f"{base}/health", timeout=5).json()["status"] == "ok"
    info = requests.get(f"{base}/model/info", timeout=5).json()
    assert info["model_version"] == "fake-0.1" and info["loaded"] is True
    assert info["input_names"] == cuinj.INPUT_LABELS

    inputs = requests.get(f"{base}/inputs", timeout=5).json()
    assert inputs["input_names"] == cuinj.INPUT_LABELS
    var = inputs["input_variables"][cuinj.INPUT_LABELS[0]]
    assert set(var) == {"default", "range", "read_only", "unit"}
    assert var["range"] == [float(cuinj.BOUNDS[0][0]), float(cuinj.BOUNDS[0][1])]

    outputs = requests.get(f"{base}/outputs", timeout=5).json()
    assert set(outputs["output_names"]) == {"norm_emit_x", "norm_emit_y"}
    assert set(outputs["output_variables"]) == {"norm_emit_x", "norm_emit_y"}

    one = requests.post(f"{base}/predict", json={"inputs": {}}, timeout=5).json()["outputs"]
    assert set(one) == {"norm_emit_x", "norm_emit_y"}

    batch = requests.post(f"{base}/predict/batch", json={"inputs": [{}, {}]}, timeout=5).json()["outputs"]
    assert len(batch) == 2


def test_fel_fixture_endpoints(fake_model_server):
    """fel replays the real ard-modeling-service payloads (lcls-fel-surrogate v22)."""
    base = f"{fake_model_server}/fel"
    fixture_dir = Path(fake_model.__file__).parent / "fixtures" / "fel"

    info = requests.get(f"{base}/model/info", timeout=5).json()
    assert info["model_name"] == "lcls-fel-surrogate"
    assert info["model_version"] == "22"
    assert info["run_id"] == "c38fa025a37b4ac0ba6fe84bd6144c18"
    assert len(info["input_names"]) == 341
    assert info["output_names"] == ["hxr_pulse_intensity"]

    inputs = requests.get(f"{base}/inputs", timeout=5).json()
    assert inputs == json.loads((fixture_dir / "inputs.json").read_text())
    assert set(fel.INPUT_LABELS) <= set(inputs["input_variables"])
    assert inputs["input_variables"]["QUAD:LI29:401:BCTRL"]["default"] == 13.422246932983398

    outputs = requests.get(f"{base}/outputs", timeout=5).json()
    assert outputs == {"output_names": ["hxr_pulse_intensity"],
                       "output_variables": {"hxr_pulse_intensity": {"unit": None}}}


def test_fake_model_rejects_bad_predict(fake_model_server):
    r = requests.post(f"{fake_model_server}/fel/predict", json={"inputs": [1]}, timeout=5)
    assert r.status_code == 422


def test_cuinj_validate_uses_fake():
    mid = {n: (lo + hi) / 2 for n, (lo, hi) in zip(cuinj.INPUT_LABELS, cuinj.BOUNDS)}
    res = cuinj.validate(cuinj.Input(**mid))
    assert math.isfinite(res.score) and res.score < cuinj.FAILURE_SCORE


def test_fel_validate_uses_fake():
    mid = {n: (lo + hi) / 2 for n, (lo, hi) in zip(fel.INPUT_LABELS, fel.BOUNDS)}
    res = fel.validate(fel.Input(**mid))
    assert res.solved and res.score < 0


def test_fake_model_failure_mode(monkeypatch):
    monkeypatch.setenv("FAKE_MODEL_FAIL", "1")
    res = fel.validate(fel.Input())
    assert res.score == fel.FAILURE_SCORE
    assert "service error" in res.message
