from __future__ import annotations

import math
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

from pyfpa.memory.experiments import ExperimentCheck
from pyfpa.research.objective import ResearchObjective


EpochStatus = Literal["generated", "evaluated", "discarded", "proposed", "promoted"]

#: Per-metric improvement is clamped to this magnitude before weighting.
#: Percent-of-champion improvement saturates at +/-100 percent, so no single
#: near-zero-baseline metric can dominate the weighted objective.
#: With min_improvement >= 0 and this clamp, the objective is bounded in
#: [-1 - complexity_penalty, 1].
IMPROVEMENT_CLAMP = 1.0


def _require_finite(value: float, label: str) -> None:
    if not math.isfinite(value):
        raise ValueError(f"{label} must be finite, got {value!r}")


class EpochEvaluation(BaseModel):
    champion_metrics: dict[str, float]
    challenger_metrics: dict[str, float]
    per_metric_improvement: dict[str, float]
    weighted_improvement: float
    complexity_cost: float
    objective_gain: float
    hard_checks_passed: bool
    regression_guard_passed: bool = True
    promotion_eligible: bool

    @model_validator(mode="after")
    def _validate_finite_numbers(self) -> "EpochEvaluation":
        for name, value in self.champion_metrics.items():
            _require_finite(value, f"champion metric {name!r}")
        for name, value in self.challenger_metrics.items():
            _require_finite(value, f"challenger metric {name!r}")
        for name, value in self.per_metric_improvement.items():
            _require_finite(value, f"per-metric improvement {name!r}")
        for field_name in ("weighted_improvement", "complexity_cost", "objective_gain"):
            _require_finite(getattr(self, field_name), field_name)
        return self


class ResearchEpoch(BaseModel):
    schema_version: int = 1
    epoch_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]*$")
    created: str
    status: EpochStatus = "generated"
    hypothesis: str
    champion_id: str
    challenger_id: str
    memory_sources: list[str] = Field(default_factory=list)
    files_changed: list[str] = Field(default_factory=list)
    training_periods: list[str] = Field(default_factory=list)
    holdout_periods: list[str] = Field(default_factory=list)
    checks: list[ExperimentCheck] = Field(default_factory=list)
    evaluation: EpochEvaluation | None = None
    notes: str = ""

    @model_validator(mode="after")
    def _evaluation_matches_status(self) -> "ResearchEpoch":
        if self.status != "generated" and self.evaluation is None:
            raise ValueError(f"{self.status} epochs require an evaluation")
        if self.status in {"proposed", "promoted"} and not self.evaluation.promotion_eligible:
            raise ValueError("only promotion-eligible epochs may be proposed or promoted")
        return self


def evaluate_challenger(
    objective: ResearchObjective,
    champion_metrics: dict[str, float],
    challenger_metrics: dict[str, float],
    checks: list[ExperimentCheck],
    *,
    champion_complexity: float = 0.0,
    challenger_complexity: float = 0.0,
) -> EpochEvaluation:
    """Compare a challenger to the champion under a company-specific objective."""
    missing = [
        metric.name
        for metric in objective.metrics
        if metric.name not in champion_metrics or metric.name not in challenger_metrics
    ]
    if missing:
        raise ValueError(f"missing objective metrics: {missing}")
    check_results = {check.name: check.result for check in checks}
    missing_checks = [name for name in objective.hard_checks if name not in check_results]
    if missing_checks:
        raise ValueError(f"missing hard checks: {missing_checks}")

    _require_finite(champion_complexity, "champion_complexity")
    _require_finite(challenger_complexity, "challenger_complexity")
    for name, value in champion_metrics.items():
        _require_finite(value, f"champion metric {name!r}")
    for name, value in challenger_metrics.items():
        _require_finite(value, f"challenger metric {name!r}")

    total_weight = sum(metric.weight for metric in objective.metrics)
    improvements: dict[str, float] = {}
    weighted = 0.0
    regression_guard_passed = True
    for metric in objective.metrics:
        champion = champion_metrics[metric.name]
        challenger = challenger_metrics[metric.name]
        if champion == 0:
            if challenger == 0:
                raw_improvement = 0.0
            elif metric.direction == "lower":
                raw_improvement = -1.0
            else:
                raw_improvement = 1.0
        else:
            denominator = abs(champion)
            if metric.direction == "lower":
                raw_improvement = (champion - challenger) / denominator
            else:
                raw_improvement = (challenger - champion) / denominator
        # The guard inspects the RAW improvement: the clamp below bounds the
        # score, but must not launder a catastrophic single-metric regression
        # into a passable aggregate.
        if (
            objective.max_metric_regression is not None
            and raw_improvement < -objective.max_metric_regression
        ):
            regression_guard_passed = False
        improvement = max(-IMPROVEMENT_CLAMP, min(IMPROVEMENT_CLAMP, raw_improvement))
        improvements[metric.name] = improvement
        weighted += (metric.weight / total_weight) * improvement

    complexity_cost = objective.complexity_penalty * max(
        0.0, challenger_complexity - champion_complexity
    )
    objective_gain = weighted - complexity_cost
    hard_checks_passed = all(
        check_results[name] == "pass" for name in objective.hard_checks
    )
    return EpochEvaluation(
        champion_metrics=champion_metrics,
        challenger_metrics=challenger_metrics,
        per_metric_improvement=improvements,
        weighted_improvement=weighted,
        complexity_cost=complexity_cost,
        objective_gain=objective_gain,
        hard_checks_passed=hard_checks_passed,
        regression_guard_passed=regression_guard_passed,
        promotion_eligible=(
            hard_checks_passed
            and regression_guard_passed
            and objective_gain >= objective.min_improvement
        ),
    )


def save_epoch(
    epoch: ResearchEpoch,
    directory: str | Path,
    *,
    overwrite: bool = False,
) -> Path:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{epoch.epoch_id}.epoch.yaml"
    if path.exists() and not overwrite:
        raise FileExistsError(f"research epoch already exists: {path}")
    path.write_text(yaml.safe_dump(epoch.model_dump(), sort_keys=False))
    return path


def load_epoch(path: str | Path) -> ResearchEpoch:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"research epoch not found: {path}")
    return ResearchEpoch.model_validate(yaml.safe_load(path.read_text()))


def load_epochs(directory: str | Path) -> list[ResearchEpoch]:
    directory = Path(directory)
    if not directory.exists():
        return []
    return [load_epoch(path) for path in sorted(directory.glob("*.epoch.yaml"))]
