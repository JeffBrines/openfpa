"""Single-period and multi-month P&L CSV ingestion with auditable classification."""
from __future__ import annotations

import csv
import math
import re
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from pyfpa.io.pl_csv import _parse_amount

AccountCategory = Literal[
    "revenue",
    "cogs",
    "opex_fixed",
    "opex_variable",
    "da",
    "interest",
    "tax",
    "ignored",
    "unclassified",
]
ConfidenceLevel = Literal["high", "medium", "low"]

_MONTH_FORMATS = (
    "%Y-%m",
    "%Y/%m",
    "%b %Y",
    "%B %Y",
    "%b-%Y",
    "%B-%Y",
    "%b-%y",
    "%b %y",
    "%m/%Y",
)

_SUBTOTAL_PATTERNS = (
    re.compile(r"^total\b"),
    re.compile(r"^subtotal\b"),
    re.compile(r"\bgross profit\b"),
    re.compile(r"\bgross margin\b"),
    re.compile(r"\bnet operating income\b"),
    re.compile(r"\boperating income\b"),
    re.compile(r"\bebitda\b"),
    re.compile(r"\bebit\b"),
    re.compile(r"\bnet income\b"),
    re.compile(r"\bnet profit\b"),
    re.compile(r"\bnet loss\b"),
    re.compile(r"\bpretax income\b"),
    re.compile(r"\bincome before tax"),
)

_REVENUE_KEYWORDS = (
    "revenue",
    "sales",
    "subscription",
    "arr",
    "mrr",
    "fee income",
    "service income",
    "consulting income",
    "shipping income",
    "product income",
    "tuition",
    "billings",
    "discount",
    "refund",
    "returns",
    "allowance",
    "chargeback",
)

_CONTRA_REVENUE_KEYWORDS = (
    "discount",
    "refund",
    "return",
    "allowance",
    "chargeback",
)

_COGS_KEYWORDS = (
    "cost of goods",
    "cost of sales",
    "cost of revenue",
    "cogs",
    "direct material",
    "direct labor",
    "fulfillment",
    "freight in",
    "manufacturing cost",
    "inventory cost",
    "hosting cost",
)

_DA_KEYWORDS = (
    "depreciation",
    "amortization",
    "d&a",
)

_INTEREST_KEYWORDS = (
    "interest expense",
    "interest paid",
    "loan interest",
    "debt interest",
    "financing cost",
)

_TAX_KEYWORDS = (
    "income tax",
    "tax expense",
    "tax provision",
    "corporate tax",
    "provision for income tax",
)

_VARIABLE_OPEX_KEYWORDS = (
    "marketing",
    "advertising",
    "paid media",
    "ads",
    "commission",
    "payment processing",
    "merchant fee",
    "stripe",
    "shipping out",
    "freight out",
    "brokerage",
)

_FIXED_OPEX_KEYWORDS = (
    "payroll",
    "salary",
    "salaries",
    "wages",
    "benefits",
    "rent",
    "facilities",
    "lease",
    "software",
    "saas",
    "tools",
    "insurance",
    "legal",
    "accounting",
    "professional",
    "utilities",
    "office",
    "travel",
    "g&a",
    "general & admin",
    "general and admin",
    "r&d",
    "research",
    "engineering",
    "contractor",
    "hosting",
    "ops",
    "operations",
    "admin",
    "support",
    "expense",
)


class MonthlyPL(BaseModel):
    periods: list[str]
    is_monthly: bool
    accounts: dict[str, list[float]]


class AccountClassification(BaseModel):
    account: str
    category: AccountCategory
    confidence: ConfidenceLevel
    rationale: str
    total_amount: float
    is_contra_revenue: bool = False


def parse_period_header(header: str) -> str | None:
    """Parse common monthly column headers into canonical ``YYYY-MM``."""
    raw = header.strip()
    if not raw:
        return None
    for fmt in _MONTH_FORMATS:
        try:
            dt = datetime.strptime(raw, fmt)
            return f"{dt.year:04d}-{dt.month:02d}"
        except ValueError:
            continue
    return None


def _is_total_column(header: str) -> bool:
    norm = re.sub(r"[^a-z0-9]+", " ", header.casefold()).strip()
    return norm in {"total", "ytd", "fy total", "annual total", "full year"}


def read_monthly_pl_csv(path: str | Path) -> MonthlyPL:
    """Read either a monthly-column P&L CSV or a two-column (Account, Amount) CSV.

    Enforces openfpa ingestion guardrails:
    - Blank/whitespace accounts with any non-empty amount raise ``ValueError``
      with the exact 1-indexed CSV row number.
    - Duplicate accounts raise ``ValueError``.
    - Non-finite values raise ``ValueError``.
    - If a trailing Total column is present alongside monthly columns, every
      row's Total is cross-checked against the monthly sum (fails loudly on
      reconciliation mismatch rather than silently discarding it).
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"P&L CSV not found: {p}")

    with p.open(newline="") as handle:
        reader = csv.DictReader(handle)
        fields = [f for f in (reader.fieldnames or []) if f is not None]
        if not fields:
            raise ValueError("P&L CSV has no header columns")

        account_col = next(
            (f for f in fields if f.strip().casefold() in {"account", "line", "line item", "category"}),
            fields[0],
        )
        other_cols = [f for f in fields if f != account_col]

        # Two-column single-period format (Account, Amount)
        if len(other_cols) == 1 and parse_period_header(other_cols[0]) is None:
            amount_col = other_cols[0]
            accounts: dict[str, list[float]] = {}
            for row_number, row in enumerate(reader, start=2):
                account = (row.get(account_col) or "").strip()
                raw_amount = (row.get(amount_col) or "").strip()
                if not account:
                    if not raw_amount:
                        continue
                    raise ValueError(
                        f"row {row_number} has amount {raw_amount!r} with missing {account_col!r}"
                    )
                if account in accounts:
                    raise ValueError(f"duplicate account in P&L CSV: {account!r}")
                accounts[account] = [_parse_amount(raw_amount)]
            if not accounts:
                raise ValueError("P&L CSV contains no account rows")
            return MonthlyPL(periods=["period_1"], is_monthly=False, accounts=accounts)

        # Multi-month format: identify period columns and optional Total column
        period_cols: list[tuple[str, str]] = []  # (raw_header, YYYY-MM)
        total_col: str | None = None
        unknown_cols: list[str] = []
        for col in other_cols:
            parsed = parse_period_header(col)
            if parsed is not None:
                period_cols.append((col, parsed))
            elif _is_total_column(col) and total_col is None:
                total_col = col
            else:
                unknown_cols.append(col)

        if not period_cols:
            raise ValueError(
                f"expected monthly period columns (e.g. YYYY-MM or 'Jan 2026') or a single Amount column; got {other_cols}"
            )
        if unknown_cols:
            raise ValueError(f"unrecognized P&L columns: {unknown_cols}")

        periods = [p_norm for _, p_norm in period_cols]
        if len(periods) != len(set(periods)):
            raise ValueError(f"duplicate period columns in P&L CSV: {periods}")

        # Sort chronologically while remembering header mapping
        ordered = sorted(period_cols, key=lambda pair: pair[1])
        ordered_periods = [p_norm for _, p_norm in ordered]

        accounts = {}
        for row_number, row in enumerate(reader, start=2):
            account = (row.get(account_col) or "").strip()
            raw_cells = [(row.get(raw_col) or "").strip() for raw_col, _ in ordered]
            raw_total = (row.get(total_col) or "").strip() if total_col else ""
            if not account:
                non_empty = [val for val in [*raw_cells, raw_total] if val]
                if not non_empty:
                    continue
                raise ValueError(
                    f"row {row_number} has amount {non_empty[0]!r} with missing {account_col!r}"
                )
            if account in accounts:
                raise ValueError(f"duplicate account in P&L CSV: {account!r}")
            values = [_parse_amount(cell) for cell in raw_cells]
            if total_col and raw_total:
                stated_total = _parse_amount(raw_total)
                computed_total = sum(values)
                if abs(stated_total - computed_total) > max(1.0, abs(computed_total) * 1e-4):
                    raise ValueError(
                        f"row {row_number} ({account!r}): Total column {stated_total:,.2f} "
                        f"does not match sum of monthly columns {computed_total:,.2f}"
                    )
            accounts[account] = values

        if not accounts:
            raise ValueError("P&L CSV contains no account rows")
        return MonthlyPL(periods=ordered_periods, is_monthly=True, accounts=accounts)


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) != len(ys) or len(xs) < 3:
        return None
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx == 0.0 or dy == 0.0:
        return None
    return num / (dx * dy)


def _coeff_of_variation(values: list[float]) -> float:
    if not values:
        return 0.0
    mean = sum(values) / len(values)
    if mean == 0.0:
        return 0.0
    var = sum((v - mean) ** 2 for v in values) / len(values)
    return math.sqrt(var) / abs(mean)


def _norm_account(account: str) -> str:
    return re.sub(r"[^a-z0-9& ]+", " ", account.casefold()).strip()


_NON_REVENUE_SALES_QUALIFIERS = (
    "marketing",
    "commission",
    "expense",
    "payroll",
    "salary",
    "salaries",
    "wages",
    "tax",
    "travel",
    "tools",
    "software",
    "cost",
)


def _keyword_classify(account: str) -> tuple[AccountCategory, ConfidenceLevel, str, bool]:
    norm = _norm_account(account)
    for pat in _SUBTOTAL_PATTERNS:
        if pat.search(norm):
            return ("ignored", "high", "Presentation subtotal or summary row", False)

    # Check COGS before revenue because "cost of sales" contains "sales"
    for kw in _COGS_KEYWORDS:
        if kw in norm:
            return ("cogs", "high", f"Matched COGS keyword {kw!r}", False)

    for kw in _DA_KEYWORDS:
        if kw in norm:
            return ("da", "high", f"Matched D&A keyword {kw!r}", False)

    for kw in _INTEREST_KEYWORDS:
        if kw in norm:
            return ("interest", "high", f"Matched interest keyword {kw!r}", False)

    for kw in _TAX_KEYWORDS:
        if kw in norm:
            return ("tax", "high", f"Matched tax keyword {kw!r}", False)

    has_opex_qualifier = any(q in norm for q in _NON_REVENUE_SALES_QUALIFIERS)
    if not has_opex_qualifier:
        for kw in _REVENUE_KEYWORDS:
            if kw in norm:
                is_contra = any(ck in norm for ck in _CONTRA_REVENUE_KEYWORDS)
                note = (
                    f"Matched contra-revenue keyword {kw!r}"
                    if is_contra
                    else f"Matched revenue keyword {kw!r}"
                )
                return ("revenue", "high", note, is_contra)

    for kw in _VARIABLE_OPEX_KEYWORDS:
        if kw in norm:
            return ("opex_variable", "medium", f"Matched variable opex keyword {kw!r}", False)

    for kw in _FIXED_OPEX_KEYWORDS:
        if kw in norm:
            conf: ConfidenceLevel = "medium" if kw == "expense" else "high"
            return ("opex_fixed", conf, f"Matched fixed opex keyword {kw!r}", False)

    return ("unclassified", "low", "No confident accounting rule matched; requires user mapping", False)


def classify_accounts(pl: MonthlyPL) -> list[AccountClassification]:
    """Classify P&L accounts transparently, refining fixed vs. variable opex
    empirically when >= 6 months of history are available."""
    initial = [
        (account, *_keyword_classify(account))
        for account in pl.accounts
    ]

    # Build monthly total revenue series for empirical opex classification
    monthly_rev: list[float] | None = None
    if pl.is_monthly and len(pl.periods) >= 6:
        rev_series = [0.0] * len(pl.periods)
        for account, cat, _, _, is_contra in initial:
            if cat != "revenue":
                continue
            vals = pl.accounts[account]
            for i, v in enumerate(vals):
                # Contra-revenue reduces net revenue regardless of positive/negative sign
                rev_series[i] += -abs(v) if is_contra else v
        if any(v > 0 for v in rev_series):
            monthly_rev = rev_series

    results: list[AccountClassification] = []
    for account, cat, conf, rationale, is_contra in initial:
        series = pl.accounts[account]
        total = float(sum(series))
        if monthly_rev is not None and cat in {"opex_fixed", "opex_variable"}:
            abs_series = [abs(v) for v in series]
            cv = _coeff_of_variation(abs_series)
            corr = _pearson(abs_series, monthly_rev)
            if corr is not None and corr >= 0.75 and cv >= 0.08:
                cat = "opex_variable"
                conf = "high"
                rationale = f"Empirical monthly correlation with revenue (r={corr:.2f}, CV={cv:.2f})"
            elif cv <= 0.10:
                cat = "opex_fixed"
                conf = "high"
                rationale = f"Empirical flat monthly spend (CV={cv:.2f})"
            elif corr is not None and corr < 0.45:
                cat = "opex_fixed"
                conf = "medium"
                rationale = f"Low correlation with monthly revenue (r={corr:.2f}); treated as fixed"
        results.append(
            AccountClassification(
                account=account,
                category=cat,
                confidence=conf,
                rationale=rationale,
                total_amount=total,
                is_contra_revenue=is_contra,
            )
        )
    return results
