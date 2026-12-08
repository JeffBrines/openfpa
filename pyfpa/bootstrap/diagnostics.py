"""Executable CFO sanity checks, driver sensitivity ranking, and scenario bands."""
from __future__ import annotations

from statistics import median
from typing import Literal

import pandas as pd
from pydantic import BaseModel

from pyfpa.bootstrap.ingest import AccountClassification, MonthlyPL
from pyfpa.config.schemas import EntityConfig
from pyfpa.models.cashflow import cashflow_from_config

DiagnosticSeverity = Literal["high", "medium", "info"]


class CfoDiagnostic(BaseModel):
    code: str
    severity: DiagnosticSeverity
    title: str
    detail: str
    action: str


class SensitivityDriver(BaseModel):
    driver: str
    label: str
    perturbation: str
    cash_trough_delta: float
    ending_cash_delta: float
    ebitda_delta: float
    confirm_question: str


class ScenarioSummary(BaseModel):
    name: str
    assumptions: str
    revenue_total: float
    ebitda_total: float
    net_income_total: float
    free_cash_flow_total: float
    min_cash: float
    min_cash_month: str
    ending_cash: float


def _money(value: float) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.0f}"


def _latest_month_margin_spike(
    monthly_pl: MonthlyPL,
    classifications: list[AccountClassification],
) -> tuple[str, float, float] | None:
    """Detect an anomalous gross-margin spike in the latest period (often unposted COGS)."""
    if not monthly_pl.is_monthly or len(monthly_pl.periods) < 4:
        return None
    rev_accounts = [c for c in classifications if c.category == "revenue"]
    cogs_accounts = [c for c in classifications if c.category == "cogs"]
    if not rev_accounts or not cogs_accounts:
        return None

    margins: list[float] = []
    for idx in range(len(monthly_pl.periods)):
        rev = sum(
            -abs(monthly_pl.accounts[c.account][idx])
            if c.is_contra_revenue
            else monthly_pl.accounts[c.account][idx]
            for c in rev_accounts
        )
        cogs = sum(abs(monthly_pl.accounts[c.account][idx]) for c in cogs_accounts)
        if rev <= 0:
            return None
        margins.append((rev - cogs) / rev)

    trailing_med = median(margins[:-1])
    latest = margins[-1]
    if latest - trailing_med >= 0.08:
        return (monthly_pl.periods[-1], latest, trailing_med)
    return None


def run_cfo_diagnostics(
    cfg: EntityConfig,
    forecast: pd.DataFrame,
    *,
    monthly_pl: MonthlyPL | None = None,
    classifications: list[AccountClassification] | None = None,
) -> list[CfoDiagnostic]:
    """Run executable CFO judgment checks over a forecast and its source P&L."""
    diagnostics: list[CfoDiagnostic] = []
    classifications = classifications or []

    # 1. Unclassified accounts (never hide unmapped dollars)
    unclassified = [
        c for c in classifications if c.category == "unclassified" and c.total_amount != 0.0
    ]
    if unclassified:
        total_unmapped = sum(abs(c.total_amount) for c in unclassified)
        names = ", ".join(c.account for c in unclassified[:5])
        if len(unclassified) > 5:
            names += f" (+{len(unclassified) - 5} more)"
        diagnostics.append(
            CfoDiagnostic(
                code="unclassified_accounts",
                severity="high",
                title="Unclassified P&L accounts excluded from draft model",
                detail=(
                    f"{len(unclassified)} account(s) totaling {_money(total_unmapped)} "
                    f"({names}) did not match an accounting rule and were excluded."
                ),
                action="Map or explicitly ignore each account in .fpa/mappings/registry.yaml before relying on EBITDA or cash.",
            )
        )

    # 2. Latest-month gross margin jump (likely unposted COGS / unclosed period)
    if monthly_pl is not None and classifications:
        spike = _latest_month_margin_spike(monthly_pl, classifications)
        if spike is not None:
            period, latest_gm, med_gm = spike
            diagnostics.append(
                CfoDiagnostic(
                    code="margin_spike_unclosed",
                    severity="high",
                    title=f"Latest period ({period}) gross margin looks suspiciously high",
                    detail=(
                        f"{period} gross margin is {latest_gm:.1%} vs trailing median "
                        f"{med_gm:.1%} (+{(latest_gm - med_gm) * 100:.1f} pts). "
                        "Late COGS or accruals often make unclosed months look artificially profitable."
                    ),
                    action=f"Confirm {period} books are closed (COGS and inventory accruals posted) before anchoring forecasts on it.",
                )
            )

    # 3. Month-1 working-capital seam
    if len(forecast) >= 3:
        wc_m1 = abs(float(forecast["wc_cash_impact"].iloc[0]))
        wc_rest_med = median(abs(float(v)) for v in forecast["wc_cash_impact"].iloc[1:])
        rev_m1 = abs(float(forecast["revenue"].iloc[0]))
        if rev_m1 > 0 and wc_m1 > 0.20 * rev_m1 and wc_m1 > max(2.5 * wc_rest_med, 10_000.0):
            diagnostics.append(
                CfoDiagnostic(
                    code="wc_seam_month1",
                    severity="high",
                    title="Large month-1 working-capital cash swing detected",
                    detail=(
                        f"Month-1 working-capital cash impact is "
                        f"{_money(float(forecast['wc_cash_impact'].iloc[0]))} "
                        f"vs subsequent median {_money(wc_rest_med)}. "
                        "This usually indicates opening AR/AP/inventory do not match modeled DSO/DPO/DIO."
                    ),
                    action="Verify opening balance-sheet AR, AP, and inventory against real terms before treating month-1 cash as operating performance.",
                )
            )

    # 4. Unfinanced cash trough vs. structural operating burn
    min_cash = float(forecast["ending_cash"].min())
    min_idx = forecast["ending_cash"].idxmin()
    ebitda_total = float(forecast["ebitda"].sum())
    fcf_total = float(forecast["free_cash_flow"].sum())
    if min_cash < 0:
        recommended_line = round(abs(min_cash) * 1.2, -3)
        if ebitda_total > 0:
            diagnostics.append(
                CfoDiagnostic(
                    code="unfinanced_cash_trough",
                    severity="high",
                    title="Positive EBITDA but negative raw cash trough (needs liquidity facility)",
                    detail=(
                        f"Unfinanced cash troughs at {_money(min_cash)} in {min_idx} "
                        f"despite {_money(ebitda_total)} total EBITDA. "
                        "This is a working-capital or capex/debt timing gap, not insolvency."
                    ),
                    action=(
                        f"Size a credit line or liquidity buffer of at least {_money(recommended_line)} "
                        f"ahead of {min_idx}, or tighten DSO/DIO."
                    ),
                )
            )
        else:
            diagnostics.append(
                CfoDiagnostic(
                    code="operating_cash_burn",
                    severity="high",
                    title="Structural operating burn drives negative cash",
                    detail=(
                        f"Cash falls to {_money(min_cash)} in {min_idx} with negative EBITDA "
                        f"({_money(ebitda_total)})."
                    ),
                    action="Reduce fixed burn, improve gross margin, or plan financing well before cash turns negative.",
                )
            )
    else:
        # Thin liquidity buffer check
        avg_monthly_outflow = float((forecast["cogs"] + forecast["opex"]).mean())
        if avg_monthly_outflow > 0 and min_cash < avg_monthly_outflow:
            diagnostics.append(
                CfoDiagnostic(
                    code="thin_liquidity_buffer",
                    severity="medium",
                    title="Cash cushion drops below one month of operating disbursements",
                    detail=(
                        f"Minimum cash is {_money(min_cash)} in {min_idx}, below average "
                        f"monthly COGS + opex ({_money(avg_monthly_outflow)})."
                    ),
                    action="Stress-test downside collections timing and maintain at least 1-2 months of liquidity headroom.",
                )
            )

    # 5. EBITDA-to-FCF conversion gap
    if ebitda_total > 0 and fcf_total < 0.5 * ebitda_total:
        diagnostics.append(
            CfoDiagnostic(
                code="ebitda_cash_divergence",
                severity="medium",
                title="EBITDA is not converting cleanly into free cash flow",
                detail=(
                    f"Total EBITDA is {_money(ebitda_total)}, but free cash flow is "
                    f"{_money(fcf_total)} ({(fcf_total / ebitda_total):.0%} conversion). "
                    "Working-capital absorption, capex, interest, or taxes are consuming cash."
                ),
                action="Review working-capital days (DSO/DIO/DPO), capex, and interest service rather than managing to EBITDA alone.",
            )
        )

    # 6. Historical interest detected in P&L but no debt schedule configured
    interest_accounts = [
        c for c in classifications if c.category == "interest" and abs(c.total_amount) > 0
    ]
    if interest_accounts and not cfg.debt:
        total_int = sum(abs(c.total_amount) for c in interest_accounts)
        diagnostics.append(
            CfoDiagnostic(
                code="unmodeled_debt_service",
                severity="medium",
                title="Interest expense found in P&L, but no debt schedule is configured",
                detail=(
                    f"Source P&L contains {_money(total_int)} of interest expense, "
                    "but principal balance, interest rate, and amortization are not yet entered."
                ),
                action="Add existing debt balances, rates, and monthly principal payments so cash flow includes debt service.",
            )
        )

    return diagnostics


def _eval_deltas(base_df: pd.DataFrame, shocked_cfg: EntityConfig) -> tuple[float, float, float]:
    shocked_df = cashflow_from_config(shocked_cfg)
    trough_delta = float(shocked_df["ending_cash"].min() - base_df["ending_cash"].min())
    end_delta = float(shocked_df["ending_cash"].iloc[-1] - base_df["ending_cash"].iloc[-1])
    ebitda_delta = float(shocked_df["ebitda"].sum() - base_df["ebitda"].sum())
    return trough_delta, end_delta, ebitda_delta


def rank_driver_sensitivities(cfg: EntityConfig) -> list[SensitivityDriver]:
    """Rank key model drivers by their dollar impact on minimum cash (tornado analysis).

    Opening balances are held fixed during working-capital perturbations so the
    cash-flow transition shock of slower collections or higher inventory shows up
    realistically.
    """
    base_df = cashflow_from_config(cfg)
    results: list[SensitivityDriver] = []

    # 1. Revenue volume -10%
    rev_down = cfg.model_copy(
        update={
            "channels": [
                ch.model_copy(update={"annual_revenue": ch.annual_revenue * 0.90})
                for ch in cfg.channels
            ]
        }
    )
    td, ed, ebd = _eval_deltas(base_df, rev_down)
    results.append(
        SensitivityDriver(
            driver="annual_revenue",
            label="Revenue run-rate (-10%)",
            perturbation="-10% revenue volume",
            cash_trough_delta=round(td, 2),
            ending_cash_delta=round(ed, 2),
            ebitda_delta=round(ebd, 2),
            confirm_question="How confident are you in the top-line revenue run-rate and pipeline coverage for the next 12 months?",
        )
    )

    # 2. COGS % +5 pts
    cogs_up = cfg.model_copy(
        update={
            "channels": [
                ch.model_copy(update={"cogs_pct": min(1.0, ch.cogs_pct + 0.05)})
                for ch in cfg.channels
            ]
        }
    )
    td, ed, ebd = _eval_deltas(base_df, cogs_up)
    results.append(
        SensitivityDriver(
            driver="cogs_pct",
            label="Gross margin (-5 pts / COGS +5 pts)",
            perturbation="+5 pts COGS%",
            cash_trough_delta=round(td, 2),
            ending_cash_delta=round(ed, 2),
            ebitda_delta=round(ebd, 2),
            confirm_question="Are all direct delivery/COGS costs captured cleanly in gross margin, and are supplier costs or discounts shifting?",
        )
    )

    # 3. Fixed opex +10%
    if any(line.kind == "fixed" and line.monthly_amount > 0 for line in cfg.opex):
        opex_up = cfg.model_copy(
            update={
                "opex": [
                    line.model_copy(update={"monthly_amount": line.monthly_amount * 1.10})
                    if line.kind == "fixed"
                    else line
                    for line in cfg.opex
                ]
            }
        )
        td, ed, ebd = _eval_deltas(base_df, opex_up)
        results.append(
            SensitivityDriver(
                driver="fixed_opex",
                label="Fixed opex (+10%)",
                perturbation="+10% fixed monthly opex",
                cash_trough_delta=round(td, 2),
                ending_cash_delta=round(ed, 2),
                ebitda_delta=round(ebd, 2),
                confirm_question="Which planned hires, raises, or fixed commitments are NOT yet reflected in trailing monthly opex?",
            )
        )

    # 4. Variable opex +2 pts of revenue
    if any(line.kind == "variable" and line.pct_of_revenue > 0 for line in cfg.opex):
        var_lines = [line for line in cfg.opex if line.kind == "variable"]
        per_line_bump = 0.02 / len(var_lines)
        var_up = cfg.model_copy(
            update={
                "opex": [
                    line.model_copy(update={"pct_of_revenue": line.pct_of_revenue + per_line_bump})
                    if line.kind == "variable"
                    else line
                    for line in cfg.opex
                ]
            }
        )
        td, ed, ebd = _eval_deltas(base_df, var_up)
        results.append(
            SensitivityDriver(
                driver="variable_opex",
                label="Variable opex (+2 pts of rev)",
                perturbation="+2 pts variable opex %",
                cash_trough_delta=round(td, 2),
                ending_cash_delta=round(ed, 2),
                ebitda_delta=round(ebd, 2),
                confirm_question="Do marketing/commissions truly scale linearly with revenue, or are they capped/step-fixed?",
            )
        )

    # 5. DSO +15 days
    dso_up = cfg.model_copy(
        update={
            "working_capital": cfg.working_capital.model_copy(
                update={"dso_days": cfg.working_capital.dso_days + 15.0}
            )
        }
    )
    td, ed, ebd = _eval_deltas(base_df, dso_up)
    results.append(
        SensitivityDriver(
            driver="dso_days",
            label="Customer collections (DSO +15d)",
            perturbation="+15 days DSO",
            cash_trough_delta=round(td, 2),
            ending_cash_delta=round(ed, 2),
            ebitda_delta=round(ebd, 2),
            confirm_question="How many days do customers actually take to pay invoices (real collections, not just stated terms)?",
        )
    )

    # 6. DIO +15 days (when inventory is relevant)
    if cfg.working_capital.dio_days > 0:
        dio_up = cfg.model_copy(
            update={
                "working_capital": cfg.working_capital.model_copy(
                    update={"dio_days": cfg.working_capital.dio_days + 15.0}
                )
            }
        )
        td, ed, ebd = _eval_deltas(base_df, dio_up)
        results.append(
            SensitivityDriver(
                driver="dio_days",
                label="Inventory days (DIO +15d)",
                perturbation="+15 days DIO",
                cash_trough_delta=round(td, 2),
                ending_cash_delta=round(ed, 2),
                ebitda_delta=round(ebd, 2),
                confirm_question="How many weeks ahead of peak demand do you buy and pay for inventory?",
            )
        )

    # 7. DPO -15 days (when payables exist)
    if cfg.working_capital.dpo_days > 0:
        dpo_drop = min(15.0, cfg.working_capital.dpo_days)
        dpo_down = cfg.model_copy(
            update={
                "working_capital": cfg.working_capital.model_copy(
                    update={"dpo_days": cfg.working_capital.dpo_days - dpo_drop}
                )
            }
        )
        td, ed, ebd = _eval_deltas(base_df, dpo_down)
        results.append(
            SensitivityDriver(
                driver="dpo_days",
                label=f"Supplier payment terms (DPO -{dpo_drop:.0f}d)",
                perturbation=f"-{dpo_drop:.0f} days DPO",
                cash_trough_delta=round(td, 2),
                ending_cash_delta=round(ed, 2),
                ebitda_delta=round(ebd, 2),
                confirm_question="What actual payment terms do your key suppliers give you, and are any requiring prepayments?",
            )
        )

    # 8. Growth rate -10 pts (meaningful when horizon extends beyond 12 months)
    if cfg.horizon_months > 12:
        growth_down = cfg.model_copy(
            update={
                "channels": [
                    ch.model_copy(update={"growth_rate": max(-0.95, ch.growth_rate - 0.10)})
                    for ch in cfg.channels
                ]
            }
        )
        td, ed, ebd = _eval_deltas(base_df, growth_down)
        results.append(
            SensitivityDriver(
                driver="growth_rate",
                label="Annual growth (-10 pts)",
                perturbation="-10 pts YoY growth",
                cash_trough_delta=round(td, 2),
                ending_cash_delta=round(ed, 2),
                ebitda_delta=round(ebd, 2),
                confirm_question="What drives year-2 growth (price, new customers, expansion), and what breaks if growth slows 10 pts?",
            )
        )

    return sorted(
        results,
        key=lambda item: (abs(item.cash_trough_delta), abs(item.ebitda_delta)),
        reverse=True,
    )


def _summarize_scenario(name: str, assumptions: str, cfg: EntityConfig) -> ScenarioSummary:
    df = cashflow_from_config(cfg)
    min_idx = df["ending_cash"].idxmin()
    return ScenarioSummary(
        name=name,
        assumptions=assumptions,
        revenue_total=round(float(df["revenue"].sum()), 2),
        ebitda_total=round(float(df["ebitda"].sum()), 2),
        net_income_total=round(float(df["net_income"].sum()), 2),
        free_cash_flow_total=round(float(df["free_cash_flow"].sum()), 2),
        min_cash=round(float(df["ending_cash"].min()), 2),
        min_cash_month=str(min_idx),
        ending_cash=round(float(df["ending_cash"].iloc[-1]), 2),
    )


def build_scenario_band(cfg: EntityConfig) -> list[ScenarioSummary]:
    """Produce a 3-scenario (Base / Downside / Upside) decision band."""
    downside_cfg = cfg.model_copy(
        update={
            "channels": [
                ch.model_copy(
                    update={
                        "annual_revenue": ch.annual_revenue * 0.85,
                        "cogs_pct": min(1.0, ch.cogs_pct + 0.03),
                    }
                )
                for ch in cfg.channels
            ],
            "working_capital": cfg.working_capital.model_copy(
                update={"dso_days": cfg.working_capital.dso_days + 15.0}
            ),
        }
    )
    upside_cfg = cfg.model_copy(
        update={
            "channels": [
                ch.model_copy(
                    update={
                        "annual_revenue": ch.annual_revenue * 1.15,
                        "cogs_pct": max(0.0, ch.cogs_pct - 0.02),
                    }
                )
                for ch in cfg.channels
            ],
        }
    )
    return [
        _summarize_scenario("Base", "Bootstrapped baseline assumptions", cfg),
        _summarize_scenario(
            "Downside",
            "Revenue -15%, COGS +3 pts, DSO +15 days",
            downside_cfg,
        ),
        _summarize_scenario(
            "Upside",
            "Revenue +15%, COGS -2 pts",
            upside_cfg,
        ),
    ]
