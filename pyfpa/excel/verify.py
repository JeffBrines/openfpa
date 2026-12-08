"""Workbook verification harness: evaluate live-formula workbook and compare to engine.

The ``formulas`` package is a dev-only dependency; it is imported lazily so
the runtime library works without it.
"""
from __future__ import annotations

import math
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from pydantic import BaseModel


class VerifyReport(BaseModel):
    passed: bool
    failures: list[str]
    max_rel_deviation: float
    lines_checked: int


def _load_formulas():
    try:
        import formulas  # noqa: PLC0415 (lazy on purpose: dev-only dependency)
    except ImportError as exc:
        raise RuntimeError(
            "workbook verification requires the 'formulas' package: pip install formulas"
        ) from exc
    return formulas


def verify_workbook(
    path: str | Path,
    expected: pd.DataFrame,
    *,
    rel_tol: float = 1e-6,
    allow_missing_lines: bool = False,
) -> VerifyReport:
    """Evaluate the workbook's formulas in Python and compare every expected
    line against the Model sheet, month by month.

    Missing expected lines, duplicate Model-sheet labels, non-finite values,
    and unevaluated or errored cells are failures. Pass
    ``allow_missing_lines=True`` only when intentionally verifying a partial
    workbook against a wider expected DataFrame.

    Key format confirmed against formulas 1.3.4:
        ``'[<filename_exact_case>]MODEL'!<COL><ROW>``
    The sheet name is stored as-uppercase in the solution dict.
    """
    formulas = _load_formulas()
    path = Path(path)
    solution = formulas.ExcelModel().loads(str(path)).finish().calculate()

    wb = load_workbook(path)
    model_ws = wb["Model"]
    label_rows: dict[object, list[int]] = {}
    for r in range(2, model_ws.max_row + 1):
        label = model_ws.cell(row=r, column=1).value
        if label is not None:
            label_rows.setdefault(label, []).append(r)

    # The formulas library preserves the original filename casing for the book
    # part and uppercases the sheet name. Confirmed format: "'[m.xlsx]MODEL'!B3"
    book_tag = f"[{path.name}]MODEL"

    failures: list[str] = []
    max_dev = 0.0
    lines = 0

    for line in expected.columns:
        rows = label_rows.get(line)
        if not rows:
            if not allow_missing_lines:
                failures.append(f"{line}: expected row missing from Model sheet")
            continue
        if len(rows) > 1:
            failures.append(
                f"{line}: duplicate row labels on Model sheet (rows {rows})"
            )
            continue
        lines += 1
        row = rows[0]
        for m_idx in range(len(expected.index)):
            col_letter = get_column_letter(2 + m_idx)
            ref = f"'{book_tag}'!{col_letter}{row}"
            if ref not in solution:
                failures.append(
                    f"{line} month {m_idx + 1}: cell not evaluated (key {ref!r} missing)"
                )
                continue
            raw = solution[ref].value[0][0]
            if raw is None or isinstance(raw, bool):
                failures.append(f"{line} month {m_idx + 1}: workbook returned {raw!r}")
                continue
            if not isinstance(raw, (int, float)):
                # Excel error sentinels (#DIV/0!, #VALUE!, ...) arrive as XlError
                # objects. An errored cell is a failed verification, never a crash.
                failures.append(f"{line} month {m_idx + 1}: workbook returned error {raw!s}")
                continue
            got = float(raw)
            if not math.isfinite(got):
                failures.append(f"{line} month {m_idx + 1}: workbook returned non-finite {got!r}")
                continue
            want = float(expected[line].iloc[m_idx])
            if not math.isfinite(want):
                failures.append(f"{line} month {m_idx + 1}: expected value is non-finite {want!r}")
                continue
            # Hybrid tolerance: relative above magnitude 1, absolute below it,
            # so zero-valued lines (e.g. tax with full NOL cover) stay checkable.
            denom = max(abs(want), 1.0)
            dev = abs(got - want) / denom
            max_dev = max(max_dev, dev)
            if not dev <= rel_tol:
                failures.append(
                    f"{line} month {m_idx + 1}: workbook {got!r} vs engine {want!r}"
                    f" (rel_dev={dev:.2e})"
                )

    return VerifyReport(
        passed=not failures and lines > 0,
        failures=failures,
        max_rel_deviation=max_dev,
        lines_checked=lines,
    )
