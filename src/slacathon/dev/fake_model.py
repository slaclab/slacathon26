"""Fake model service for local development and tests.

Mimics the remote model services used by tasks (e.g. cuinj, fel), mounting each
model under its own prefix and exposing the same URIs as the real service:

    GET  /<model>/health
    GET  /<model>/model/info
    GET  /<model>/inputs
    GET  /<model>/outputs
    POST /<model>/predict         {"inputs": {...}}   -> {"outputs": {...}}
    POST /<model>/predict/batch   {"inputs": [{...}]} -> {"outputs": [{...}]}

Outputs are deterministic smooth functions of the inputs (not physics).
Set FAKE_MODEL_FAIL=1 to make predict endpoints return 503.

The ``fel`` model serves the real ard-modeling-service payloads for
/model/info, /inputs and /outputs, captured in ``fixtures/fel/*.json``
(lcls-fel-surrogate v22, 341 input variables). ``cuinj`` is synthetic.

Run: python -m slacathon.dev.fake_model --host 0.0.0.0 --port 9000
"""

from __future__ import annotations

import argparse
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Body, FastAPI, HTTPException

FAKE_VERSION = "fake-0.1"
FIXTURES_DIR = Path(__file__).parent / "fixtures"


@dataclass(frozen=True)
class FakeModelSpec:
    name: str
    inputs: list[tuple[str, float, float]]
    outputs: list[str]
    compute: Callable[[float], dict[str, float]]
    # Raw payloads served verbatim for /model/info, /inputs, /outputs (keys:
    # "model_info", "inputs", "outputs"). Empty -> synthetic payloads.
    fixtures: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def from_fixtures(cls, name: str, compute: Callable[[float], dict[str, float]],
                      fixture_dir: Path | None = None) -> "FakeModelSpec":
        """Build a spec whose metadata endpoints replay captured real-service JSON."""
        d = (fixture_dir or FIXTURES_DIR) / name
        fixtures = {k: json.loads((d / f"{k}.json").read_text()) for k in ("model_info", "inputs", "outputs")}
        variables = fixtures["inputs"]["input_variables"]
        inputs = [(n, float(v["range"][0]), float(v["range"][1])) for n, v in variables.items()]
        return cls(name=name, inputs=inputs, outputs=list(fixtures["outputs"]["output_names"]),
                   compute=compute, fixtures=fixtures)

    def defaults(self) -> dict[str, float]:
        return {n: (lo + hi) / 2.0 for n, lo, hi in self.inputs}

    def distance(self, values: dict[str, Any]) -> float:
        """Mean squared normalized distance from the middle of the input ranges."""
        if not self.inputs:
            return 0.0
        total = 0.0
        for n, lo, hi in self.inputs:
            span = (hi - lo) or 1.0
            v = float(values.get(n, (lo + hi) / 2.0))
            total += ((v - (lo + hi) / 2.0) / span) ** 2
        return total / len(self.inputs)

    def predict(self, values: dict[str, Any]) -> dict[str, float]:
        return self.compute(self.distance(values))


def _selected(module_name: str) -> list[tuple[str, float, float]]:
    import importlib

    module = importlib.import_module(f"slacathon.tasks.{module_name}")
    return [(n, float(lo), float(hi)) for n, lo, hi in module.SELECTED]


def default_specs() -> dict[str, FakeModelSpec]:
    return {
        "cuinj": FakeModelSpec(
            name="cuinj",
            inputs=_selected("cuinj"),
            outputs=["norm_emit_x", "norm_emit_y"],
            compute=lambda d: {
                "norm_emit_x": 0.5e-6 * (1.0 + 4.0 * d),
                "norm_emit_y": 0.6e-6 * (1.0 + 4.0 * d),
            },
        ),
        "fel": FakeModelSpec.from_fixtures(
            "fel", compute=lambda d: {"hxr_pulse_intensity": 5.0 / (1.0 + 10.0 * d)},
        ),
    }


def _router(spec: FakeModelSpec) -> APIRouter:
    r = APIRouter(prefix=f"/{spec.name}")

    def _check_fail() -> None:
        if os.getenv("FAKE_MODEL_FAIL") == "1":
            raise HTTPException(status_code=503, detail="fake model failure")

    @r.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @r.get("/model/info")
    def model_info() -> dict:
        if "model_info" in spec.fixtures:
            return spec.fixtures["model_info"]
        return {
            "loaded": True,
            "model_name": f"fake-{spec.name}",
            "model_version": FAKE_VERSION,
            "run_id": f"fake-run-{spec.name}",
            "input_names": [n for n, _, _ in spec.inputs],
            "output_names": list(spec.outputs),
            "fake": True,
        }

    @r.get("/inputs")
    def inputs() -> dict:
        if "inputs" in spec.fixtures:
            return spec.fixtures["inputs"]
        return {
            "input_names": [n for n, _, _ in spec.inputs],
            "input_variables": {
                n: {"default": (lo + hi) / 2.0, "range": [lo, hi], "read_only": False, "unit": None}
                for n, lo, hi in spec.inputs
            },
        }

    @r.get("/outputs")
    def outputs() -> dict:
        if "outputs" in spec.fixtures:
            return spec.fixtures["outputs"]
        return {
            "output_names": list(spec.outputs),
            "output_variables": {n: {"unit": None} for n in spec.outputs},
        }

    @r.post("/predict")
    def predict(body: dict = Body(...)) -> dict:
        _check_fail()
        values = body.get("inputs")
        if not isinstance(values, dict):
            raise HTTPException(status_code=422, detail="'inputs' must be an object")
        return {"outputs": spec.predict(values)}

    @r.post("/predict/batch")
    def predict_batch(body: dict = Body(...)) -> dict:
        _check_fail()
        batch = body.get("inputs")
        if not isinstance(batch, list) or not all(isinstance(v, dict) for v in batch):
            raise HTTPException(status_code=422, detail="'inputs' must be a list of objects")
        return {"outputs": [spec.predict(v) for v in batch]}

    return r


def create_app(specs: dict[str, FakeModelSpec] | None = None) -> FastAPI:
    app = FastAPI(title="Fake model service")
    for spec in (specs or default_specs()).values():
        app.include_router(_router(spec))
    return app


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    args = parser.parse_args()
    uvicorn.run(create_app(), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
