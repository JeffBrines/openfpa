from pathlib import Path

import pytest

from pyfpa.bootstrap import (
    ARCHETYPES,
    bootstrap_from_archetype,
    bootstrap_from_pl,
    build_scenario_band,
    classify_accounts,
    config_from_archetype,
    parse_period_header,
    rank_driver_sensitivities,
    read_monthly_pl_csv,
    render_bootstrap_briefing,
    run_cfo_diagnostics,
    steady_state_opening_balances,
    write_bootstrap_workspace,
)
from pyfpa.memory.diagnostics import validate_workspace
from pyfpa.memory.intake import load_intake, record_intake_fact, save_intake
from pyfpa.models.cashflow import cashflow_from_config

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-01", "2026-01"),
        ("Jan 2026", "2026-01"),
        ("February 2026", "2026-02"),
        ("Mar-26", "2026-03"),
        ("04/2026", "2026-04"),
        ("Total", None),
        ("Amount", None),
    ],
)
def test_parse_period_header(raw, expected):
    assert parse_period_header(raw) == expected


def test_read_monthly_pl_csv_loads_ridgeline_monthly():
    pl = read_monthly_pl_csv(REPO_ROOT / "examples/ridgeline/quickbooks_pl_monthly.csv")
    assert pl.is_monthly is True
    assert len(pl.periods) == 12
    assert pl.periods[0] == "2026-01"
    assert pl.periods[-1] == "2026-12"
    assert sum(pl.accounts["D2C Product Revenue"]) == pytest.approx(3_240_000.0)


def test_read_monthly_pl_csv_rejects_mismatched_total_column(tmp_path):
    csv_path = tmp_path / "bad_total.csv"
    csv_path.write_text(
        "Account,Jan 2026,Feb 2026,Total\n"
        "Product Revenue,100,200,999\n"
    )
    with pytest.raises(ValueError, match="Total column.*does not match"):
        read_monthly_pl_csv(csv_path)


def test_read_monthly_pl_csv_rejects_blank_account_with_amount(tmp_path):
    csv_path = tmp_path / "blank_acct.csv"
    csv_path.write_text(
        "Account,Jan 2026,Feb 2026\n"
        "Product Revenue,100,200\n"
        "   ,,500\n"
    )
    with pytest.raises(ValueError, match="row 3.*missing 'Account'"):
        read_monthly_pl_csv(csv_path)


def test_classify_accounts_disambiguates_sales_opex_and_unclassified(tmp_path):
    csv_path = tmp_path / "mixed.csv"
    csv_path.write_text(
        "Account,Amount\n"
        "Subscription Revenue,1000000\n"
        "Discounts,(50000)\n"
        "Cost of Sales,200000\n"
        "Sales & Marketing,120000\n"
        "Sales Commissions,80000\n"
        "Payroll,400000\n"
        "Gross Profit,750000\n"
        "Mystery Widget Bucket,45000\n"
    )
    pl = read_monthly_pl_csv(csv_path)
    by_acct = {c.account: c for c in classify_accounts(pl)}

    assert by_acct["Subscription Revenue"].category == "revenue"
    assert by_acct["Discounts"].category == "revenue"
    assert by_acct["Discounts"].is_contra_revenue is True
    assert by_acct["Cost of Sales"].category == "cogs"
    assert by_acct["Sales & Marketing"].category == "opex_variable"
    assert by_acct["Sales Commissions"].category == "opex_variable"
    assert by_acct["Payroll"].category == "opex_fixed"
    assert by_acct["Gross Profit"].category == "ignored"
    assert by_acct["Mystery Widget Bucket"].category == "unclassified"


@pytest.mark.parametrize("archetype", list(ARCHETYPES))
def test_archetype_presets_produce_steady_state_month1_wc(archetype):
    cfg = config_from_archetype(
        business_name="Starter Co",
        archetype=archetype,
        annual_revenue=2_400_000,
        monthly_fixed_opex=80_000,
        opening_cash=300_000,
    )
    df = cashflow_from_config(cfg)
    assert len(df) == 12
    assert abs(float(df["wc_cash_impact"].iloc[0])) < 1.0
    recomputed = steady_state_opening_balances(cfg)
    assert recomputed == cfg.opening_balances


def test_cfo_diagnostics_catch_wc_seam_unclosed_margin_and_cash_trough(tmp_path):
    # 1. Month-1 WC seam + unfinanced trough
    cfg = config_from_archetype(
        business_name="Seam Co",
        archetype="manufacturing",
        annual_revenue=6_000_000,
        monthly_fixed_opex=100_000,
        opening_cash=50_000,
        dso_days=60,
        dio_days=90,
        dpo_days=20,
    )
    # Zero opening AR/AP/inventory to create a deliberate month-1 WC seam
    seam_cfg = cfg.model_copy(
        update={"opening_balances": cfg.opening_balances.model_copy(update={"ar": 0, "ap": 0, "inventory": 0})}
    )
    diags = run_cfo_diagnostics(seam_cfg, cashflow_from_config(seam_cfg))
    codes = {d.code for d in diags}
    assert "wc_seam_month1" in codes
    assert "unfinanced_cash_trough" in codes

    # 2. Unclosed latest month gross margin jump + unclassified account
    csv_path = tmp_path / "unclosed.csv"
    csv_path.write_text(
        "Account,2026-01,2026-02,2026-03,2026-04\n"
        "Product Revenue,100000,100000,100000,100000\n"
        "Cost of Goods Sold,50000,50000,50000,25000\n"
        "Payroll,30000,30000,30000,30000\n"
        "Mystery Item,5000,5000,5000,5000\n"
    )
    res = bootstrap_from_pl(csv_path, business_name="Unclosed Co", opening_cash=100_000)
    res_codes = {d.code for d in res.diagnostics}
    assert "margin_spike_unclosed" in res_codes
    assert "unclassified_accounts" in res_codes
    assert len(res.unclassified_accounts) == 1


def test_bootstrap_from_monthly_pl_reconciles_and_runs_day1_holdout():
    result = bootstrap_from_pl(
        REPO_ROOT / "examples/ridgeline/quickbooks_pl_monthly.csv",
        business_name="Ridgeline Chair Co.",
        archetype="ecommerce",
        opening_cash=350_000,
    )

    assert result.source_kind == "monthly_pl"
    assert len(result.source_periods) == 12
    assert len(result.config.channels) == 2
    assert result.config.start_month == "2027-01"
    # Refuses to infer secular growth from H2 vs H1 on 12 months of seasonal data
    assert all(ch.growth_rate == 0.0 for ch in result.config.channels)
    # Exact base-year reconciliation
    assert result.reconciliation["source_revenue_annualized"] == pytest.approx(6_000_000.0)
    assert result.reconciliation["model_base_revenue"] == pytest.approx(6_000_000.0)
    assert result.reconciliation["source_cogs_annualized"] == pytest.approx(2_940_000.0)
    assert result.reconciliation["model_base_cogs"] == pytest.approx(2_940_000.0)
    assert result.reconciliation["source_opex_annualized"] == pytest.approx(2_316_000.0)
    assert result.reconciliation["model_base_opex"] == pytest.approx(2_316_000.0)
    assert result.reconciliation["unclassified_annualized"] == 0.0

    # Empirical opex split: Marketing scales with revenue; Payroll/Rent/Software are fixed
    opex_by_name = {line.name: line for line in result.config.opex}
    assert opex_by_name["marketing_ads"].kind == "variable"
    assert opex_by_name["payroll"].kind == "fixed"

    # Day-1 holdout backtest populated cleanly
    assert result.holdout_score is not None
    assert result.holdout_window == {
        "fit_periods": [f"2026-{m:02d}" for m in range(1, 10)],
        "holdout_periods": ["2026-10", "2026-11", "2026-12"],
    }

    # Scenarios and sensitivities ordered cleanly
    scenarios = {s.name: s for s in result.scenarios}
    assert scenarios["Downside"].ebitda_total < scenarios["Base"].ebitda_total < scenarios["Upside"].ebitda_total
    sens = result.sensitivities
    assert len(sens) >= 4
    assert abs(sens[0].cash_trough_delta) >= abs(sens[1].cash_trough_delta)
    assert len(result.top_questions) == 3

    briefing = render_bootstrap_briefing(result)
    assert "Day-1 Out-of-Sample Holdout Backtest" in briefing
    assert "Scenario Band" in briefing
    assert "Driver Sensitivity Ranking" in briefing


def test_bootstrap_infers_seasonality_neutral_growth_from_24_months(tmp_path):
    # 24 months with 20% true YoY growth and strong seasonality
    months_y1 = [f"2025-{m:02d}" for m in range(1, 13)]
    months_y2 = [f"2026-{m:02d}" for m in range(1, 13)]
    seasonal = [80, 85, 95, 110, 130, 140, 125, 110, 95, 90, 85, 80]
    rev_y1 = [x * 1000 for x in seasonal]
    rev_y2 = [round(x * 1.20) for x in rev_y1]
    rev = rev_y1 + rev_y2
    cogs = [round(x * 0.40) for x in rev]
    payroll = [30_000] * 24

    header = "Account," + ",".join(months_y1 + months_y2)
    rows = [
        header,
        "Product Revenue," + ",".join(str(v) for v in rev),
        "Cost of Goods Sold," + ",".join(str(v) for v in cogs),
        "Payroll," + ",".join(str(v) for v in payroll),
    ]
    csv_path = tmp_path / "pl_24m.csv"
    csv_path.write_text("\n".join(rows) + "\n")

    result = bootstrap_from_pl(csv_path, business_name="Grow Co", opening_cash=200_000)
    assert result.config.channels[0].growth_rate == pytest.approx(0.20, abs=0.005)


def test_bootstrap_from_single_period_pl_and_archetype():
    res_pl = bootstrap_from_pl(
        REPO_ROOT / "examples/ridgeline/quickbooks_pl_sample.csv",
        business_name="Ridgeline Single",
        archetype="ecommerce",
        opening_cash=250_000,
    )
    assert res_pl.source_kind == "single_period_pl"
    assert res_pl.holdout_score is None
    assert res_pl.reconciliation["model_base_revenue"] == pytest.approx(6_000_000.0)

    res_arch = bootstrap_from_archetype(
        business_name="Cloud Co",
        archetype="saas",
        annual_revenue=2_400_000,
        monthly_fixed_opex=130_000,
        gross_margin=0.80,
        opening_cash=500_000,
    )
    assert res_arch.source_kind == "archetype"
    assert len(build_scenario_band(res_arch.config)) == 3
    assert len(rank_driver_sensitivities(res_arch.config)) >= 3


def test_write_bootstrap_workspace_verifies_excel_and_preserves_confirmed_intake(tmp_path):
    pytest.importorskip("formulas")
    pl_path = REPO_ROOT / "examples/ridgeline/quickbooks_pl_monthly.csv"
    result = bootstrap_from_pl(
        pl_path,
        business_name="Ridgeline Chair Co.",
        archetype="ecommerce",
        opening_cash=350_000,
    )
    written = write_bootstrap_workspace(
        tmp_path,
        result,
        export_excel=True,
        verify_excel=True,
        source_pl_path=pl_path,
    )
    assert written["workbook_verified"] is True
    assert Path(str(written["workbook_path"])).exists()
    assert Path(str(written["briefing_path"])).exists()
    assert Path(str(written["config_path"])).exists()
    assert Path(str(written["runner_path"])).exists()
    assert validate_workspace(tmp_path).healthy is True

    # Confirm one intake fact as user, then re-run write_bootstrap_workspace -> must preserve it
    intake_path = tmp_path / ".fpa" / "intake.md"
    intake = record_intake_fact(
        load_intake(intake_path),
        key="collections",
        answer="Wholesale net 45; D2C instant Stripe",
        source_type="user",
    )
    save_intake(intake, intake_path)

    write_bootstrap_workspace(
        tmp_path,
        result,
        export_excel=False,
        source_pl_path=pl_path,
    )
    reloaded = load_intake(intake_path)
    coll = next(f for f in reloaded.facts if f.key == "collections")
    assert coll.status == "confirmed"
    assert coll.answer == "Wholesale net 45; D2C instant Stripe"
