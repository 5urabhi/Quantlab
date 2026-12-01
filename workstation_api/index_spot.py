"""Optional Dhan IDX_I historical spot-index candles.

The index quote is a *price index*, never passed off as an adjusted total-return
benchmark. Prefer unambiguous records from the current Dhan scrip master; if
the master omits IDX_I instruments entirely, use explicitly source-attributed
Dhan OSS index-underlying reference IDs. Never infer IDs from cash-equity rows.
"""
from __future__ import annotations

from pathlib import Path
import os
import re

import pandas as pd

from index_research.dhan_data import Instrument, download_candles, save_download
from . import pit_index, service


# Documented by Dhan's own open-source instrument reference:
# https://github.com/dhan-oss/dhanhq-skills/blob/main/skills/dhanhq/references/instruments.md
# These are published exchange-index identifiers, not guessed equity SIDs.
PUBLISHED_INDEX_IDS = {"nifty50_pit": "13", "banknifty_pit": "25"}
# Additional *research* identities. No inferred security IDs or derivatives
# eligibility, and no change to automatic download or live subscription scope.
RESEARCH_INDEXES = {
    "INDEX:NIFTY100": ("NIFTY100_INDEX", "NIFTY 100", {"NIFTY100"}),
    "INDEX:NIFTYNEXT50": ("NIFTYNEXT50_INDEX", "NIFTY Next 50", {"NIFTYNEXT50","NIFTYNXT50"}),
    "INDEX:FINNIFTY": ("FINNIFTY_INDEX", "NIFTY Financial Services", {"FINNIFTY","NIFTYFINSERVICE","NIFTYFINANCIALSERVICES"}),
    "INDEX:MIDCPNIFTY": ("MIDCPNIFTY_INDEX", "NIFTY Midcap Select", {"MIDCPNIFTY","NIFTYMIDCAPSELECT"}),
    "INDEX:NIFTY500": ("NIFTY500_INDEX", "NIFTY 500", {"NIFTY500"}),
    "INDEX:NIFTYIT": ("NIFTYIT_INDEX", "NIFTY IT", {"NIFTYIT"}),
    "INDEX:NIFTYPSUBANK": ("NIFTYPSUBANK_INDEX", "NIFTY PSU Bank", {"NIFTYPSUBANK"}),
    "INDEX:NIFTYPRIVATEBANK": ("NIFTYPRIVATEBANK_INDEX", "NIFTY Private Bank", {"NIFTYPRIVATEBANK","NIFTYPVTBANK"}),
    "INDEX:INDIAVIX": ("INDIAVIX_INDEX", "India VIX", {"INDIAVIX"}),
}
CORE_RESEARCH_MODES = {"INDEX:NIFTY50":"nifty50_pit","INDEX:BANKNIFTY":"banknifty_pit"}
PUBLISHED_REFERENCE = (
    "https://github.com/dhan-oss/dhanhq-skills/"
    "blob/main/skills/dhanhq/references/instruments.md"
)


def resolve_with_evidence(mode: str) -> tuple[Instrument | None, str]:
    if mode not in pit_index.MODES and mode not in RESEARCH_INDEXES:
        return None, "unknown_index"
    path = service.DATA / "dhan" / "instrument_master.csv"
    # The constituent downloader itself requires a current master. Requiring
    # its presence here prevents a fallback from hiding a broken catalog.
    if not path.is_file() or path.is_symlink():
        return None, "missing_dhan_master"
    frame = pd.read_csv(path, dtype=str, keep_default_na=False, low_memory=False)
    aliases = {str(k).upper().strip(): k for k in frame.columns}
    def col(*names):
        return next((aliases[n] for n in names if n in aliases), None)
    segment = col("SEGMENT", "SEM_SEGMENT")
    instrument = col("INSTRUMENT", "SEM_INSTRUMENT_NAME")
    identifier = col("SECURITY_ID", "SEM_SMST_SECURITY_ID")
    labels = [col(n) for n in ("SEM_TRADING_SYMBOL", "TRADING_SYMBOL", "SEM_CUSTOM_SYMBOL",
                               "DISPLAY_NAME", "SM_SYMBOL_NAME", "SYMBOL_NAME")]
    labels = [name for name in labels if name]
    if not segment or not instrument or not identifier or not labels:
        return None, "unrecognized_dhan_master"
    expected = (RESEARCH_INDEXES[mode][2] if mode in RESEARCH_INDEXES else
                {"NIFTY", "NIFTY50"} if mode == "nifty50_pit" else {"BANKNIFTY", "NIFTYBANK"})
    label = (RESEARCH_INDEXES[mode][0] if mode in RESEARCH_INDEXES else
             "NIFTY50_INDEX" if mode == "nifty50_pit" else "BANKNIFTY_INDEX")
    matches = set()
    # Scan only index rows; never select a cash-equity or derivative SID.
    eligible=frame[instrument].str.strip().str.upper().eq("INDEX") & frame[segment].str.strip().str.upper().isin({"I","IDX_I"})
    for _, row in frame.loc[eligible].iterrows():
        if str(row[instrument]).upper().strip() != "INDEX":
            continue
        if str(row[segment]).upper().strip() not in {"I", "IDX_I"}:
            continue
        names = {re.sub(r"[^A-Z0-9]", "", str(row[name]).upper()) for name in labels}
        if not names.intersection(expected):
            continue
        code = str(row[identifier]).strip()
        if code.isdigit() and 1 <= len(code) <= 12:
            matches.add(code)
    # Refuse ambiguous master rows rather than use the published fallback
    # to conceal an identity conflict.
    if len(matches) > 1:
        return None, "conflicting_index_sids_in_dhan_master"
    if len(matches) == 1:
        sid = next(iter(matches))
        source = "verified_unique_dhan_scrip_master_match"
    elif mode not in PUBLISHED_INDEX_IDS:
        return None, "no_unique_master_index_match"
    else:
        sid = PUBLISHED_INDEX_IDS[mode]
        source = "dhan_oss_published_idx_i_reference_fallback"
    return Instrument(
        label=label,
        security_id=sid, exchange_segment="IDX_I", instrument="INDEX",
    ), source


def resolve(mode: str) -> Instrument | None:
    instrument, _source = resolve_with_evidence(mode)
    return instrument


def download(data: dict) -> dict:
    instrument, identity_source = resolve_with_evidence(data["selection"])
    if instrument is None:
        return {"status": "unavailable", "rows": 0,
                "error": "Cannot resolve an unambiguous Dhan INDEX/IDX_I identity: " + identity_source,
                "warning": "Index spot OHLCV remains unavailable; constituent downloads are unaffected."}
    try:
        frame = download_candles(
            instrument, data["from_date"], data["to_date"],
            interval=data["interval"], pause_seconds=.4)
        cutoff=data.get("completed_before_utc")
        if cutoff is not None:
            # Current-session recovery saves only provider candles whose
            # complete minute preceded the captured request cutoff.
            limit=pd.Timestamp(cutoff)
            if data["interval"]!=1 or limit.tzinfo is None:
                raise ValueError("Invalid completed-minute cutoff")
            frame=frame.loc[pd.to_datetime(frame["datetime"],utc=True)<limit].copy()
            if frame.empty:
                raise ValueError("No completed candles returned for this session")
        folder = service.DATA / "dhan" / "index_spot" / data["id"]
        file, manifest = save_download(frame, instrument, folder,
                                       data["from_date"], data["to_date"], data["interval"],
                                       **({"completed_before_utc":limit.tz_convert("UTC").isoformat()} if cutoff is not None else {}))
        return {
            "status": "complete", "rows": len(frame), "security_id": instrument.security_id,
            "identity_source": identity_source, "reference": PUBLISHED_REFERENCE,
            "file": str(file.relative_to(service.DATA)),
            "manifest": str(manifest.relative_to(service.DATA)),
            "warning": "Dhan index SPOT OHLCV is not a dividend-reinvested TRI benchmark.",
        }
    except Exception as exc:
        token = os.getenv("DHAN_ACCESS_TOKEN", "")
        message = str(exc).replace(token, "[REDACTED]") if token else str(exc)
        return {"status": "failed", "rows": 0, "error": message[:180],
                "identity_source": identity_source, "reference": PUBLISHED_REFERENCE,
                "warning": "Index-level download failed; constituent downloads remain saved."}
