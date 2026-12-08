import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pyfpa.cli", *args],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def output_json(result: subprocess.CompletedProcess[str]) -> dict:
    assert result.stdout, result.stderr
    return json.loads(result.stdout)


def test_cli_bootstrap_from_monthly_pl_end_to_end(tmp_path):
    pytest.importorskip("formulas")
    company = tmp_path / "ridgeline"
    result = run_cli(
        "bootstrap",
        str(company),
        "--business-name",
        "Ridgeline Chair Co.",
        "--pl",
        "examples/ridgeline/quickbooks_pl_monthly.csv",
        "--archetype",
        "ecommerce",
        "--opening-cash",
        "350000",
    )
    assert result.returncode == 0, result.stderr
    payload = output_json(result)
    assert payload["ok"] is True
    assert payload["command"] == "bootstrap"
    data = payload["data"]
    assert data["workbook_verified"] is True
    assert data["source_kind"] == "monthly_pl"
    assert data["holdout"] is not None
    assert len(data["scenarios"]) == 3
    assert len(data["top_questions"]) == 3
    assert data["reconciliation"]["model_base_revenue"] == 6_000_000.0

    doctor = run_cli("doctor", str(company))
    assert doctor.returncode == 0
    assert output_json(doctor)["data"]["healthy"] is True

    # Generated forecast runner executes cleanly
    runner = subprocess.run(
        [sys.executable, str(company / "models/generated/bootstrap/run_forecast.py")],
        cwd=company,
        text=True,
        capture_output=True,
        check=False,
    )
    assert runner.returncode == 0, runner.stderr
    assert (company / "output" / "model.xlsx").exists()


def test_cli_bootstrap_from_archetype_starter(tmp_path):
    company = tmp_path / "acme-saas"
    result = run_cli(
        "bootstrap",
        str(company),
        "--business-name",
        "Acme Cloud",
        "--archetype",
        "saas",
        "--annual-revenue",
        "2400000",
        "--monthly-fixed-opex",
        "140000",
        "--gross-margin",
        "0.80",
        "--opening-cash",
        "600000",
        "--no-excel",
    )
    assert result.returncode == 0, result.stderr
    payload = output_json(result)
    assert payload["ok"] is True
    data = payload["data"]
    assert data["source_kind"] == "archetype"
    assert data["workbook_path"] is None
    assert data["headline"]["revenue_total"] == pytest.approx(2_400_000.0, rel=1e-3)
    assert len(data["sensitivities"]) >= 3


def test_cli_bootstrap_requires_pl_or_starter_numbers(tmp_path):
    result = run_cli("bootstrap", str(tmp_path), "--business-name", "Incomplete Co")
    assert result.returncode == 1
    payload = output_json(result)
    assert payload["error"]["type"] == "bootstrap_failed"
    assert "--pl" in payload["error"]["message"]
