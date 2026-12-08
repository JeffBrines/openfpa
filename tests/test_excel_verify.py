import pandas as pd
import pytest

pytest.importorskip("formulas")

from pyfpa.config.schemas import EntityConfig
from pyfpa.excel.model_workbook import model_to_excel
from pyfpa.excel.verify import verify_workbook
from pyfpa.models.cashflow import cashflow_from_config


def _simple_cfg():
    return EntityConfig.model_validate({
        "name": "T", "start_month": "2026-01", "horizon_months": 6, "tax_rate": 0.0,
        "channels": [{"name": "A", "annual_revenue": 120_000.0, "growth_rate": 0.0,
                      "seasonality": [1.0] * 12, "cogs_pct": 0.5}],
        "opex": [], "debt": [],
        "working_capital": {"dso_days": 0.0, "dpo_days": 0.0, "dio_days": 0.0},
        "opening_balances": {"cash": 0.0},
    })


def test_verify_passes_on_faithful_workbook(tmp_path):
    cfg = _simple_cfg()
    path = tmp_path / "m.xlsx"
    model_to_excel(cfg, path)
    report = verify_workbook(path, cashflow_from_config(cfg))
    assert report.passed, report.failures


def test_verify_fails_on_corrupted_formula(tmp_path):
    from openpyxl import load_workbook
    cfg = _simple_cfg()
    path = tmp_path / "m.xlsx"
    model_to_excel(cfg, path)
    wb = load_workbook(path)
    model = wb["Model"]
    labels = {model.cell(row=r, column=1).value: r for r in range(2, model.max_row + 1)}
    model.cell(row=labels["gross_profit"], column=3, value="=1234567")
    wb.save(path)
    report = verify_workbook(path, cashflow_from_config(cfg))
    assert not report.passed
    assert any("gross_profit" in f for f in report.failures)


def test_missing_formulas_dependency_message():
    import pyfpa.excel.verify as v
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "formulas":
            raise ImportError("nope")
        return real_import(name, *args, **kwargs)

    builtins.__import__ = fake_import
    try:
        with pytest.raises(RuntimeError, match="pip install formulas"):
            v._load_formulas()
    finally:
        builtins.__import__ = real_import


def test_verify_fails_cleanly_on_excel_error_cell(tmp_path):
    # an errored cell (#DIV/0!) must produce a failing report, never a crash
    from openpyxl import load_workbook
    cfg = _simple_cfg()
    path = tmp_path / "m.xlsx"
    model_to_excel(cfg, path)
    wb = load_workbook(path)
    model = wb["Model"]
    labels = {model.cell(row=r, column=1).value: r for r in range(2, model.max_row + 1)}
    model.cell(row=labels["gross_profit"], column=3, value="=1/0")
    wb.save(path)
    report = verify_workbook(path, cashflow_from_config(cfg))
    assert not report.passed
    assert any("error" in f.lower() for f in report.failures)


def test_verify_fails_when_expected_row_renamed_and_corrupted(tmp_path):
    from openpyxl import load_workbook

    cfg = _simple_cfg()
    expected = cashflow_from_config(cfg)
    path = tmp_path / "m.xlsx"
    model_to_excel(cfg, path)

    wb = load_workbook(path)
    model = wb["Model"]
    row = next(
        r for r in range(2, model.max_row + 1)
        if model.cell(row=r, column=1).value == "ending_cash"
    )
    model.cell(row=row, column=1, value="Cash balance")
    for col in range(2, 2 + cfg.horizon_months):
        model.cell(row=row, column=col, value="=999999999")
    wb.save(path)

    report = verify_workbook(path, expected)
    assert not report.passed
    assert report.lines_checked == len(expected.columns) - 1
    assert any("ending_cash" in f and "missing" in f for f in report.failures)

    partial = verify_workbook(path, expected, allow_missing_lines=True)
    assert partial.passed
    assert partial.lines_checked == len(expected.columns) - 1


def test_verify_fails_on_duplicate_model_sheet_label(tmp_path):
    from openpyxl import load_workbook

    cfg = _simple_cfg()
    expected = cashflow_from_config(cfg)
    path = tmp_path / "m.xlsx"
    model_to_excel(cfg, path)

    wb = load_workbook(path)
    model = wb["Model"]
    dup_row = model.max_row + 1
    model.cell(row=dup_row, column=1, value="ending_cash")
    for col in range(2, 2 + cfg.horizon_months):
        model.cell(row=dup_row, column=col, value="=999999999")
    wb.save(path)

    report = verify_workbook(path, expected)
    assert not report.passed
    assert any("ending_cash" in f and "duplicate" in f for f in report.failures)

