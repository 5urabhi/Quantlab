# QuantLab: exchange reference evidence (BankNIFTY)

## Scope

The local Dhan original candle cache and shared canonical library remain separate
from reviewed NSE reports. The exchange reference module stores the original
CSV or ZIP bytes and the hash, the source URL, session, and actual first local
observation. It verifies content and exact bank symbol, ISIN and EQ series before
comparing with the current Dhan master. That mapping is not a certified
historical identity history. No report automatically replaces original prices,
becomes an ML feature, or authorizes a trade.

An observed difference between two acquired versions is not independently
certified as an official correction. Imports never backdate observation time.
The same-day 16:30 IST intake threshold is an operational choice, not an NSE
publication deadline. Off-hours constituent maintenance compares reviewed
references for the recent 45-day window and saves a derived report. Missing
references do not prevent independent Dhan acquisition.

## One reviewed cash report

Obtain the authorized original **CM-UDiFF Common Bhavcopy Final (zip)** from
https://www.nseindia.com/all-reports for the chosen date. Do not use an interim
report or rename a different file to fit the expected filename. Example:

```bash
.venv/bin/python -m scripts.reconcile_nse_banknifty_eod import \
  "$HOME/Downloads/BhavCopy_NSE_CM_0_0_0_20261127_F_0000.csv.zip" \
  --session 2026-11-27 \
  --source-url https://www.nseindia.com/all-reports \
  --confirm-reviewed

.venv/bin/python -m scripts.reconcile_nse_banknifty_eod reconcile \
  --from-date 2026-11-27 --to-date 2026-11-28
```

If a new authorized version arrives later, import the original again using the
same session. Identical content is idempotent; distinct content is preserved
and compared in observed retrieval order. Reports do not certify all dates,
all historical identities, full special sessions or derivatives.

## Historical constituent weights

NSE Indices publishes a monthly **Indices Market Capitalisation & Weightage**
archive (https://www.niftyindices.com/reports/monthly-reports). It also offers
historical daily constituent data through
https://www.niftyindices.com/offerings/data-subscription.
The full daily archive may require a subscription; use only authorized data.

Obtain complete Nifty Bank snapshots (not the top ten names) with original
snapshot, effective and first-publication evidence. Monthly snapshots are
dated approximations between publications, not exact daily weights. Do not
apply current weights to the past. The existing research importer requires
the exact set of dated members before use.

Use the existing bounded intake, then fill only the known metadata and
column names in the generated BANKNIFTY_RESEARCH_WEIGHT_MANIFEST_TEMPLATE.csv:

```bash
.venv/bin/python -m scripts.quantlab_nse_sources intake /path/to/authorized.zip
.venv/bin/python -m scripts.import_banknifty_research_weights \
  --manifest /path/to/intake/BANKNIFTY_RESEARCH_WEIGHT_MANIFEST_TEMPLATE.csv \
  --confirm-reviewed
.venv/bin/python -m scripts.import_banknifty_research_weights --status
```

The import template deliberately leaves first publication, snapshot, effective
date and column names blank until reviewed. A date-only publication becomes
usable the following IST day. Older membership and weights are never guessed.

## Remaining

Authorized report acquisition, F&O final settlement/OI reconciliation,
historical corporate-action and calendar evidence, and the actual weight
archive remain separate tasks. No website scraping or automatic use of
informational NSE MCP responses as research data.

### Original monthly PDF/ZIP intake

For archives containing the original six-column Nifty Bank constituent PDF (such as October 2026):

```bash
.venv/bin/python -m scripts.import_banknifty_research_weights \
  --pdf-archive "$HOME/Downloads/indices_dataOct2026.zip" \
  --confirm-reviewed
```

The local Poppler `pdftotext -layout` executable is required. The parser fails closed for unknown layouts and stores the original ZIP/PDF and hash, not just converted weights. Report dates and ZIP timestamps do not establish publication dates. By default, the weight snapshot is eligible only from its reviewed local observation time and the calendar day after the snapshot, subject to exact membership and the existing 35-day age bound. Separately reviewed first-publication evidence can be added with `--published-at` and `--publication-evidence-url`, without changing the earlier original receipt. A historical monthly archive remains an approximate dated snapshot rather than daily weights.

## Batch monthly weight archive sync

After reviewing authorized original files, process a directory in one command:

```bash
.venv/bin/python -m scripts.sync_banknifty_weight_archives \
  --directory "$HOME/Downloads" --from-month 2021-11 --through-month 2026-10 --confirm-reviewed
```

Enable an opt-in local-only inbox with `--enable-inbox --confirm-reviewed` and place only authorized originals there. Off-hours maintenance processes changed files. For automation of website acquisition, the separate `--download-authorized --confirm-written-consent --permission-reference ...` mode requires express written permission covering the requested endpoint and dates. It downloads only missing months using bounded requests, never circumvents access blocks, and stops on provider errors or rate limits. Archive URL patterns are candidates; older formats may be unavailable or require review. No automated website requests are enabled by the inbox.

A separately reviewed `publication_evidence.csv` in the source directory can be produced with `--publication-template PATH`. Each row binds publication date and official evidence URL to the exact original file SHA-256. Never infer first publication from ZIP timestamps, filename month or current HTTP headers. Monthly archive coverage and usable historical publication coverage are reported separately.
