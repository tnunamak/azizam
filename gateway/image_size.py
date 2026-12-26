"""``WIDTHxHEIGHT``: the one reading of an OpenAI image ``size`` string, for every place that takes one."""
from __future__ import annotations

import re
from typing import Any
from collections.abc import Mapping

from gateway.manifests import validate_input_value

SIZE_REFUSAL = "size must be 'auto' or WIDTHxHEIGHT with positive integers"
_DIMENSIONS = re.compile(r"[0-9]+x[0-9]+")


def read_size(text: Any) -> tuple[int, int] | None | bool:
    """``WIDTHxHEIGHT`` in the spellings that worked before strict validation (``512X768``, ``512 x 768``).

    None: no size or ``auto``; False: not a size."""
    if text is None or text == "auto":
        return None
    normalized = re.sub(r"\s*[xX]\s*", "x", text.strip()) if isinstance(text, str) else ""
    if not _DIMENSIONS.fullmatch(normalized):
        return False
    try:
        width, height = (int(part) for part in normalized.split("x"))
    except ValueError:  # digits past Python's integer-text limit
        return False
    return (width, height) if width > 0 and height > 0 else False


def dimension_problem(manifest: Mapping[str, Any] | None, width: Any, height: Any, *, only_too_large: bool = False) -> str | None:
    """Validate only dimension constraints declared by the selected workflow; ``only_too_large`` leaves out all but the largest size."""
    inputs = (manifest or {}).get("inputs") or {}
    specs = [inputs.get(name) or {} for name in ("width", "height")]
    for name, value, spec in zip(("width", "height"), (width, height), specs):
        if value is None or not isinstance(spec, Mapping):
            continue
        checked = ("maximum",) if only_too_large else ("minimum", "maximum", "step", "offset")
        rules = {key: spec[key] for key in checked if key in spec}
        if not rules:
            continue
        reason = validate_input_value(name, value, {"type": "integer", **rules})
        if reason is None:
            continue
        maximum = spec.get("maximum")
        if isinstance(maximum, int) and isinstance(value, int) and value > maximum:
            maxima = []
            for side in specs:
                limit = side.get("maximum") if isinstance(side, Mapping) else None
                step = side.get("step") if isinstance(side, Mapping) else None
                offset = side.get("offset", 0) if isinstance(side, Mapping) else 0
                if isinstance(limit, int) and isinstance(step, int) and step > 0 and isinstance(offset, int):
                    limit -= (limit - offset) % step
                maxima.append(limit)
            if all(isinstance(limit, int) for limit in maxima):
                return f"This model makes pictures up to {maxima[0]} x {maxima[1]}. Ask for a smaller size."
            side = "wide" if name == "width" else "tall"
            return f"This model makes pictures up to {maximum} pixels {side}. Ask for a smaller size."
        return reason
    return None
