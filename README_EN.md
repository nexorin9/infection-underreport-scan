# Hospital Infection Surveillance Under-Reporting Scan

> A resident local service for hospital infection-control staff: it reads microbiology reports from three sources, checks the five mandatory surveillance elements of every case, and returns under-reporting candidates with the exact standard clause behind each verdict — a clinician confirms, and only then does the system write the case back to the hospital infection surveillance system and take back a receipt number.

## What It Is & Who It Is For

`infection-underreport-scan` is a resident service, a CLI and a local web workbench built for the hospital infection-control department (院感科) and for the information-department interface role (信息科接口岗). Laboratory microbiology reports are the only place where a "positive" fact exists — but a report arriving is not the same as a case being reported: missing specimen dates, susceptibility that was never returned, admission numbers that do not match. Today each of those has to be pieced together by hand from lab sheets, the HIS and the nursing temperature charts. This product takes that step over: it judges **only whether the surveillance elements are complete**, never whether an infection exists, and the infection-control physician makes the final call. The confirmation gate is hard: an unconfirmed candidate cannot be written back (the outbound request count stays at 0), illegal state transitions are rejected with a stated reason, and every conclusion carries a clause anchor, the list of source tables that were read, and the time taken per step.

## Core Capabilities

- **The candidate list is the main screen** — one case per row, one verdict per row; filter by monitoring month / department / status; verdicts and statuses are expressed with colour + icon + text, so a printed screenshot and a colour-blind user read the same sentence; actions that the current state forbids are disabled with the reason spelled out.
- **Five surveillance elements checked one by one** — diagnosis, culture, surgery, antibiotics, temperature — with four-valued verdicts (complete / missing / conflicting / undeterminable); which element is missing and which source table it should come from are written onto the verdict row.
- **Empty susceptibility is not "susceptible-negative"** — a wholly empty susceptibility block is judged *undeterminable* and stated explicitly; it is never silently treated as "no abnormality".
- **Every conclusion carries its source anchor** — the clause number (e.g. WS/T 312—2023 Appendix A.2.2), the source tables read and the elapsed time of each step, so the department can verify on the spot instead of going back to the standard.
- **Dirty data is never silently dropped** — merged headers, GB18030 rare characters, Excel date serials, empty and duplicate rows and missing columns each map to a stable error code and land in a "needs manual handling" list pinpointed by row and column.
- **Three intake paths yield identical records** — read-only SQL views / file delivery / integration API; the same batch of cases comes out field-by-field equal, pinned by `tests/test_conformance.py`.
- **Human confirmation gate** — confirm / reject / return-for-completion / withdraw are done by the physician; only confirmed cases are written back to the surveillance system, with an idempotency key and a receipt ledger; withdrawal keeps the original row and stores the reason.
- **The weekly-report figures are recomputed, not asserted** — the under-reporting rate and the incidence rate are recomputed per WS/T 312—2023 §6.2.2 and Appendix A.4.1 from confirmed cases only, with the denominator taken from the inpatient view and never back-derived from the candidate list; a report missing any mandatory field is refused outright.
- **Auditable and de-identified** — case keys are HMAC-derived, so no name, bed number or ID card ever reaches an artifact; exports pass the same PII denylist before being handed out, and `cli audit` scans every artifact and fails on a hit.
- **Deployment self-check** — `cli doctor` checks eight configuration and connectivity items one by one, each with a stable error code and one actionable suggestion, using read-only probes only.

## Quick Start

```bash
cd infection-underreport-scan
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt && pip install -e .

cp .env.example .env          # replace the placeholders with real values first
set -a; . ./.env; set +a

python3 -m pytest tests/      # self-check: vertical slice, intake failure paths, de-identification discipline
python3 -m infection_scan.server
```

Then open **http://127.0.0.1:8770/** in a browser — that is the live screening workbench (candidate list, element-level evidence card, reporting ledger, weekly report). To run a single delivered file end to end without starting the service:

```bash
PYTHONPATH=src python3 -m infection_scan.cli scan \
  --sample "tests/samples/培养回报_真实形态.xlsx" --out out/verdicts.csv
```

All credentials are read from environment variables only — never hard-coded, and the product code itself never parses `.env`; the deployment environment injects them into the service process. For the full configuration table, CLI sub-commands, REST/SSE endpoints, the error-code registry and the degradation behaviour, see the Chinese README.

## Repository Structure

```text
infection-underreport-scan/
├── src/infection_scan/   # product code: intake adapters, element checkers, decision chain, confirmation gate, outbound client, REST + SSE service
├── web/static/           # local web workbench front end (tokens.css + app.js, no build step)
├── tests/                # gold/ (human-labelled), samples/ (real-shape inputs), stress/, cross-path conformance tests
├── scripts/              # sample-data generation, benchmarks, metric recomputation, PII scan, screenshot capture
├── docs/                 # CLI reference, error codes, outbound contract, benchmark, UI audit, screenshots
├── design-system/        # design tokens and UI baseline
├── pyproject.toml        # packaging and dependencies
└── README.md             # full Chinese documentation
```

Full documentation: see README.md (Chinese)

---

## Follow Us

Scan the QR code to follow our official account for updates and community access:

![Follow Us](qrcode.jpg)