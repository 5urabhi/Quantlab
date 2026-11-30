# BankNIFTY next reference-data lane

This branch is deliberately separate from the running V4 benchmark. It
reads existing receipts and saved audits. It does not alter the original
price cache, model grid, training manifests, or trading routes.

- Calendar: initial cash-market holiday circulars for 2021–2026 and selected
  amendments. Scheduled closures are candidates until reconciled with
  observations; conflicts stay visible. Weekend full-length budget sessions
  are distinguished from Muhurat. The registry is NOT an exhaustive
  realized calendar, nor a historical derivatives session clock.
- Final FO UDiFF: retain original cash-independent local ZIP/CSV, exact
  BANKNIFTY option/future descriptor, original and actual expiry, exchange
  instrument ID, settlement price, volume, OI, reported lot quantity.
  No inferred legacy format, volume-unit conversion, settlement cash flow,
  option execution price, or Dhan rolling-strike mapping.
- Corporate actions: retain original NSE CSV and raw purpose, ex-date,
  candidate event tags. Unknown announcement timestamps and economic terms
  remain unknown; this intake does not apply a price adjustment.
- Monthly weights: inventory existing receipts and publication support.
- Global context: optional read-only database inventory.
- Cash reference: inventory last 45 calendar days; the existing cash
  reconciliation CLI can import and compare originals.

Example from a detached/isolated worktree using the original shared root:

```bash
"$ROOT/.venv/bin/python" -m scripts.audit_banknifty_reference_data \
    --shared-root "$ROOT" \
    --underlying-report "$ROOT/results/banknifty_underlying_audit_b16fbb9b53db4d4fb536106c571cb5b5.json"
```

For an authorized local original FO ZIP (one per date), place it in a
dedicated directory and pass `--fo-directory PATH --confirm-reviewed`.
For NSE Equity Corporate Actions original CSV, pass `--action-csv PATH`
(repeatable). The inventory shows missing observed regular FO dates in the
last year of the supplied audit. No bulk website acquisition is performed.

Remaining: actual FO and action imports, cross-check FO minute and OI units,
official announcement provenance, complete realized calendar, historical
price adjustment audit, weight estimation and independent publication
evidence. Never call absence of a report proof of zero events.

## Effective constituent exposure experiment

`scripts.estimate_banknifty_effective_weights` reads verified original minute sources sequentially. Use single BLAS thread and low scheduling priority. It constructs disjoint complete 5-minute open-to-close returns, excludes post-continuous-session bank observations, fits a nonnegative unit-sum ridge regression on strictly earlier sessions with unchanged membership, and produces a separate research JSON. It compares estimated prior-data exposures to official same-day month-end weights only after fitting. It does NOT use those reports for fitting or pretend the estimates are official daily weights. No integration into the active model until diagnostics and prospective validation are reviewed.

## Positive daily index evidence and targeted acquisition plan

The consolidated reference audit can also import authorized original NIFTY Bank historical price-index CSV exports using repeated `--index-csv PATH` and `--confirm-reviewed`. Exact index name, dates and positive OHLC are checked; multiple inconsistent versions remain explicit. A daily index observation supports market activity only, not a normal-length session. The existing underlying audit's session CSV is inspected without rescanning candles to diagnose the remaining unclassified dates. Pass a new `--fo-manifest PATH` to write candidate original FO report filenames and URLs only for missing observed regular sessions in the audited one-year scope. This is an acquisition plan, not automated downloading or verified URL availability. Obtain authorized exports or licensed historical data before batch import.

## Automatic broker daily acquisition and annual CSV batch import

The documented Dhan historical data API can provide daily BankNIFTY price-index observations without manually selecting five date ranges. `scripts.sync_banknifty_daily_reference --shared-root ROOT --underlying-report REPORT --download --confirm-reviewed` splits the exact saved audit date range into at most 365-day requests, saves separate checksummed response objects in `data/dhan/banknifty_daily_reference`, resumes existing successful windows, stops on error, and reports corroborating broker daily observations for unclassified dates. It uses the existing Dhan adapter and off-hours guard; no original minute prices, active training features or NSE source records are changed. No exchange independence, historical publication proof, full-day grid or closure is inferred. Optional `--index-directory` and `--action-directory` on the official reference audit batch-process authorized annual original CSVs; no scraping. The corporate-action event history itself is still required from an authorized source. Dhan's split/bonus-adjusted daily prices are not a dated corporate-action ledger.

## Focused source diagnostics

Run `scripts.diagnose_banknifty_reference_gaps --shared-root ROOT --underlying-report REPORT` after successful daily broker sync and corporate action intake. It reads exact observed index slots for the unresolved dates, computes common missing intervals among active indices (not among absent sources), compares explicit split/bonus boundaries in original cash minute and daily sources, and saves an independent report. The candidate multiplier and continuity classification are retrospective diagnostics, not proof of adjustment convention, and never authorize mutation or repair. No provider request, training or order routing is performed.

## Isolated BankNIFTY gap probe

`scripts.probe_banknifty_minute_gaps --shared-root ROOT --underlying-report REPORT --download --confirm-reviewed` uses cached broker daily observations plus the existing unclassified-calendar review and verified partial original minute receipts. Neighboring dates are grouped into bounded requests. It archives checksum-bound replies under `data/dhan/banknifty_gap_probe`, outside the canonical minute source discovery paths, and compares overlaps and new slots without promoting data. It stops on provider errors and reuses completed windows. Review conflicts and gaps before any separate promotion after the active benchmark finishes. A successful request does not establish that missing candles were recovered.

### Mixed-quality Dhan responses

The isolated gap probe now saves the original parsed API reply before quality comparison, including rejected rows. The shared Dhan adapter quarantines invalid OHLCV (including negative volume) without converting values to zero; valid normal-grid observations remain comparable. Each window reports total/accepted/rejected counts, rejection reasons, accepted out-of-scope/grid rows, and rejected in-grid dates/slots. Conflicting duplicate timestamps, malformed or all-invalid replies still block the run and their isolated receipts remain available for review. Existing successful v1 receipts remain compatible. No rejected observation is a candidate recovered price, and no data is promoted.
