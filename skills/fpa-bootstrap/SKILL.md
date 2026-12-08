---
name: fpa-bootstrap
description: Use when a user wants to quickly get a working FP&A forecast, cash trough analysis, scenario band, and verified live-formula Excel workbook in minutes from a P&L CSV (single-period or monthly) or a few starter numbers, then focus follow-up questions only on the assumptions that move cash most.
---

# Fast-Start Forecast Bootstrap

## Overview

Instead of making a user answer 11 cold onboarding questions before seeing a single number, `openfpa bootstrap` builds a reconciled, decision-ready baseline in one pass and uses **value-of-information sensitivity ranking** to surface the 3 assumptions that actually move cash and EBITDA most.

## When to use

- The user drops in a QuickBooks / Xero / NetSuite P&L CSV (2-column or monthly-column) and wants an immediate forecast and cash view.
- A founder or CFO has no export yet and wants a Day-0 baseline from 4-5 numbers (`--archetype saas|ecommerce|services|manufacturing`).
- You want a working baseline model, live-formula Excel workbook, and Day-1 out-of-sample holdout check before investing in bespoke connectors or full onboarding.

## Workflow

1. **Run `openfpa bootstrap`** (or `python3 -m pyfpa.cli bootstrap`):

   From a P&L CSV (supports both `Account,Amount` and monthly columns like `Account,Jan 2026,...,Dec 2026,Total`):

   ```bash
   openfpa bootstrap <company-root> \
     --business-name "<Company Name>" \
     --pl path/to/monthly_pl.csv \
     --archetype ecommerce \
     --opening-cash 250000
   ```

   Or without a CSV (Day-0 archetype starter):

   ```bash
   openfpa bootstrap <company-root> \
     --business-name "<Company Name>" \
     --archetype saas \
     --annual-revenue 2400000 \
     --gross-margin 0.80 \
     --monthly-fixed-opex 140000 \
     --opening-cash 600000
   ```

2. **Lead with the diagnostics and scenario band**, not just the point forecast:
   - Report any `high`-severity `diagnostics` first (unclassified accounts, suspected unclosed-month margin spikes, unfinanced cash trough, unmodeled debt service).
   - Present the Base / Downside / Upside scenario table so the user immediately sees downside runway and liquidity needs.
   - If `holdout` is present (>=6 monthly periods), share the Day-1 out-of-sample MAPE and signed error by line.

3. **Ask only the top 3 questions** from `top_questions` (driven by high-severity diagnostics + the highest cash-trough sensitivity drivers).

4. **Deliver the verified workbook and briefing:**
   - `output/bootstrap-briefing.md`
   - `output/bootstrap-model.xlsx` (verified against `cashflow_from_config` before shipping)
   - `models/generated/bootstrap/config.yaml` and `run_forecast.py` (registered in `.fpa/models/entrypoints.yaml`)

5. **Refine iteratively:**
   - Map any `unclassified_accounts` explicitly with `openfpa mapping-register`.
   - Record human overrides with `openfpa correction-record`.
   - Graduate to full onboarding (`fpa-learn-business`) and recurring connectors (`fpa-configure-actuals`) as the company model deepens.

## Guardrails

- Never hide `unclassified_accounts` or skip reconciliation tie-out.
- Never infer secular YoY growth from H2 vs. H1 on a single year of seasonal data; require >=24 monthly periods or an explicit user `--growth-rate`.
- Never ship an unverified Excel workbook (keep `--skip-verify` off in real workflows).
- Never overwrite user-confirmed facts in `.fpa/intake.md`.
