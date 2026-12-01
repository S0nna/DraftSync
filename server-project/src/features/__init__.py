"""Feature plugin registry and shared extraction entry point."""
from __future__ import annotations

import importlib
import pkgutil
from typing import Iterable

import polars as pl

REGISTRY = {}
for module_info in pkgutil.iter_modules(__path__):
    if module_info.name.startswith("_"):
        continue
    module = importlib.import_module(f"{__name__}.{module_info.name}")
    if callable(getattr(module, "extract", None)):
        REGISTRY[module_info.name] = module


def extract_features(
    df: pl.DataFrame,
    enabled: Iterable[str] | None = None,
) -> pl.DataFrame:
    names = list(enabled) if enabled is not None else list(REGISTRY)
    unknown = sorted(set(names) - set(REGISTRY))
    if unknown:
        raise ValueError(f"Unregistered feature plugins enabled: {unknown}")
    result = df
    for name in names:
        result = REGISTRY[name].extract(result)
    return result
