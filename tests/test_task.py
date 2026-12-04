import json
from pathlib import Path
from types import ModuleType

import pytest

from slacathon import task_loader
from slacathon.dev import fake_model
from slacathon.settings import settings
from slacathon.tasks import cuinj, fel, flat_beam

PUBLIC_KEYS = {
    "id", "module", "name", "status", "active", "model_version",
    "inputs", "outputs", "objective", "limits",
    "parameter_labels", "bounds", "target", "minimize", "failure_score",
    "max_validations_per_user", "input_schema", "result_schema",
}
INTERNAL_KEYS = {"model", "model_url", "info_expires_at"}


def _by_module(client):
    return {t["module"]: t for t in client.get("/task").json()}


def test_task_is_public_list_of_all_tasks(client):
    r = client.get("/task")  # no API key
    assert r.status_code == 200
    tasks = r.json()
    assert isinstance(tasks, list)
    modules = [t["module"] for t in tasks]
    assert {"cuinj", "fel", "flat_beam"} <= set(modules)
    assert "base" not in modules
    assert [t["id"] for t in tasks] == sorted(t["id"] for t in tasks)


def test_tasks_endpoint_removed(client):
    assert client.get("/tasks").status_code == 404


def test_task_item_shape_and_no_model_block(client):
    for name, module in (("cuinj", cuinj), ("fel", fel), ("flat_beam", flat_beam)):
        item = _by_module(client)[name]
        assert PUBLIC_KEYS <= set(item)
        assert not (INTERNAL_KEYS & set(item))
        assert item["status"] == "available"
        assert item["name"] == module.TASK_NAME
        # legacy keys equal module attrs
        assert item["parameter_labels"] == module.INPUT_LABELS
        assert item["bounds"] == [[float(lo), float(hi)] for lo, hi in module.BOUNDS]
        assert item["target"] == module.TARGET
        assert item["minimize"] == module.MINIMIZE
        assert item["max_validations_per_user"] == module.MAX_VALIDATIONS_PER_USER
        assert item["limits"] == {"max_validations_per_user": module.MAX_VALIDATIONS_PER_USER}
        # inputs mirror labels/bounds
        assert [i["name"] for i in item["inputs"]] == module.INPUT_LABELS
        assert [(i["min"], i["max"]) for i in item["inputs"]] == [tuple(map(float, b)) for b in module.BOUNDS]


def test_objective_from_module(client):
    tasks = _by_module(client)
    assert tasks["fel"]["objective"] == {
        "target": fel.TARGET, "minimize": fel.MINIMIZE,
        "failure_score": fel.FAILURE_SCORE, "output": "hxr_pulse_intensity",
    }
    assert tasks["cuinj"]["objective"]["output"] is None
    assert tasks["flat_beam"]["objective"]["output"] is None


def test_input_schema_has_bounds(client):
    for name, module in (("fel", fel), ("flat_beam", flat_beam)):
        schema = _by_module(client)[name]["input_schema"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert schema["required"] == module.INPUT_LABELS
        for label, (lo, hi) in zip(module.INPUT_LABELS, module.BOUNDS):
            prop = schema["properties"][label]
            assert prop["type"] == "number"
            assert prop["minimum"] == float(lo) and prop["maximum"] == float(hi)


def test_cuinj_enriched_from_synthetic_fake(client):
    item = _by_module(client)["cuinj"]
    assert item["model_version"] == "fake-0.1"
    for inp, (lo, hi) in zip(item["inputs"], cuinj.BOUNDS):  # fake default is mid-range
        assert inp["default"] == pytest.approx((float(lo) + float(hi)) / 2)
        assert inp["unit"] is None
    assert {o["name"] for o in item["outputs"]} == {"norm_emit_x", "norm_emit_y"}


def test_fel_task_reflects_real_model_info(client):
    """fel fake replays real lcls-fel-surrogate v22 payloads; /task must expose them."""
    fixture_dir = Path(fake_model.__file__).parent / "fixtures" / "fel"
    variables = json.loads((fixture_dir / "inputs.json").read_text())["input_variables"]

    item = _by_module(client)["fel"]
    assert "model" not in item
    assert item["model_version"] == "22"
    assert item["outputs"] == [{"name": "hxr_pulse_intensity", "unit": None}]
    assert item["objective"]["output"] == "hxr_pulse_intensity"

    assert [i["name"] for i in item["inputs"]] == fel.INPUT_LABELS
    for inp, (lo, hi) in zip(item["inputs"], fel.BOUNDS):
        real = variables[inp["name"]]
        assert inp["default"] == pytest.approx(real["default"])
        assert inp["unit"] == real["unit"]
        assert (inp["min"], inp["max"]) == (pytest.approx(float(lo)), pytest.approx(float(hi)))
        prop = item["input_schema"]["properties"][inp["name"]]
        assert prop["default"] == pytest.approx(real["default"])

    knob = next(i for i in item["inputs"] if i["name"] == "QUAD:LI29:401:BCTRL")
    assert knob["default"] == pytest.approx(13.422246932983398)
    assert (knob["min"], knob["max"]) == (pytest.approx(11.776640892028809), pytest.approx(14.72998332977295))


def test_code_task_defaults_from_pydantic(client):
    item = _by_module(client)["flat_beam"]
    assert item["model_version"] is None
    assert all(i["default"] == 0.0 for i in item["inputs"])
    assert item["outputs"] == [{"name": "score", "unit": None}]


def test_exactly_one_active_task(client):
    tasks = client.get("/task").json()
    active = [t["module"] for t in tasks if t["active"]]
    assert active == [settings.active_task.strip().lower()]


def test_check_task_module_requires_info():
    mod = ModuleType("slacathon.tasks.broken")
    for attr in task_loader.REQUIRED_ATTRS:
        if attr != "info":
            setattr(mod, attr, lambda *a: None)
    with pytest.raises(RuntimeError, match="'info'"):
        task_loader.check_task_module(mod, "broken")
