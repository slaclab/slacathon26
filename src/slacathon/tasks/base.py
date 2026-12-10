from types import ModuleType
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel


# URIs exposed by every remote model service (relative to the model base URL).
MODEL_ENDPOINTS = {
    "health": "/health",
    "model_info": "/model/info",
    "model_inputs": "/inputs",
    "model_outputs": "/outputs",
    "predict": "/predict",
    "predict_batch": "/predict/batch",
}


class TaskInput(BaseModel):
    pass


class TaskResult(BaseModel):
    score: float
    solved: bool
    message: str
    evaltime: float


@runtime_checkable
class Task(Protocol):
    Input: type[BaseModel]
    Result: type[BaseModel]
    TASK_NAME: str
    INPUT_LABELS: list[str]
    BOUNDS: list[tuple[float, float]]
    TARGET: float
    MINIMIZE: bool
    FAILURE_SCORE: float
    MAX_VALIDATIONS_PER_USER: int

    OBJECTIVE_OUTPUT: str | None  # model output the score is derived from, if any

    # Optional run overrides (fall back to SLACATHON_MAX_VALIDATIONS_PER_RUN /
    # SLACATHON_RUN_TIMEOUT_SECONDS): MAX_VALIDATIONS_PER_RUN: int, RUN_TIMEOUT_SECONDS: int

    def validate(self, data: BaseModel) -> BaseModel:
        ...

    def info(self) -> dict[str, Any]:
        """Return public task description (inputs, bounds, objective, limits)."""
        ...


def _variables(payload: Any, list_key: str, dict_key: str) -> dict[str, dict]:
    """Normalize /inputs or /outputs payload to {name: {...attrs}}.

    Real service: {"<dict_key>": {name: {default, range, read_only, unit}}}.
    Legacy/fake:  {"<list_key>": [{name, min, max, default, unit}]}.
    """
    if not isinstance(payload, dict):
        return {}
    variables = payload.get(dict_key)
    if isinstance(variables, dict):
        return {str(k): dict(v) if isinstance(v, dict) else {} for k, v in variables.items()}
    items = payload.get(list_key)
    if isinstance(items, list):
        out: dict[str, dict] = {}
        for item in items:
            if isinstance(item, dict) and "name" in item:
                attrs = {k: v for k, v in item.items() if k != "name"}
                if "min" in attrs or "max" in attrs:
                    attrs.setdefault("range", [attrs.pop("min", None), attrs.pop("max", None)])
                out[str(item["name"])] = attrs
        return out
    return {}


def fetch_model_info(session: Any, base_url: str, timeout: float = 5.0) -> dict[str, Any]:
    """Collect /model/info, /inputs and /outputs of a model service into one dict.

    Never raises: each endpoint is fetched independently; failures are reported
    in "errors" and "available" is True only when all three succeeded.
    "inputs"/"outputs" are normalized to {name: {default, range, read_only, unit}}.
    """
    result: dict[str, Any] = {"url": base_url, "info": None, "inputs": None, "outputs": None}
    errors: dict[str, str] = {}
    for key, endpoint, normalize in (
        ("info", "model_info", None),
        ("inputs", "model_inputs", lambda p: _variables(p, "inputs", "input_variables")),
        ("outputs", "model_outputs", lambda p: _variables(p, "outputs", "output_variables")),
    ):
        try:
            resp = session.get(f"{base_url}{MODEL_ENDPOINTS[endpoint]}", timeout=timeout)
            resp.raise_for_status()
            payload = resp.json()
            result[key] = normalize(payload) if normalize else payload
        except Exception as e:  # network, HTTP or JSON error
            errors[key] = str(e)
    result["available"] = not errors
    result["errors"] = errors or None
    return result


def _first(d: Any, *keys: str) -> Any:
    if not isinstance(d, dict):
        return None
    for k in keys:
        if d.get(k) is not None:
            return d[k]
    return None


def model_info(module: ModuleType, session: Any, base_url: str) -> dict[str, Any]:
    """Task info for a model-backed task: base_info enriched with model service info."""
    model = fetch_model_info(session, base_url)
    info = base_info(module)

    version = _first(model.get("info"), "model_version", "version")
    if version is not None:
        info["model_version"] = str(version)

    variables = model.get("inputs") or {}
    for inp in info["inputs"]:
        attrs = variables.get(inp["name"])
        if isinstance(attrs, dict):
            if attrs.get("default") is not None:
                inp["default"] = float(attrs["default"])
            inp["unit"] = attrs.get("unit")
    info["input_schema"] = build_input_schema(info["inputs"])

    out_vars = model.get("outputs")
    if isinstance(out_vars, dict) and out_vars:
        info["outputs"] = [{"name": n, "unit": (a or {}).get("unit")} for n, a in out_vars.items()]

    info["model_url"] = base_url
    info["model"] = model
    return info


def build_input_schema(inputs: list[dict[str, Any]]) -> dict[str, Any]:
    """JSON schema for the task input object: one bounded number per tunable input."""
    props: dict[str, Any] = {}
    for inp in inputs:
        prop: dict[str, Any] = {"type": "number", "minimum": inp["min"], "maximum": inp["max"]}
        if inp.get("default") is not None:
            prop["default"] = inp["default"]
        if inp.get("unit") is not None:
            prop["unit"] = inp["unit"]
        props[inp["name"]] = prop
    return {
        "type": "object",
        "properties": props,
        "required": list(props),
        "additionalProperties": False,
    }


def _pydantic_defaults(model_cls: type[BaseModel]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, field in model_cls.model_fields.items():
        default = field.get_default(call_default_factory=True)
        if default is not None and default is not ...:
            out[name] = default
    return out


def base_info(module: ModuleType) -> dict[str, Any]:
    """Build the normalized task description from a task module's attributes."""
    labels = list(getattr(module, "INPUT_LABELS", []) or [])
    bounds = list(getattr(module, "BOUNDS", []) or [])
    defaults = _pydantic_defaults(module.Input)
    inputs = [
        {
            "name": name,
            "min": float(lo),
            "max": float(hi),
            "default": float(defaults[name]) if isinstance(defaults.get(name), (int, float)) else None,
            "unit": None,
        }
        for name, (lo, hi) in zip(labels, bounds)
    ]
    result_fields = [n for n in module.Result.model_fields if n not in TaskResult.model_fields]
    outputs = [{"name": n, "unit": None} for n in (result_fields or ["score"])]
    max_val = getattr(module, "MAX_VALIDATIONS_PER_USER", None)
    return {
        "id": module.__name__.rsplit(".", 1)[-1],
        "name": getattr(module, "TASK_NAME", None),
        "model_version": getattr(module, "MODEL_VERSION", None),
        "inputs": inputs,
        "outputs": outputs,
        "objective": {
            "target": getattr(module, "TARGET", None),
            "minimize": getattr(module, "MINIMIZE", None),
            "failure_score": getattr(module, "FAILURE_SCORE", None),
            "output": getattr(module, "OBJECTIVE_OUTPUT", None),
        },
        "limits": {"max_validations_per_user": max_val},
        # Legacy flat keys kept for existing clients.
        "parameter_labels": labels,
        "bounds": [[float(lo), float(hi)] for lo, hi in bounds],
        "target": getattr(module, "TARGET", None),
        "minimize": getattr(module, "MINIMIZE", None),
        "failure_score": getattr(module, "FAILURE_SCORE", None),
        "max_validations_per_user": max_val,
        "input_schema": build_input_schema(inputs),
        "result_schema": module.Result.model_json_schema(),
    }
