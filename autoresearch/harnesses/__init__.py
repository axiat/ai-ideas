"""Discovery and loading for `autoresearch` domain harness plugins."""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import os
import pathlib
import sys
from typing import Any

from autoresearch.harnesses.base import HarnessPlugin, IterationVerdict, OutcomeVerdict

HARNESSES_DIR = pathlib.Path(__file__).resolve().parent

BACKEND_ALIASES: dict[str, str] = {
    "ssh": "ssh3",
    "ssh3": "ssh3",
    "ssh_remote": "ssh3",
    "colab": "colab_cli",
    "colab_cli": "colab_cli",
    "colab-cli": "colab_cli",
    "colab_drive": "colab_drive",
    "colab-drive": "colab_drive",
    "local": "local",
    "sandbox": "local",
}


def normalize_backend(backend: str) -> str:
    clean = (backend or "ssh3").strip().lower()
    if clean not in BACKEND_ALIASES:
        supported = ", ".join(sorted(set(BACKEND_ALIASES.values())))
        raise ValueError(f"Unsupported backend {backend!r}; expected one of: {supported}")
    return BACKEND_ALIASES[clean]


def list_harnesses(harnesses_dir: pathlib.Path = HARNESSES_DIR) -> list[str]:
    """List built-in harness plugin names under `autoresearch/harnesses/`."""
    found: list[str] = []
    for child in sorted(pathlib.Path(harnesses_dir).iterdir()):
        if child.is_dir() and (child / "plugin.py").is_file():
            found.append(child.name)
    return found


def _instantiate_from_module(mod: Any, source_desc: str) -> HarnessPlugin:
    factory = getattr(mod, "get_harness", None)
    if callable(factory):
        inst = factory()
        if isinstance(inst, HarnessPlugin):
            return inst
    subclasses: list[type[HarnessPlugin]] = [
        attr
        for attr in vars(mod).values()
        if (
            isinstance(attr, type)
            and issubclass(attr, HarnessPlugin)
            and attr is not HarnessPlugin
            and not inspect.isabstract(attr)
        )
    ]
    local_subclasses = [
        cls for cls in subclasses if getattr(cls, "__module__", None) == mod.__name__
    ]
    candidates = local_subclasses or subclasses
    if candidates:
        # Prefer leaf subclasses so importing a base plugin (e.g. RobommeHarnessPlugin)
        # never shadows a concrete subclass defined in the module.
        leaves = [
            cls
            for cls in candidates
            if not any(
                other is not cls and issubclass(other, cls) for other in candidates
            )
        ]
        chosen = leaves[0] if leaves else candidates[0]
        return chosen()
    raise RuntimeError(
        f"Harness plugin module {source_desc} must define `get_harness() -> HarnessPlugin` "
        "or a concrete `HarnessPlugin` subclass."
    )


def _load_plugin_file(plugin_py: pathlib.Path) -> HarnessPlugin:
    digest_tag = hex(abs(hash(str(plugin_py.resolve()))))[2:10]
    mod_name = f"_autoresearch_ext_harness_{plugin_py.parent.name}_{digest_tag}"
    spec = importlib.util.spec_from_file_location(mod_name, str(plugin_py))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load harness spec from {plugin_py}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return _instantiate_from_module(mod, str(plugin_py))


def load_harness(
    name_or_path: HarnessPlugin | str | os.PathLike[str] = "robomme",
    *,
    harnesses_dir: pathlib.Path = HARNESSES_DIR,
) -> HarnessPlugin:
    """Load a domain harness by built-in name (`robomme`) or filesystem path to a plugin dir/`plugin.py`."""
    if isinstance(name_or_path, HarnessPlugin):
        return name_or_path

    is_pathlike = isinstance(name_or_path, os.PathLike)
    raw = (os.fspath(name_or_path) if is_pathlike else (name_or_path or "robomme")).strip()
    looks_like_path = (
        is_pathlike
        or "/" in raw
        or "\\" in raw
        or raw.endswith(".py")
        or raw.startswith(".")
        or pathlib.Path(raw).is_absolute()
    )
    cand_path = pathlib.Path(raw)

    if looks_like_path:
        if not cand_path.exists():
            raise FileNotFoundError(f"Harness path does not exist: {cand_path}")
        plugin_py = cand_path / "plugin.py" if cand_path.is_dir() else cand_path
        if not plugin_py.is_file():
            raise FileNotFoundError(f"Missing plugin.py in harness directory: {cand_path}")
        return _load_plugin_file(plugin_py)

    local_dir_plugin = pathlib.Path(harnesses_dir) / raw / "plugin.py"
    if harnesses_dir != HARNESSES_DIR and local_dir_plugin.is_file():
        return _load_plugin_file(local_dir_plugin)

    if raw.isidentifier() and (HARNESSES_DIR / raw / "plugin.py").is_file():
        mod = importlib.import_module(f"autoresearch.harnesses.{raw}.plugin")
        return _instantiate_from_module(mod, f"autoresearch.harnesses.{raw}.plugin")

    if cand_path.exists():
        plugin_py = cand_path / "plugin.py" if cand_path.is_dir() else cand_path
        if not plugin_py.is_file():
            raise FileNotFoundError(f"Missing plugin.py in harness directory: {cand_path}")
        return _load_plugin_file(plugin_py)

    if not raw.isidentifier():
        raise ValueError(
            f"Unknown harness {raw!r}; available built-in harnesses: {list_harnesses(harnesses_dir)}"
        )
    expected_missing = {
        "autoresearch.harnesses",
        f"autoresearch.harnesses.{raw}",
        f"autoresearch.harnesses.{raw}.plugin",
    }
    try:
        mod = importlib.import_module(f"autoresearch.harnesses.{raw}.plugin")
    except ModuleNotFoundError as exc:
        if exc.name not in expected_missing:
            raise
        raise ValueError(
            f"Unknown harness {raw!r}; available built-in harnesses: {list_harnesses(harnesses_dir)}"
        ) from exc
    return _instantiate_from_module(mod, f"autoresearch.harnesses.{raw}.plugin")


__all__ = [
    "BACKEND_ALIASES",
    "HARNESSES_DIR",
    "HarnessPlugin",
    "IterationVerdict",
    "OutcomeVerdict",
    "list_harnesses",
    "load_harness",
    "normalize_backend",
]
