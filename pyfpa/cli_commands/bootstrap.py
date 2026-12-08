"""CLI handler for `openfpa bootstrap`."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from pyfpa.bootstrap.builder import (
    bootstrap_from_archetype,
    bootstrap_from_pl,
    write_bootstrap_workspace,
)
from pyfpa.cli_helpers import _failure, _root, _success


def command_bootstrap(args: argparse.Namespace) -> int:
    root = _root(args.path)
    business_name = args.business_name or root.name or "Company"
    pl_path: Path | None = None
    try:
        if args.pl:
            pl_path = Path(args.pl).expanduser()
            if not pl_path.is_absolute():
                # Check relative to CWD first if it exists, otherwise relative to company root
                cwd_candidate = pl_path.resolve()
                root_candidate = (root / pl_path).resolve()
                pl_path = cwd_candidate if cwd_candidate.exists() else root_candidate
            result = bootstrap_from_pl(
                pl_path,
                business_name=business_name,
                archetype=args.archetype,
                opening_cash=args.opening_cash,
                start_month=args.start_month,
                horizon_months=args.horizon_months,
                source_months=args.source_months,
                growth_rate=args.growth_rate,
                dso_days=args.dso,
                dpo_days=args.dpo,
                dio_days=args.dio,
                tax_rate=args.tax_rate,
                capex_monthly=args.capex_monthly,
                debt_balance=args.debt_balance,
                debt_rate=args.debt_rate,
                debt_monthly_principal=args.debt_principal,
            )
        else:
            if args.annual_revenue is None or args.monthly_fixed_opex is None:
                raise ValueError(
                    "provide --pl <csv> OR both --annual-revenue and --monthly-fixed-opex"
                )
            result = bootstrap_from_archetype(
                business_name=business_name,
                archetype=args.archetype,
                annual_revenue=args.annual_revenue,
                monthly_fixed_opex=args.monthly_fixed_opex,
                opening_cash=args.opening_cash,
                start_month=args.start_month or "2026-01",
                horizon_months=args.horizon_months,
                gross_margin=args.gross_margin,
                growth_rate=args.growth_rate,
                variable_opex_pct=args.variable_opex_pct,
                dso_days=args.dso,
                dpo_days=args.dpo,
                dio_days=args.dio,
                tax_rate=args.tax_rate,
                da_monthly=args.da_monthly,
                capex_monthly=args.capex_monthly,
                debt_balance=args.debt_balance,
                debt_rate=args.debt_rate,
                debt_monthly_principal=args.debt_principal,
            )

        export_excel = not args.no_excel
        verify_excel = export_excel and not args.skip_verify
        written = write_bootstrap_workspace(
            root,
            result,
            export_excel=export_excel,
            verify_excel=verify_excel,
            source_pl_path=pl_path,
        )
    except Exception as exc:  # noqa: BLE001 - CLI JSON envelope catches all command errors
        return _failure("bootstrap", root, "bootstrap_failed", str(exc))

    base_scenario = result.scenarios[0]
    return _success(
        "bootstrap",
        root,
        {
            **written,
            "business_name": result.business_name,
            "source_kind": result.source_kind,
            "archetype": result.archetype,
            "headline": base_scenario.model_dump(),
            "diagnostics": [d.model_dump() for d in result.diagnostics],
            "top_questions": result.top_questions,
            "sensitivities": [s.model_dump() for s in result.sensitivities],
            "scenarios": [s.model_dump() for s in result.scenarios],
            "holdout": (
                {
                    **result.holdout_window,
                    "score": result.holdout_score.model_dump(),
                }
                if result.holdout_score is not None and result.holdout_window is not None
                else None
            ),
            "reconciliation": result.reconciliation,
            "unclassified_accounts": [c.model_dump() for c in result.unclassified_accounts],
            "assumptions_inferred": [a.model_dump() for a in result.assumptions_inferred],
            "next_command": f"python3 -m pyfpa.cli doctor {json.dumps(str(root))}",
        },
    )
