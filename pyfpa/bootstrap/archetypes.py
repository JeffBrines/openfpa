"""Business archetype presets for fast Day-0 FP&A bootstrapping."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from pyfpa.config.schemas import (
    Channel,
    DebtInstrument,
    EntityConfig,
    OpeningBalances,
    OpexLine,
    WorkingCapitalConfig,
)
from pyfpa.models.cogs import cogs_from_config
from pyfpa.models.revenue import revenue_from_config

ArchetypeName = Literal["saas", "ecommerce", "services", "manufacturing"]


class ArchetypeDefaults(BaseModel):
    name: ArchetypeName
    label: str
    description: str
    default_cogs_pct: float
    default_growth_rate: float
    dso_days: float
    dpo_days: float
    dio_days: float
    seasonality: list[float]
    tax_rate: float = 0.21
    variable_opex_pct: float = 0.0
    key_watchouts: list[str]


ARCHETYPES: dict[ArchetypeName, ArchetypeDefaults] = {
    "saas": ArchetypeDefaults(
        name="saas",
        label="B2B SaaS / Subscription",
        description="Recurring software revenue, high gross margin, low working-capital inventory.",
        default_cogs_pct=0.20,
        default_growth_rate=0.25,
        dso_days=30.0,
        dpo_days=30.0,
        dio_days=0.0,
        seasonality=[0.90, 0.92, 0.95, 0.96, 0.98, 1.00, 1.00, 1.02, 1.04, 1.06, 1.08, 1.09],
        variable_opex_pct=0.08,
        key_watchouts=[
            "Separate GAAP revenue recognition from upfront annual cash billings (deferred revenue).",
            "Track net dollar retention and CAC payback separately once cohort data is connected.",
        ],
    ),
    "ecommerce": ArchetypeDefaults(
        name="ecommerce",
        label="Ecommerce / Consumer Product",
        description="Physical product sales with inventory builds ahead of seasonal demand.",
        default_cogs_pct=0.50,
        default_growth_rate=0.15,
        dso_days=10.0,
        dpo_days=35.0,
        dio_days=75.0,
        seasonality=[0.70, 0.72, 0.80, 0.90, 1.05, 1.15, 1.10, 1.00, 0.95, 1.05, 1.35, 1.23],
        variable_opex_pct=0.12,
        key_watchouts=[
            "Pre-season inventory builds pull cash forward before peak sales collect.",
            "Monitor returns/discounts and paid acquisition efficiency alongside gross margin.",
        ],
    ),
    "services": ArchetypeDefaults(
        name="services",
        label="Professional Services / Agency",
        description="People-delivered billings with receivables-driven cash cycles and no inventory.",
        default_cogs_pct=0.45,
        default_growth_rate=0.12,
        dso_days=45.0,
        dpo_days=25.0,
        dio_days=0.0,
        seasonality=[0.92, 0.95, 1.02, 1.02, 1.04, 1.04, 0.96, 0.96, 1.04, 1.06, 1.03, 0.96],
        variable_opex_pct=0.05,
        key_watchouts=[
            "Payroll leaves on a fixed cadence while client AR often stretches past 45-60 days.",
            "Revenue capacity steps in discrete hiring tranches rather than smooth curves.",
        ],
    ),
    "manufacturing": ArchetypeDefaults(
        name="manufacturing",
        label="Manufacturing / Distribution",
        description="Capital- and working-capital-intensive production with multi-month inventory turns.",
        default_cogs_pct=0.65,
        default_growth_rate=0.08,
        dso_days=45.0,
        dpo_days=40.0,
        dio_days=85.0,
        seasonality=[0.85, 0.90, 1.00, 1.05, 1.08, 1.10, 1.05, 1.02, 1.02, 1.03, 0.98, 0.92],
        variable_opex_pct=0.04,
        key_watchouts=[
            "Working-capital absorption and maintenance capex frequently create EBITDA-to-FCF gaps.",
            "Confirm supplier payment terms, inventory lead times, and debt covenants early.",
        ],
    ),
}


def get_archetype(name: ArchetypeName) -> ArchetypeDefaults:
    if name not in ARCHETYPES:
        raise ValueError(f"unknown archetype {name!r}; choose from {sorted(ARCHETYPES)}")
    return ARCHETYPES[name]


def steady_state_opening_balances(
    cfg: EntityConfig,
    *,
    opening_cash: float | None = None,
    opening_nol: float | None = None,
) -> OpeningBalances:
    """Compute month-1 steady-state AR, AP, and inventory balances for *cfg*.

    The engine computes month-1 working-capital cash flow by diffing month-1
    balances against ``opening_balances``. Seeding opening AR/AP/inventory to
    month-1 implied levels eliminates artificial month-1 cash swings when real
    balance-sheet actuals are not yet supplied.
    """
    rev = revenue_from_config(cfg)
    cogs = cogs_from_config(cfg, rev)
    rev_m1 = float(rev["total"].iloc[0])
    cogs_m1 = float(cogs["total"].iloc[0])
    wc = cfg.working_capital
    return OpeningBalances(
        cash=cfg.opening_balances.cash if opening_cash is None else float(opening_cash),
        ar=round(rev_m1 * wc.dso_days / 30.0, 2),
        ap=round(cogs_m1 * wc.dpo_days / 30.0, 2),
        inventory=round(cogs_m1 * wc.dio_days / 30.0, 2),
        nol=cfg.opening_balances.nol if opening_nol is None else float(opening_nol),
    )


def config_from_archetype(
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
) -> EntityConfig:
    """Create a validated, steady-state EntityConfig from 4-5 starter numbers."""
    if annual_revenue <= 0:
        raise ValueError("annual_revenue must be positive")
    if monthly_fixed_opex < 0:
        raise ValueError("monthly_fixed_opex must be non-negative")
    preset = get_archetype(archetype)
    cogs_pct = (
        round(1.0 - gross_margin, 6)
        if gross_margin is not None
        else preset.default_cogs_pct
    )
    if not (0.0 <= cogs_pct <= 1.0):
        raise ValueError(f"gross_margin must be in [0, 1], got {gross_margin!r}")
    var_pct = preset.variable_opex_pct if variable_opex_pct is None else variable_opex_pct
    if not (0.0 <= var_pct <= 1.0):
        raise ValueError(f"variable_opex_pct must be in [0, 1], got {var_pct!r}")

    opex: list[OpexLine] = []
    if monthly_fixed_opex > 0:
        opex.append(
            OpexLine(
                name="fixed_operating_expenses",
                kind="fixed",
                monthly_amount=float(monthly_fixed_opex),
            )
        )
    if var_pct > 0:
        opex.append(
            OpexLine(
                name="variable_sales_and_marketing",
                kind="variable",
                pct_of_revenue=float(var_pct),
            )
        )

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

    draft = EntityConfig(
        name=business_name,
        start_month=start_month,
        horizon_months=horizon_months,
        tax_rate=preset.tax_rate if tax_rate is None else float(tax_rate),
        da_monthly=float(da_monthly),
        capex_monthly=float(capex_monthly),
        channels=[
            Channel(
                name="core_revenue",
                annual_revenue=float(annual_revenue),
                growth_rate=preset.default_growth_rate if growth_rate is None else float(growth_rate),
                seasonality=list(preset.seasonality),
                cogs_pct=cogs_pct,
            )
        ],
        opex=opex,
        debt=debt,
        working_capital=WorkingCapitalConfig(
            dso_days=preset.dso_days if dso_days is None else float(dso_days),
            dpo_days=preset.dpo_days if dpo_days is None else float(dpo_days),
            dio_days=preset.dio_days if dio_days is None else float(dio_days),
        ),
        opening_balances=OpeningBalances(cash=float(opening_cash)),
    )
    return draft.model_copy(
        update={
            "opening_balances": steady_state_opening_balances(
                draft, opening_cash=float(opening_cash)
            )
        }
    )
