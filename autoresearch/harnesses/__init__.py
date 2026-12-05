"""Discovery and loading for `autoresearch` domain harness plugins."""

from __future__ import annotations

import importlib
import importlib.util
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
    for attr in vars(mod).values():
        if (
            isinstance(attr, type)
            and issubclass(attr, HarnessPlugin)
            and attr is not HarnessPlugin
        ):
            return attr()
    raise RuntimeError(
        f"Harness plugin module {source_desc} must define `get_harness() -> HarnessPlugin` "
        "or a concrete `HarnessPlugin` subclass."
    )


def load_harness(
    name_or_path: str = "robomme",
    *,
    harnesses_dir: pathlib.Path = HARNESSES_DIR,
) -> HarnessPlugin:
    """Load a domain harness by built-in name (`robomme`) or filesystem path to a plugin dir/`plugin.py`."""
    if isinstance(name_or_path, HarnessPlugin):
        return name_or_path

    raw = (name_or_path or "robomme").strip()
    cand_path = pathlib.Path(raw)
    if cand_path.exists():
        plugin_py = cand_path / "plugin.py" if cand_path.is_dir() else cand_path
        if not plugin_py.is_file():
            raise FileNotFoundError(f"Missing plugin.py in harness directory: {cand_path}")
        mod_name = f"_autoresearch_ext_harness_{plugin_py.parent.name}"
        spec = importlib.util.spec_from_file_location(mod_name, str(plugin_py))
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Cannot load harness spec from {plugin_py}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return _instantiate_from_module(mod, str(plugin_py))

    local_dir_plugin = pathlib.Path(harnesses_dir) / raw / "plugin.py"
    if harnesses_dir != HARNESSES_DIR and local_dir_plugin.is_file():
        return load_harness(str(local_dir_plugin.parent))

    if not raw.isidentifier():
        raise ValueError(
            f"Unknown harness {raw!r}; available built-in harnesses: {list_harnesses(harnesses_dir)}"
        )
    try:
        mod = importlib.import_module(f"autoresearch.harnesses.{raw}.plugin")
    except ModuleNotFoundError as exc:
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
