import pytest

from pyfpa.memory.experiments import ExperimentCheck
from pyfpa.research.epochs import ResearchEpoch, evaluate_challenger
from pyfpa.research.objective import MetricObjective, ResearchObjective
from pyfpa.research.registry import (
    ModelRegistry,
    ModelVersion,
    load_model_registry,
    promote_challenger,
    register_challenger,
    save_model_registry,
)


def _epoch(challenger_id="model-v2", *, eligible=True):
    objective = ResearchObjective(
        metrics=[MetricObjective(name="cash_error", weight=1.0)],
        hard_checks=["reconcile"],
        min_improvement=0.05,
    )
    evaluation = evaluate_challenger(
        objective,
        {"cash_error": 0.20},
        {"cash_error": 0.10 if eligible else 0.195},
        [ExperimentCheck(name="reconcile", result="pass")],
    )
    return ResearchEpoch(
        epoch_id="epoch-1",
        created="2026-06-09",
        status="proposed" if eligible else "discarded",
        hypothesis="Improve collections timing",
        champion_id="model-v1",
        challenger_id=challenger_id,
        evaluation=evaluation,
    )


def test_register_and_promote_challenger_with_human_approval(tmp_path):
    champion = ModelVersion(model_id="model-v1", created="2026-01-01", artifact="model.py")
    challenger = ModelVersion(
        model_id="model-v2",
        created="2026-06-09",
        artifact="models/generated/collections.py",
        source_epoch="epoch-1",
    )
    registry = register_challenger(ModelRegistry(champion=champion), challenger)
    promoted = promote_challenger(
        registry,
        challenger_id="model-v2",
        epoch=_epoch(),
        approved_by="CFO",
        approved_at="2026-06-09",
    )

    assert promoted.champion == challenger
    assert promoted.retired == [champion]
    assert promoted.promotions[0].approved_by == "CFO"
    path = tmp_path / "registry.yaml"
    save_model_registry(promoted, path)
    assert load_model_registry(path) == promoted


def test_promotion_rejects_missing_approval_or_ineligible_epoch():
    challenger = ModelVersion(
        model_id="model-v2",
        created="2026-06-09",
        artifact="candidate.py",
        source_epoch="epoch-1",
    )
    registry = register_challenger(ModelRegistry(), challenger)
    with pytest.raises(ValueError, match="approved_by"):
        promote_challenger(
            registry,
            challenger_id="model-v2",
            epoch=_epoch(),
            approved_by="",
            approved_at="2026-06-09",
        )
    with pytest.raises(ValueError, match="promotion-eligible"):
        promote_challenger(
            registry,
            challenger_id="model-v2",
            epoch=_epoch(eligible=False),
            approved_by="CFO",
            approved_at="2026-06-09",
        )


def test_duplicate_model_id_rejected():
    version = ModelVersion(model_id="model-v1", created="2026-01-01", artifact="model.py")
    with pytest.raises(ValueError, match="already registered"):
        register_challenger(ModelRegistry(champion=version), version)


def _objective():
    return ResearchObjective(
        metrics=[MetricObjective(name="cash_error", weight=1.0)],
        hard_checks=["reconcile"],
        min_improvement=0.05,
    )


def _doctored_epoch() -> ResearchEpoch:
    """An epoch whose stored promotion_eligible=True but whose metrics do not support it.

    The improvement (2.5%) is below min_improvement (5%). The checks are present
    so the recompute can run; the verdict mismatch comes from the metrics alone.
    """
    from pyfpa.research.epochs import EpochEvaluation

    bad_eval = EpochEvaluation(
        champion_metrics={"cash_error": 0.20},
        challenger_metrics={"cash_error": 0.195},
        per_metric_improvement={"cash_error": 0.025},
        weighted_improvement=0.025,
        complexity_cost=0.0,
        objective_gain=0.025,
        hard_checks_passed=True,
        promotion_eligible=True,
    )
    return ResearchEpoch(
        epoch_id="epoch-1",
        created="2026-06-09",
        status="proposed",
        hypothesis="Doctored",
        champion_id="model-v1",
        challenger_id="model-v2",
        checks=[ExperimentCheck(name="reconcile", result="pass")],
        evaluation=bad_eval,
    )


def test_promote_with_objective_rejects_doctored_epoch():
    """A hand-edited epoch claiming eligibility is rejected when objective is provided."""
    champion = ModelVersion(model_id="model-v1", created="2026-01-01", artifact="model.py")
    challenger = ModelVersion(
        model_id="model-v2",
        created="2026-06-09",
        artifact="candidate.py",
        source_epoch="epoch-1",
    )
    registry = register_challenger(ModelRegistry(champion=champion), challenger)
    epoch = _doctored_epoch()

    with pytest.raises(ValueError, match="stored evaluation does not reproduce"):
        promote_challenger(
            registry,
            challenger_id="model-v2",
            epoch=epoch,
            approved_by="CFO",
            approved_at="2026-06-09",
            objective=_objective(),
        )


def test_promote_without_objective_trusts_stored_evaluation():
    """Without objective kwarg the existing behavior is preserved (stored flag trusted)."""
    champion = ModelVersion(model_id="model-v1", created="2026-01-01", artifact="model.py")
    challenger = ModelVersion(
        model_id="model-v2",
        created="2026-06-09",
        artifact="candidate.py",
        source_epoch="epoch-1",
    )
    registry = register_challenger(ModelRegistry(champion=champion), challenger)
    epoch = _doctored_epoch()

    promoted = promote_challenger(
        registry,
        challenger_id="model-v2",
        epoch=epoch,
        approved_by="CFO",
        approved_at="2026-06-09",
    )
    assert promoted.champion.model_id == "model-v2"


@pytest.mark.parametrize("pass_objective", [True, False])
def test_promote_rejects_outdated_champion_in_sequential_promotions(pass_objective):
    """Two challengers evaluated against A cannot both be promoted sequentially."""
    objective = ResearchObjective(
        metrics=[MetricObjective(name="cash_error", weight=1.0)],
        min_improvement=0.05,
        max_metric_regression=0.5,
    )

    def version(name: str, source_epoch: str | None = None) -> ModelVersion:
        return ModelVersion(
            model_id=name,
            created="2026-10-18",
            artifact=f"{name}.py",
            source_epoch=source_epoch,
        )

    def evaluated_against_a(name: str, error: float) -> ResearchEpoch:
        return ResearchEpoch(
            epoch_id=f"epoch-{name}",
            created="2026-10-18",
            status="proposed",
            hypothesis="Synthetic example",
            champion_id="a",
            challenger_id=name,
            evaluation=evaluate_challenger(
                objective,
                {"cash_error": 0.2},
                {"cash_error": error},
                [],
            ),
        )

    epoch_b = evaluated_against_a("b", 0.01)
    epoch_c = evaluated_against_a("c", 0.10)
    registry = ModelRegistry(champion=version("a"))
    for name in ("b", "c"):
        registry = register_challenger(registry, version(name, f"epoch-{name}"))

    kwargs = {"objective": objective} if pass_objective else {}
    registry = promote_challenger(
        registry,
        challenger_id="b",
        epoch=epoch_b,
        approved_by="reviewer",
        approved_at="2026-10-18",
        **kwargs,
    )
    assert registry.champion.model_id == "b"

    with pytest.raises(ValueError, match="does not match current registry champion"):
        promote_challenger(
            registry,
            challenger_id="c",
            epoch=epoch_c,
            approved_by="reviewer",
            approved_at="2026-10-18",
            **kwargs,
        )


def test_initial_promotion_requires_empty_epoch_champion_id():
    """When registry has no champion yet, initial promotion requires champion_id == ''."""
    objective = _objective()
    challenger = ModelVersion(
        model_id="model-v1",
        created="2026-10-18",
        artifact="model_v1.py",
        source_epoch="epoch-init",
    )
    registry = register_challenger(ModelRegistry(), challenger)
    evaluation = evaluate_challenger(
        objective,
        {"cash_error": 0.20},
        {"cash_error": 0.10},
        [ExperimentCheck(name="reconcile", result="pass")],
    )
    wrong_champion_epoch = ResearchEpoch(
        epoch_id="epoch-init",
        created="2026-10-18",
        status="proposed",
        hypothesis="Initial model",
        champion_id="ghost-champion",
        challenger_id="model-v1",
        checks=[ExperimentCheck(name="reconcile", result="pass")],
        evaluation=evaluation,
    )
    with pytest.raises(ValueError, match="registry has no champion"):
        promote_challenger(
            registry,
            challenger_id="model-v1",
            epoch=wrong_champion_epoch,
            approved_by="CFO",
            approved_at="2026-10-18",
            objective=objective,
        )

    initial_epoch = wrong_champion_epoch.model_copy(update={"champion_id": ""})
    promoted = promote_challenger(
        registry,
        challenger_id="model-v1",
        epoch=initial_epoch,
        approved_by="CFO",
        approved_at="2026-10-18",
        objective=objective,
    )
    assert promoted.champion.model_id == "model-v1"
    assert promoted.promotions[0].from_model == ""

