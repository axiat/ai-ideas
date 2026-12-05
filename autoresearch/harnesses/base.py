"""Pluggable domain harness interface for `autoresearch`."""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
import pathlib
from typing import Any


@dataclass(frozen=True)
class IterationVerdict:
    """Result of scoring a single inner-loop experiment execution."""

    ok: bool
    primary_score: float = 0.0
    early_stop: bool = False
    history_note: str = ""


@dataclass(frozen=True)
class OutcomeVerdict:
    """Stage-15 research decision across all completed inner-loop iterations."""

    decision: str  # "PROCEED" | "REFINE" | "PIVOT" | "ERROR"
    diagnosis: str
    primary_score: float | None = None
    gain_pct: float | None = None
    val_loss: float | None = None
    infer_ms: float | None = None
    peak_vram_mb: float | None = None
    extra_summary: dict[str, Any] = field(default_factory=dict)


class HarnessPlugin(abc.ABC):
    """Domain-specific experiment adapter plugged into the general `autoresearch` loop."""

    name: str
    default_theme: str
    default_goal: str
    default_query: str
    awr_theme_keywords: tuple[str, ...]
    editable_filename: str
    primary_metric: str
    metric_direction: str  # "maximize" | "minimize"
    eval_mode: str = "benchmark"

    @abc.abstractmethod
    def baseline_candidate_path(self) -> pathlib.Path:
        """Return path to the reference baseline implementation of `editable_filename`."""

    @abc.abstractmethod
    def coscientist_config_path(self) -> pathlib.Path:
        """Return path to the Co-Scientist TOML configuration for this domain."""

    @abc.abstractmethod
    def researchclaw_config_path(self, backend: str = "ssh3") -> pathlib.Path:
        """Return path to the AutoResearchClaw YAML configuration for `backend`."""

    @abc.abstractmethod
    def target_harness_label(self, backend: str = "ssh3") -> str:
        """Return canonical target harness path/URI recorded in briefs and empirical runs."""

    @abc.abstractmethod
    def target_repo_label(self, backend: str = "ssh3") -> str:
        """Return canonical target repository/runtime label for empirical memory writeback."""

    @abc.abstractmethod
    def build_synthesis_prompt(
        self,
        brief: dict[str, Any],
        baseline_code: str,
        feedback_block: str,
    ) -> str:
        """Construct the text-only code synthesis prompt for `agy acp`."""

    @abc.abstractmethod
    def validate_candidate_code(self, code: str) -> tuple[bool, str]:
        """Validate synthesized candidate code via AST / static invariants before execution."""

    def build_codex_audit_prompt(self, code: str, hypothesis_title: str) -> str:
        """Construct optional Codex static audit prompt."""
        return (
            f"Audit this Python module implementing {hypothesis_title!r}. "
            "Check interface compliance, shape/device safety, algorithmic efficiency, "
            "and numerical stability. Reply in <= 4 bullet lines starting with "
            "`PASS:`, `ISSUE:`, or `CRITICAL_ISSUE:`:\n\n"
            f"```python\n{code}\n```"
        )

    @abc.abstractmethod
    def stage_iteration_project(
        self,
        iter_dir: pathlib.Path,
        *,
        candidate_code: str,
        run_tag: str,
        backend: str,
        eval_options: dict[str, Any],
    ) -> dict[str, Any]:
        """Populate `iter_dir` with `editable_filename`, `main.py`, and any bundled assets."""

    @abc.abstractmethod
    def is_better_score(self, candidate: float, incumbent: float) -> bool:
        """Return True when `candidate` improves upon `incumbent` under `metric_direction`."""

    @abc.abstractmethod
    def score_iteration(
        self, iteration: int, metrics: dict[str, float]
    ) -> IterationVerdict:
        """Evaluate parsed sandbox metrics from one inner-loop iteration."""

    @abc.abstractmethod
    def decide_outcome(self, best_metrics: dict[str, float]) -> OutcomeVerdict:
        """Produce Stage-15 `PROCEED` / `REFINE` / `PIVOT` decision from `best_metrics`."""

    def customize_rc_config(
        self,
        rc_cfg: Any,
        backend: str,
        eval_options: dict[str, Any],
    ) -> Any:
        """Apply optional domain-specific runtime customizations (e.g. dataset staging)."""
        return rc_cfg

    def doctor_check(self, backend: str, rc_cfg: Any) -> dict[str, Any]:
        """Run optional domain-specific preflight checks for `doctor`."""
        return {"harness_ok": True, "detail": f"harness={self.name} backend={backend}"}

    def export_dataset_slice(
        self,
        *,
        dest_path: pathlib.Path | None = None,
        drive_root: str | pathlib.Path | None = None,
        account_hint: str = "",
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Export or stage a compact domain dataset slice for remote/Colab execution."""
        raise NotImplementedError(
            f"Harness {self.name!r} does not define a compact dataset slice exporter."
        )
