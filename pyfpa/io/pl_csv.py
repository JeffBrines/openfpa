from __future__ import annotations

import csv
import math
from pathlib import Path


def _parse_amount(raw: str | None) -> float:
    """Parse an accounting-style amount: $, thousands commas, (parens)=negative."""
    s = (raw or "").strip().replace("$", "").replace(",", "")
    if s in ("", "-"):
        return 0.0
    negative = s.startswith("(") and s.endswith(")")
    if negative:
        s = s[1:-1]
    value = float(s)
    if not math.isfinite(value):
        raise ValueError(f"amount must be finite, got {raw!r}")
    return -value if negative else value


def read_pl_csv(path: str | Path) -> dict[str, float]:
    """Parse a two-column (Account, Amount) P&L export into {account: amount}."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"P&L CSV not found: {p}")
    result: dict[str, float] = {}
    with p.open(newline="") as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames or []
        if "Account" not in fields or "Amount" not in fields:
            raise ValueError(
                f"expected columns 'Account' and 'Amount', got {fields}"
            )
        for row_number, row in enumerate(reader, start=2):
            account = (row.get("Account") or "").strip()
            raw_amount = (row.get("Amount") or "").strip()
            if not account:
                if not raw_amount:
                    continue
                raise ValueError(
                    f"row {row_number} has amount {raw_amount!r} with missing 'Account'"
                )
            if account in result:
                raise ValueError(f"duplicate account in P&L CSV: {account!r}")
            result[account] = _parse_amount(raw_amount)
    return result
