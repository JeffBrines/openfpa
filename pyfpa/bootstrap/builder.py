"""End-to-end FP&A forecast bootstrapping from a P&L CSV or archetype preset."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import pandas as pd
from pydantic import BaseModel, Field

from pyfpa.backtest.holdout import holdout_backtest
from pyfpa.backtest.score import ScoreResult
from pyfpa.bootstrap.archetypes import (
    ArchetypeName,
    config_from_archetype,
    get_archetype,
    steady_state_opening_balances,
)
from pyfpa.bootstrap.diagnostics import (
    CfoDiagnostic,
    ScenarioSummary,
    SensitivityDriver,
    build_scenario_band,
    rank_driver_sensitivities,
    run_cfo_diagnostics,
)
from pyfpa.bootstrap.ingest import (
    AccountClassification,
    MonthlyPL,
    classify_accounts,
    read_monthly_pl_csv,
)
from pyfpa.config.schemas import (
    Channel,
    DebtInstrument,
    EntityConfig,
    OpeningBalances,
    OpexLine,
    WorkingCapitalConfig,
)
from pyfpa.models.cashflow import cashflow_from_config

BootstrapSourceKind = Literal["monthly_pl", "single_period_pl", "archetype"]


class BootstrapAssumption(BaseModel):
    driver: str
    value: str
    basis: str
    confidence: Literal["high", "medium", "low"]


class BootstrapResult(BaseModel):
    business_name: str
    source_kind: BootstrapSourceKind
    archetype: ArchetypeName
    config: EntityConfig
    source_periods: list[str] = Field(default_factory=list)
    classifications: list[AccountClassification] = Field(default_factory=list)
    unclassified_accounts: list[AccountClassification] = Field(default_factory=list)
    reconciliation: dict[str, float] = Field(default_factory=dict)
    assumptions_inferred: list[BootstrapAssumption] = Field(default_factory=list)
    diagnostics: list[CfoDiagnostic] = Field(default_factory=list)
    sensitivities: list[SensitivityDriver] = Field(default_factory=list)
    top_questions: list[str] = Field(default_factory=list)
    scenarios: list[ScenarioSummary] = Field(default_factory=list)
    holdout_score: ScoreResult | None = None
    holdout_window: dict[str, list[str]] | None = None


def _unique_slug(raw: str, used: set[str], fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", raw.casefold()).strip("_")
    if not slug or slug == "total":
        slug = fallback
    candidate = slug
    suffix = 2
    while candidate in used:
        candidate = f"{slug}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def _next_month(period_yyyy_mm: str) -> str:
    return str(pd.Period(period_yyyy_mm, freq="M") + 1)


def _infer_seasonality(
    periods: list[str],
    monthly_values: list[float],
) -> tuple[list[float], bool]:
    """Infer 12-month calendar seasonality weights from observed monthly series.

    Returns ``(weights_12, full_year_observed)``. Unobserved calendar months are
    filled with the observed monthly mean rather than fabricated.
    """
    trailing_n = min(12, len(periods))
    buckets: dict[int, list[float]] = {m: [] for m in range(1, 13)}
    for p_str, val in zip(periods[-trailing_n:], monthly_values[-trailing_n:]):
        cal_month = pd.Period(p_str, freq="M").month
        buckets[cal_month].append(max(0.0, float(val)))

    observed_means = [
        sum(vals) / len(vals) for vals in buckets.values() if vals
    ]
    overall_mean = (sum(observed_means) / len(observed_means)) if observed_means else 1.0
    if overall_mean <= 0:
        return ([1.0] * 12, False)

    weights: list[float] = []
    full_year = True
    for month in range(1, 13):
        vals = buckets[month]
        if vals:
            raw_w = (sum(vals) / len(vals)) / overall_mean
            weights.append(round(max(0.05, raw_w), 4))
        else:
            full_year = False
            weights.append(1.0)
    return (weights, full_year)


def _derive_top_questions(
    diagnostics: list[CfoDiagnostic],
    sensitivities: list[SensitivityDriver],
    *,
    limit: int = 3,
) -> list[str]:
    questions: list[str] = []
    for diag in diagnostics:
        if diag.severity == "high" and len(questions) < limit:
            questions.append(f"[{diag.code}] {diag.action}")
    for sens in sensitivities:
        if len(questions) >= limit:
            break
        delta_sign = "-" if sens.cash_trough_delta < 0 else "+"
        questions.append(
            f"[{sens.driver}: {delta_sign}${abs(sens.cash_trough_delta):,.0f} cash trough impact] "
            f"{sens.confirm_question}"
        )
    return questions[:limit]


def _build_config_from_classified_pl(
    pl: MonthlyPL,
    classifications: list[AccountClassification],
    *,
    business_name: str,
    archetype: ArchetypeName,
    opening_cash: float,
    start_month: str | None,
    horizon_months: int,
    source_months: int,
    growth_rate: float | None,
    dso_days: float | None,
    dpo_days: float | None,
    dio_days: float | None,
    tax_rate: float | None,
    capex_monthly: float,
    debt_balance: float,
    debt_rate: float,
    debt_monthly_principal: float,
) -> tuple[EntityConfig, list[BootstrapAssumption], dict[str, float]]:
    preset = get_archetype(archetype)
    assumptions: list[BootstrapAssumption] = []

    if pl.is_monthly:
        n_periods = len(pl.periods)
        trailing_n = min(12, n_periods)
        slice_start = n_periods - trailing_n
        annualization = 12.0 / trailing_n
        resolved_start = start_month or _next_month(pl.periods[-1])
    else:
        if source_months < 1:
            raise ValueError("source_months must be at least 1")
        n_periods = 1
        trailing_n = 1
        slice_start = 0
        annualization = 12.0 / source_months
        resolved_start = start_month or "2026-01"

    def _trailing_series(account: str) -> list[float]:
        return pl.accounts[account][slice_start:]

    rev_items = [c for c in classifications if c.category == "revenue"]
    if not rev_items:
        raise ValueError("no revenue accounts could be classified from the P&L CSV")

    pos_rev_items = [c for c in rev_items if not c.is_contra_revenue and sum(_trailing_series(c.account)) > 0]
    contra_rev_items = [c for c in rev_items if c.is_contra_revenue or sum(_trailing_series(c.account)) <= 0]

    gross_pos_rev = sum(sum(_trailing_series(c.account)) for c in pos_rev_items)
    contra_total = sum(
        -abs(sum(_trailing_series(c.account))) if c.is_contra_revenue else sum(_trailing_series(c.account))
        for c in contra_rev_items
    )
    net_rev_trailing = gross_pos_rev + contra_total
    if net_rev_trailing <= 0:
        raise ValueError(f"net revenue from P&L must be positive, got {net_rev_trailing:.2f}")

    # Monthly consolidated net revenue for COGS/variable opex/growth inference
    monthly_net_rev = [0.0] * trailing_n
    for c in rev_items:
        vals = _trailing_series(c.account)
        for idx, v in enumerate(vals):
            monthly_net_rev[idx] += -abs(v) if c.is_contra_revenue else v

    # Growth rate inference: seasonality-neutral only when >=24 months exist
    if growth_rate is not None:
        resolved_growth = float(growth_rate)
        assumptions.append(
            BootstrapAssumption(
                driver="growth_rate",
                value=f"{resolved_growth:.1%}",
                basis="User-supplied override",
                confidence="high",
            )
        )
    elif pl.is_monthly and len(pl.periods) >= 24:
        full_rev = [0.0] * len(pl.periods)
        for c in rev_items:
            for idx, v in enumerate(pl.accounts[c.account]):
                full_rev[idx] += -abs(v) if c.is_contra_revenue else v
        prior_12 = sum(full_rev[-24:-12])
        last_12 = sum(full_rev[-12:])
        raw_g = ((last_12 - prior_12) / prior_12) if prior_12 > 0 else 0.0
        resolved_growth = round(max(-0.30, min(0.50, raw_g)), 4)
        assumptions.append(
            BootstrapAssumption(
                driver="growth_rate",
                value=f"{resolved_growth:.1%}",
                basis="Trailing 12m vs prior 12m YoY revenue (seasonality-neutral)",
                confidence="high",
            )
        )
    else:
        resolved_growth = 0.0
        assumptions.append(
            BootstrapAssumption(
                driver="growth_rate",
                value="0.0%",
                basis=(
                    "Conservative flat run-rate baseline; >=24 monthly periods required "
                    "for seasonality-neutral YoY growth inference"
                ),
                confidence="low",
            )
        )

    # COGS percentage
    cogs_items = [c for c in classifications if c.category == "cogs"]
    source_cogs_trailing = sum(abs(sum(_trailing_series(c.account))) for c in cogs_items)
    if cogs_items:
        cogs_pct = round(min(1.0, max(0.0, source_cogs_trailing / net_rev_trailing)), 6)
        assumptions.append(
            BootstrapAssumption(
                driver="cogs_pct",
                value=f"{cogs_pct:.1%}",
                basis=f"Empirical trailing COGS / Net Revenue ({len(cogs_items)} account(s))",
                confidence="high",
            )
        )
    else:
        cogs_pct = preset.default_cogs_pct
        assumptions.append(
            BootstrapAssumption(
                driver="cogs_pct",
                value=f"{cogs_pct:.1%}",
                basis=f"No COGS account found in P&L; seeded from {archetype} archetype default",
                confidence="low",
            )
        )

    # Build revenue channels (pro-rating contra-revenue cleanly so total ties out)
    contra_ratio = (net_rev_trailing / gross_pos_rev) if gross_pos_rev > 0 else 1.0
    used_channel_names: set[str] = set()
    channels: list[Channel] = []
    full_year_seasonality = False
    for c in pos_rev_items:
        ch_trailing = _trailing_series(c.account)
        ch_net_annual = round(sum(ch_trailing) * contra_ratio * annualization, 2)
        if pl.is_monthly and trailing_n >= 2:
            weights, full_year = _infer_seasonality(pl.periods[-trailing_n:], ch_trailing)
            full_year_seasonality = full_year_seasonality or full_year
        else:
            weights = list(preset.seasonality)
        channels.append(
            Channel(
                name=_unique_slug(c.account, used_channel_names, "revenue_channel"),
                annual_revenue=ch_net_annual,
                growth_rate=resolved_growth,
                seasonality=weights,
                cogs_pct=cogs_pct,
            )
        )

    if pl.is_monthly and trailing_n >= 2:
        assumptions.append(
            BootstrapAssumption(
                driver="seasonality",
                value="Empirical monthly curve" if full_year_seasonality else f"Partial empirical ({trailing_n}m observed, rest flat)",
                basis=f"Derived from {trailing_n} trailing monthly P&L periods",
                confidence="high" if full_year_seasonality else "medium",
            )
        )
    else:
        assumptions.append(
            BootstrapAssumption(
                driver="seasonality",
                value=f"{archetype} archetype curve",
                basis="Single-period P&L has no monthly breakdown; seeded from archetype preset",
                confidence="low",
            )
        )

    # Opex lines
    used_opex_names: set[str] = set()
    opex_lines: list[OpexLine] = []
    source_opex_trailing = 0.0
    for c in classifications:
        if c.category not in {"opex_fixed", "opex_variable"}:
            continue
        trailing_amt = abs(sum(_trailing_series(c.account)))
        source_opex_trailing += trailing_amt
        if trailing_amt == 0.0:
            continue
        slug = _unique_slug(c.account, used_opex_names, "opex_line")
        if c.category == "opex_variable":
            pct = round(trailing_amt / net_rev_trailing, 6)
            opex_lines.append(OpexLine(name=slug, kind="variable", pct_of_revenue=pct))
        else:
            monthly_amt = round((trailing_amt * annualization) / 12.0, 2)
            opex_lines.append(OpexLine(name=slug, kind="fixed", monthly_amount=monthly_amt))

    # D&A
    da_items = [c for c in classifications if c.category == "da"]
    source_da_trailing = sum(abs(sum(_trailing_series(c.account))) for c in da_items)
    da_monthly = round((source_da_trailing * annualization) / 12.0, 2)

    # Interest & optional debt schedule
    interest_items = [c for c in classifications if c.category == "interest"]
    source_interest_trailing = sum(abs(sum(_trailing_series(c.account))) for c in interest_items)
    debt: list[DebtInstrument] = []
    if debt_balance > 0:
        debt.append(
            DebtInstrument(
                name="primary_debt",
                kind="term_loan" if debt_monthly_principal > 0 else "loc",
                opening_balance=float(debt_balance),
                annual_rate=float(debt_rate),
                monthly_principal=float(debt_monthly_principal),
            )
        )

    # Working capital
    wc_dso = preset.dso_days if dso_days is None else float(dso_days)
    wc_dpo = preset.dpo_days if dpo_days is None else float(dpo_days)
    wc_dio = preset.dio_days if dio_days is None else float(dio_days)
    wc_source = (
        "User-supplied terms"
        if any(x is not None for x in (dso_days, dpo_days, dio_days))
        else f"Seeded from {archetype} archetype defaults (P&L has no balance sheet)"
    )
    assumptions.append(
        BootstrapAssumption(
            driver="working_capital",
            value=f"DSO {wc_dso:.0f}d / DPO {wc_dpo:.0f}d / DIO {wc_dio:.0f}d",
            basis=wc_source,
            confidence="high" if all(x is not None for x in (dso_days, dpo_days, dio_days)) else "low",
        )
    )

    resolved_tax = preset.tax_rate if tax_rate is None else float(tax_rate)
    draft = EntityConfig(
        name=business_name,
        start_month=resolved_start,
        horizon_months=horizon_months,
        tax_rate=resolved_tax,
        da_monthly=da_monthly,
        capex_monthly=float(capex_monthly),
        channels=channels,
        opex=opex_lines,
        debt=debt,
        working_capital=WorkingCapitalConfig(
            dso_days=wc_dso,
            dpo_days=wc_dpo,
            dio_days=wc_dio,
        ),
        opening_balances=OpeningBalances(cash=float(opening_cash)),
    )
    cfg = draft.model_copy(
        update={
            "opening_balances": steady_state_opening_balances(
                draft, opening_cash=float(opening_cash)
            )
        }
    )
    assumptions.append(
        BootstrapAssumption(
            driver="opening_working_capital",
            value=(
                f"AR ${cfg.opening_balances.ar:,.0f}, "
                f"AP ${cfg.opening_balances.ap:,.0f}, "
                f"Inv ${cfg.opening_balances.inventory:,.0f}"
            ),
            basis="Auto-seeded to month-1 steady state to prevent artificial month-1 WC seam",
            confidence="medium",
        )
    )

    unclassified_trailing = sum(
        abs(sum(_trailing_series(c.account)))
        for c in classifications
        if c.category == "unclassified"
    )
    model_base_rev = sum(ch.annual_revenue for ch in cfg.channels)
    model_base_cogs = sum(ch.annual_revenue * ch.cogs_pct for ch in cfg.channels)
    model_base_opex = sum(
        line.monthly_amount * 12.0 if line.kind == "fixed" else model_base_rev * line.pct_of_revenue
        for line in cfg.opex
    )
    reconciliation = {
        "trailing_periods_used": float(trailing_n),
        "annualization_factor": round(annualization, 4),
        "source_revenue_annualized": round(net_rev_trailing * annualization, 2),
        "model_base_revenue": round(model_base_rev, 2),
        "source_cogs_annualized": round(source_cogs_trailing * annualization, 2),
        "model_base_cogs": round(model_base_cogs, 2),
        "source_opex_annualized": round(source_opex_trailing * annualization, 2),
        "model_base_opex": round(model_base_opex, 2),
        "source_da_annualized": round(source_da_trailing * annualization, 2),
        "model_base_da": round(cfg.da_monthly * 12.0, 2),
        "source_interest_annualized": round(source_interest_trailing * annualization, 2),
        "unclassified_annualized": round(unclassified_trailing * annualization, 2),
    }
    return cfg, assumptions, reconciliation


def _run_day1_holdout(
    pl: MonthlyPL,
    classifications: list[AccountClassification],
    *,
    business_name: str,
    archetype: ArchetypeName,
    opening_cash: float,
    dso_days: float | None,
    dpo_days: float | None,
    dio_days: float | None,
    tax_rate: float | None,
) -> tuple[ScoreResult | None, dict[str, list[str]] | None]:
    """Run an out-of-sample Day-1 holdout backtest when >= 6 monthly periods exist."""
    if not pl.is_monthly or len(pl.periods) < 6:
        return None, None

    holdout = 3 if len(pl.periods) >= 9 else 2
    fit_periods = pl.periods[:-holdout]
    holdout_periods = pl.periods[-holdout:]

    actuals_by_period: dict[str, dict[str, float]] = {}
    for idx, period in enumerate(pl.periods):
        rev = sum(
            -abs(pl.accounts[c.account][idx]) if c.is_contra_revenue else pl.accounts[c.account][idx]
            for c in classifications
            if c.category == "revenue"
        )
        cogs = sum(abs(pl.accounts[c.account][idx]) for c in classifications if c.category == "cogs")
        opex = sum(
            abs(pl.accounts[c.account][idx])
            for c in classifications
            if c.category in {"opex_fixed", "opex_variable"}
        )
        gp = rev - cogs
        ebitda = gp - opex
        actuals_by_period[period] = {
            "revenue": rev,
            "gross_profit": gp,
            "ebitda": ebitda,
        }

    fit_pl = MonthlyPL(
        periods=fit_periods,
        is_monthly=True,
        accounts={acct: vals[: len(fit_periods)] for acct, vals in pl.accounts.items()},
    )
    fit_classifications = classify_accounts(fit_pl)

    def _build_fit_cfg(_fit_actuals: dict[str, dict[str, float]]) -> EntityConfig:
        cfg, _, _ = _build_config_from_classified_pl(
            fit_pl,
            fit_classifications,
            business_name=business_name,
            archetype=archetype,
            opening_cash=opening_cash,
            start_month=holdout_periods[0],
            horizon_months=holdout,
            source_months=len(fit_periods),
            growth_rate=0.0,
            dso_days=dso_days,
            dpo_days=dpo_days,
            dio_days=dio_days,
            tax_rate=tax_rate,
            capex_monthly=0.0,
            debt_balance=0.0,
            debt_rate=0.08,
            debt_monthly_principal=0.0,
        )
        return cfg

    try:
        score = holdout_backtest(
            actuals_by_period,
            _build_fit_cfg,
            holdout=holdout,
            score_lines=["revenue", "ebitda", "gross_margin"],
            weights={"ebitda": 0.45, "revenue": 0.35, "gross_margin": 0.20},
        )
    except ValueError:
        return None, None
    return score, {"fit_periods": fit_periods, "holdout_periods": holdout_periods}


def bootstrap_from_pl(
    pl_path: str | Path,
    *,
    business_name: str,
    archetype: ArchetypeName = "ecommerce",
    opening_cash: float = 0.0,
    start_month: str | None = None,
    horizon_months: int = 12,
    source_months: int = 12,
    growth_rate: float | None = None,
    dso_days: float | None = None,
    dpo_days: float | None = None,
    dio_days: float | None = None,
    tax_rate: float | None = None,
    capex_monthly: float = 0.0,
    debt_balance: float = 0.0,
    debt_rate: float = 0.08,
    debt_monthly_principal: float = 0.0,
) -> BootstrapResult:
    """Bootstrap a reconciled draft forecast, diagnostics, sensitivity ranking,
    scenario band, and Day-1 holdout backtest directly from a P&L CSV."""
    pl = read_monthly_pl_csv(pl_path)
    classifications = classify_accounts(pl)
    cfg, assumptions, reconciliation = _build_config_from_classified_pl(
        pl,
        classifications,
        business_name=business_name,
        archetype=archetype,
        opening_cash=opening_cash,
        start_month=start_month,
        horizon_months=horizon_months,
        source_months=source_months,
        growth_rate=growth_rate,
        dso_days=dso_days,
        dpo_days=dpo_days,
        dio_days=dio_days,
        tax_rate=tax_rate,
        capex_monthly=capex_monthly,
        debt_balance=debt_balance,
        debt_rate=debt_rate,
        debt_monthly_principal=debt_monthly_principal,
    )
    forecast = cashflow_from_config(cfg)
    diagnostics = run_cfo_diagnostics(
        cfg, forecast, monthly_pl=pl, classifications=classifications
    )
    sensitivities = rank_driver_sensitivities(cfg)
    scenarios = build_scenario_band(cfg)
    holdout_score, holdout_window = _run_day1_holdout(
        pl,
        classifications,
        business_name=business_name,
        archetype=archetype,
        opening_cash=opening_cash,
        dso_days=dso_days,
        dpo_days=dpo_days,
        dio_days=dio_days,
        tax_rate=tax_rate,
    )
    unclassified = [c for c in classifications if c.category == "unclassified"]
    return BootstrapResult(
        business_name=business_name,
        source_kind="monthly_pl" if pl.is_monthly else "single_period_pl",
        archetype=archetype,
        config=cfg,
        source_periods=list(pl.periods) if pl.is_monthly else [],
        classifications=classifications,
        unclassified_accounts=unclassified,
        reconciliation=reconciliation,
        assumptions_inferred=assumptions,
        diagnostics=diagnostics,
        sensitivities=sensitivities,
        top_questions=_derive_top_questions(diagnostics, sensitivities),
        scenarios=scenarios,
        holdout_score=holdout_score,
        holdout_window=holdout_window,
    )


def bootstrap_from_archetype(
    *,
    business_name: str,
    archetype: ArchetypeName,
    annual_revenue: float,
    monthly_fixed_opex: float,
    opening_cash: float,
    start_month: str = "2026-01",
    horizon_months: int = 12,
    gross_margin: float | None = None,
    growth_rate: float | None = None,
    variable_opex_pct: float | None = None,
    dso_days: float | None = None,
    dpo_days: float | None = None,
    dio_days: float | None = None,
    tax_rate: float | None = None,
    da_monthly: float = 0.0,
    capex_monthly: float = 0.0,
    debt_balance: float = 0.0,
    debt_rate: float = 0.08,
    debt_monthly_principal: float = 0.0,
) -> BootstrapResult:
    """Bootstrap a decision-ready Day-0 forecast from an archetype preset + 4 numbers."""
    preset = get_archetype(archetype)
    cfg = config_from_archetype(
        business_name=business_name,
        archetype=archetype,
        annual_revenue=annual_revenue,
        monthly_fixed_opex=monthly_fixed_opex,
        opening_cash=opening_cash,
        start_month=start_month,
        horizon_months=horizon_months,
        gross_margin=gross_margin,
        growth_rate=growth_rate,
        variable_opex_pct=variable_opex_pct,
        dso_days=dso_days,
        dpo_days=dpo_days,
        dio_days=dio_days,
        tax_rate=tax_rate,
        da_monthly=da_monthly,
        capex_monthly=capex_monthly,
        debt_balance=debt_balance,
        debt_rate=debt_rate,
        debt_monthly_principal=debt_monthly_principal,
    )
    forecast = cashflow_from_config(cfg)
    diagnostics = run_cfo_diagnostics(cfg, forecast)
    sensitivities = rank_driver_sensitivities(cfg)
    scenarios = build_scenario_band(cfg)
    assumptions = [
        BootstrapAssumption(
            driver="archetype",
            value=preset.label,
            basis=preset.description,
            confidence="medium",
        ),
        BootstrapAssumption(
            driver="cogs_pct",
            value=f"{cfg.channels[0].cogs_pct:.1%}",
            basis="User gross margin" if gross_margin is not None else f"{archetype} preset default",
            confidence="high" if gross_margin is not None else "low",
        ),
        BootstrapAssumption(
            driver="working_capital",
            value=(
                f"DSO {cfg.working_capital.dso_days:.0f}d / "
                f"DPO {cfg.working_capital.dpo_days:.0f}d / "
                f"DIO {cfg.working_capital.dio_days:.0f}d"
            ),
            basis=f"{archetype} preset defaults (auto-seeded to month-1 steady state)",
            confidence="low",
        ),
    ]
    return BootstrapResult(
        business_name=business_name,
        source_kind="archetype",
        archetype=archetype,
        config=cfg,
        assumptions_inferred=assumptions,
        diagnostics=diagnostics,
        sensitivities=sensitivities,
        top_questions=_derive_top_questions(diagnostics, sensitivities),
        scenarios=scenarios,
    )


from pyfpa.bootstrap.output import (  # noqa: F401
    render_bootstrap_briefing,
    write_bootstrap_workspace,
)
