"""Briefing rendering and workspace persistence for bootstrapped forecasts."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from pyfpa.bootstrap.archetypes import get_archetype
from pyfpa.excel.model_workbook import model_to_excel
from pyfpa.excel.verify import verify_workbook
from pyfpa.memory.entrypoints import (
    CompanyEntrypoint,
    load_entrypoint_registry,
    register_entrypoint,
    save_entrypoint_registry,
)
from pyfpa.memory.intake import load_intake, record_intake_fact, save_intake
from pyfpa.memory.lineage import (
    MappingRule,
    SourceRecord,
    load_mapping_registry,
    load_source_registry,
    register_mapping,
    register_source,
    save_mapping_registry,
    save_source_registry,
)
from pyfpa.memory.workspace import initialize_workspace, workspace_path
from pyfpa.models.cashflow import cashflow_from_config

if TYPE_CHECKING:
    from pyfpa.bootstrap.builder import BootstrapResult


def _money(value: float) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.0f}"


def render_bootstrap_briefing(result: BootstrapResult) -> str:
    """Render a decision-first CFO briefing from a BootstrapResult."""
    df = cashflow_from_config(result.config)
    base = result.scenarios[0]
    lines: list[str] = [
        f"# {result.business_name} - Bootstrapped FP&A Briefing",
        "",
        (f"_Source: `{result.source_kind}` · Archetype: `{result.archetype}` · "
        f"Horizon: {result.config.start_month} ({result.config.horizon_months} months)_"),
        "",
        "## Headline Forecast (Base Case)",
        "",
        f"- **Revenue:** {_money(base.revenue_total)}",
        f"- **EBITDA:** {_money(base.ebitda_total)}",
        f"- **Net income:** {_money(base.net_income_total)}",
        f"- **Free cash flow:** {_money(base.free_cash_flow_total)}",
        f"- **Cash trough:** {_money(base.min_cash)} ({base.min_cash_month})",
        f"- **Ending cash:** {_money(base.ending_cash)}",
        "",
    ]

    lines.append("## CFO Diagnostics & Watchouts")
    lines.append("")
    if not result.diagnostics:
        lines.append("- No immediate red flags detected in the baseline forecast.")
    else:
        for diag in result.diagnostics:
            lines.append(
                f"- **[{diag.severity.upper()}] {diag.title}:** {diag.detail} "
                f"*Action:* {diag.action}"
            )
    lines.append("")

    lines.append("## Top Questions To Confirm First (Value of Information)")
    lines.append("")
    for idx, q in enumerate(result.top_questions, start=1):
        lines.append(f"{idx}. {q}")
    lines.append("")

    lines.extend([
        "## Scenario Band (Base / Downside / Upside)",
        "",
        "| Scenario | Assumptions | Revenue | EBITDA | FCF | Cash Trough | Ending Cash |",
        "|---|---|---|---|---|---|---|",
    ])
    for sc in result.scenarios:
        lines.append(
            f"| {sc.name} | {sc.assumptions} | {_money(sc.revenue_total)} | "
            f"{_money(sc.ebitda_total)} | {_money(sc.free_cash_flow_total)} | "
            f"{_money(sc.min_cash)} ({sc.min_cash_month}) | {_money(sc.ending_cash)} |"
        )
    lines.append("")

    lines.extend([
        "## Driver Sensitivity Ranking (What Moves Cash Most)",
        "",
        "| Driver | Shock | Cash Trough Delta | Ending Cash Delta | EBITDA Delta |",
        "|---|---|---|---|---|",
    ])
    for s in result.sensitivities:
        lines.append(
            f"| {s.label} | {s.perturbation} | {_money(s.cash_trough_delta)} | "
            f"{_money(s.ending_cash_delta)} | {_money(s.ebitda_delta)} |"
        )
    lines.append("")

    if result.holdout_score is not None and result.holdout_window is not None:
        fit_p = result.holdout_window["fit_periods"]
        hold_p = result.holdout_window["holdout_periods"]
        lines.extend([
            "## Day-1 Out-of-Sample Holdout Backtest",
            "",
            f"- **Fit window:** {fit_p[0]} to {fit_p[-1]} ({len(fit_p)} months)",
            f"- **Holdout window:** {hold_p[0]} to {hold_p[-1]} ({len(hold_p)} months)",
            f"- **Weighted MAPE (lower is better):** {result.holdout_score.fitness:.1%}",
            "",
            "| Line | Signed Error (Predicted vs Actual) | Weight |",
            "|---|---|---|",
        ])
        for line_name, err in result.holdout_score.per_line.items():
            weight = result.holdout_score.weights.get(line_name, 0.0)
            lines.append(f"| {line_name} | {err:+.1%} | {weight:.0%} |")
        lines.append("")

    if result.reconciliation:
        rec = result.reconciliation
        lines.extend([
            "## Source P&L Reconciliation (Annualized Base Year)",
            "",
            (f"- **Source net revenue (annualized):** {_money(rec['source_revenue_annualized'])} "
            f"vs **Model base revenue:** {_money(rec['model_base_revenue'])}"),
            (f"- **Source COGS (annualized):** {_money(rec['source_cogs_annualized'])} "
            f"vs **Model base COGS:** {_money(rec['model_base_cogs'])}"),
            (f"- **Source opex (annualized):** {_money(rec['source_opex_annualized'])} "
            f"vs **Model base opex:** {_money(rec['model_base_opex'])}"),
            f"- **Unclassified accounts (annualized):** {_money(rec['unclassified_annualized'])}",
            "",
        ])

    if result.assumptions_inferred:
        lines.extend([
            "## Inferred Assumptions To Review",
            "",
            "| Driver | Value | Basis | Confidence |",
            "|---|---|---|---|",
        ])
        for item in result.assumptions_inferred:
            lines.append(
                f"| {item.driver} | {item.value} | {item.basis} | {item.confidence} |"
            )
        lines.append("")

    lines.extend([
        "## Monthly Forecast (Base Case)",
        "",
        "| Month | Revenue | EBITDA | Net Income | Free Cash Flow | Ending Cash |",
        "|---|---|---|---|---|---|",
    ])
    for period, row in df.iterrows():
        lines.append(
            f"| {period} | {_money(float(row['revenue']))} | "
            f"{_money(float(row['ebitda']))} | {_money(float(row['net_income']))} | "
            f"{_money(float(row['free_cash_flow']))} | {_money(float(row['ending_cash']))} |"
        )
    return "\n".join(lines) + "\n"


def _runner_script() -> str:
    return '''"""Run the bootstrapped forecast model and regenerate briefing + verified Excel."""
from __future__ import annotations

from pathlib import Path
import pyfpa

ROOT = Path(__file__).resolve().parents[3]
CONFIG_PATH = Path(__file__).resolve().parent / "config.yaml"
OUTPUT_DIR = ROOT / "output"


def main() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    cfg = pyfpa.load_config(CONFIG_PATH)
    monthly = pyfpa.cashflow_from_config(cfg)
    (OUTPUT_DIR / "forecast-briefing.md").write_text(
        pyfpa.to_briefing_md(monthly, title=cfg.name)
    )
    wb_path = OUTPUT_DIR / "model.xlsx"
    pyfpa.model_to_excel(cfg, wb_path)
    report = pyfpa.verify_workbook(wb_path, monthly)
    if not report.passed:
        wb_path.unlink(missing_ok=True)
        raise RuntimeError(f"workbook verification failed: {report.failures}")
    print(f"Wrote {OUTPUT_DIR / 'forecast-briefing.md'} and verified {wb_path}")


if __name__ == "__main__":
    main()
'''


def _mapping_target(category: str) -> str:
    return {
        "revenue": "income_statement.revenue",
        "cogs": "income_statement.cogs",
        "opex_fixed": "income_statement.opex.fixed",
        "opex_variable": "income_statement.opex.variable",
        "da": "income_statement.da",
        "interest": "income_statement.interest",
        "tax": "income_statement.tax",
    }[category]


def write_bootstrap_workspace(
    company_root: str | Path,
    result: BootstrapResult,
    *,
    export_excel: bool = True,
    verify_excel: bool = True,
    source_pl_path: str | Path | None = None,
) -> dict[str, object]:
    """Persist a bootstrapped forecast into a company workspace cleanly.

    Writes config YAML, runnable forecast script, CFO briefing, verified
    live-formula Excel workbook (when enabled), entrypoint metadata, source
    lineage, exact mappings, and non-overwriting inferred intake facts.
    """
    root = Path(company_root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    workspace = initialize_workspace(root, business_name=result.business_name)

    model_dir = root / "models" / "generated" / "bootstrap"
    model_dir.mkdir(parents=True, exist_ok=True)
    output_dir = root / "output"
    output_dir.mkdir(parents=True, exist_ok=True)

    config_path = model_dir / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(result.config.model_dump(), sort_keys=False)
    )
    runner_path = model_dir / "run_forecast.py"
    runner_path.write_text(_runner_script())

    briefing_path = output_dir / "bootstrap-briefing.md"
    briefing_path.write_text(render_bootstrap_briefing(result))

    workbook_path: Path | None = None
    workbook_verified: bool | None = None
    if export_excel:
        workbook_path = output_dir / "bootstrap-model.xlsx"
        model_to_excel(result.config, workbook_path)
        if verify_excel:
            report = verify_workbook(workbook_path, cashflow_from_config(result.config))
            if not report.passed:
                workbook_path.unlink(missing_ok=True)
                raise RuntimeError(
                    f"bootstrapped workbook failed verification: {report.failures[:5]}"
                )
            workbook_verified = True
        else:
            workbook_verified = False

    # Register runnable forecast entrypoint
    ep_path = workspace / "models" / "entrypoints.yaml"
    ep_registry = load_entrypoint_registry(ep_path)
    ep_registry = register_entrypoint(
        ep_registry,
        CompanyEntrypoint(
            name="bootstrap-forecast",
            kind="forecast",
            description="Run the bootstrapped monthly forecast and verified Excel export.",
            command=["python3", "models/generated/bootstrap/run_forecast.py"],
            working_directory=".",
            inputs=["models/generated/bootstrap/config.yaml"],
            outputs=["output/forecast-briefing.md", "output/model.xlsx"],
        ),
        overwrite=True,
    )
    save_entrypoint_registry(ep_registry, ep_path)

    # Register source & mappings when bootstrapped from a P&L CSV
    if source_pl_path is not None:
        pl_resolved = Path(source_pl_path).expanduser().resolve()
        try:
            rel_loc = pl_resolved.relative_to(root).as_posix()
        except ValueError:
            rel_loc = str(pl_resolved)
        source_path = workspace / "sources" / "registry.yaml"
        src_registry = load_source_registry(source_path)
        src_registry = register_source(
            src_registry,
            SourceRecord(
                source_id="bootstrap-pl",
                kind="local_file",
                location=rel_loc,
                entity=result.business_name,
                currency="USD",
                periods=list(result.source_periods),
                extraction_method="Bootstrapped from P&L CSV",
            ),
            overwrite=True,
        )
        save_source_registry(src_registry, source_path)

        map_path = workspace / "mappings" / "registry.yaml"
        map_registry = load_mapping_registry(map_path)
        for item in result.classifications:
            if item.category == "unclassified":
                continue
            if item.category == "ignored":
                rule = MappingRule(
                    source_id="bootstrap-pl",
                    source_value=item.account,
                    target="",
                    status="ignored",
                    rationale=item.rationale,
                )
            else:
                rule = MappingRule(
                    source_id="bootstrap-pl",
                    source_value=item.account,
                    target=_mapping_target(item.category),
                    status="mapped",
                    rationale=item.rationale,
                )
            map_registry = register_mapping(map_registry, rule, overwrite=True)
        save_mapping_registry(map_registry, map_path)

    # Seed inferred intake facts only for keys not already recorded
    intake_path = workspace_path(root) / "intake.md"
    intake = load_intake(intake_path)
    existing_keys = {fact.key for fact in intake.facts}
    preset = get_archetype(result.archetype)
    inferred_facts = [
        (
            "business_model",
            f"{preset.label} ({result.business_name})",
            "inference",
            [],
            0.60,
        ),
        (
            "customer_channels",
            ", ".join(ch.name for ch in result.config.channels),
            "local_file" if source_pl_path else "inference",
            [str(source_pl_path)] if source_pl_path else [],
            0.75 if source_pl_path else 0.50,
        ),
        (
            "collections",
            f"Estimated {result.config.working_capital.dso_days:.0f} days DSO ({result.archetype} default)",
            "inference",
            [],
            0.50,
        ),
        (
            "supplier_payments",
            (
                f"Estimated {result.config.working_capital.dpo_days:.0f} days DPO, "
                f"{result.config.working_capital.dio_days:.0f} days DIO"
            ),
            "inference",
            [],
            0.50,
        ),
    ]
    if source_pl_path is not None:
        inferred_facts.append(
            (
                "data_sources",
                f"P&L CSV at {source_pl_path}",
                "local_file",
                [str(source_pl_path)],
                0.85,
            )
        )
    for key, answer, stype, srcs, conf in inferred_facts:
        if key in existing_keys:
            continue
        intake = record_intake_fact(
            intake,
            key=key,
            answer=answer,
            source_type=stype,
            sources=srcs,
            confidence=conf,
        )
    save_intake(intake, intake_path)

    return {
        "workspace": str(workspace),
        "config_path": str(config_path),
        "runner_path": str(runner_path),
        "briefing_path": str(briefing_path),
        "workbook_path": str(workbook_path) if workbook_path else None,
        "workbook_verified": workbook_verified,
    }
