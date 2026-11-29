"""Explicit one-time repair of the reviewed legacy BANKNIFTY close mix-up.

Only candidates from the saved close audit with original one-minute batch
provenance, matching current complete continuous prices and separately
verified Dhan daily observations qualify. No official auction certification.
Default is dry-run. Apply offline; preserve old values in a migration journal
and intraday-derived table and back up the SQLite database before changing it.
"""
import argparse
from collections import Counter
from contextlib import closing
from datetime import date,datetime,timezone
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import uuid

import pandas as pd

from scripts import audit_banknifty_closes as audit
from workstation_api import shared_market_data as shared, service, nse_session_policy as policy
from workstation_api import dhan_checkpoint as checkpoint

BATCH="batch_6bedcb4a0bc04398"
ORIGIN="dhan_"+BATCH
MIGRATION_ORIGIN="reviewed_cas_daily_close_migration_v1"
VERSION="banknifty_legacy_close_migration_v1"
MAX_REPORT_BYTES=32*1024*1024
GIB=1024**3

SCHEMA="""CREATE TABLE IF NOT EXISTS close_convention_migrations (
 identity TEXT NOT NULL, session_date TEXT NOT NULL,
 legacy_close REAL NOT NULL, legacy_source_sha256 TEXT NOT NULL,
 daily_close REAL NOT NULL, daily_source_sha256 TEXT NOT NULL,
 verified_minute_source_sha256 TEXT NOT NULL, legacy_origin TEXT NOT NULL,
 audit_sha256 TEXT NOT NULL, migrated_at_utc TEXT NOT NULL,
 PRIMARY KEY(identity,session_date))"""


def safe_file(path,limit):
    if not checkpoint._regular(path) or not 0<path.stat().st_size<=limit:
        raise ValueError("Missing, unsafe or oversized local evidence: "+str(path))
    return path


def database_file(path):
    # Unlike small JSON evidence, the canonical database may legitimately
    # contain many gigabytes of other market-library data.
    if not checkpoint._regular(path) or path.stat().st_size<=0:
        raise ValueError("Missing or unsafe shared SQLite database: "+str(path))
    return path


def backup_capacity(conn,path,results):
    page_count=conn.execute("PRAGMA page_count").fetchone()[0]
    page_size=conn.execute("PRAGMA page_size").fetchone()[0]
    if page_count<=0 or page_size<=0:
        raise ValueError("Invalid SQLite page geometry")
    estimated=max(page_count*page_size,path.stat().st_size)
    # Keep a conservative write reserve, including on the source volume if
    # results happens to be on a different filesystem.
    reserve=max(2*GIB,(estimated+9)//10)
    destination_free=shutil.disk_usage(results).free
    source_free=shutil.disk_usage(path.parent).free
    info={"estimated_backup_bytes":estimated,"reserve_bytes":reserve,
          "destination_free_bytes":destination_free,"source_free_bytes":source_free}
    if destination_free<estimated+reserve or source_free<reserve:
        raise ValueError("Insufficient free disk space for safe SQLite backup: "+json.dumps(info))
    return info


def create_backup(path,results,plan,expected_pages,progress=print):
    name="shared_market_before_close_migration_"+uuid.uuid4().hex
    final=results/(name+".sqlite3")
    pending=results/(name+".pending.sqlite3")
    fd=os.open(pending,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd)
    last=[-10]
    def update(status,remaining,total):
        if total>0:
            percent=100*(total-remaining)//total
            if percent>=last[0]+10 or (percent==100 and last[0]!=100):
                progress("BACKUP PROGRESS "+str(percent)+"%")
                last[0]=percent
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=10)) as src, closing(sqlite3.connect(pending)) as dst:
            src.backup(dst,pages=16384,progress=update,sleep=0.1)
            if dst.execute("PRAGMA page_count").fetchone()[0]!=expected_pages:
                raise ValueError("Backup page count mismatch")
            # Recheck all reviewed rows, including the original ingestion
            # evidence, against the backup before changing the live database.
            for row in plan:inspect_row(dst,row)
        with pending.open("rb") as f:os.fsync(f.fileno())
        os.replace(pending,final)
        return final
    except BaseException:
        pending.unlink(missing_ok=True)
        raise


def legacy_evidence(root):
    folder=root/"dhan"/"monthly_research"/BATCH
    path=safe_file(folder/"DHAN_BATCH_PROVENANCE.json",4*1024*1024)
    meta=json.loads(path.read_text(encoding="utf-8"))
    if meta["source_batch"]!=BATCH or meta["source_interval_minutes"]!=1:
        raise ValueError("Legacy batch is not the reviewed one-minute original")
    left=date.fromisoformat(meta["from_inclusive"]);right=date.fromisoformat(meta["to_exclusive"])
    out={}
    for col in meta["columns"]:
        identity=shared._identity(col)
        if identity not in policy.BANK_CAS_IDENTITIES:continue
        name=col["column"];digest=col["source_sha256"]
        if identity in out or col.get("source_interval_minutes")!=1 or not shared.SAFE_COLUMN.fullmatch(name) or not re.fullmatch(r"[a-f0-9]{64}",digest):
            raise ValueError("Invalid or duplicate legacy minute mapping")
        file=safe_file(folder/"daily_ohlcv"/(name+".csv"),8*1024*1024)
        raw=pd.read_csv(file,parse_dates=["date"]).set_index("date")
        rows=dict(shared._frame_rows(raw))
        counts={i.date().isoformat():int(n) for i,n in raw["bars"].items()}
        out[identity]={"digest":digest,"left":left,"right":right,"closes":rows,"bars":counts}
    return out


def candidate(row,legacy,daily,minute,daily_sha,minute_sha,audit_sha):
    identity=row["identity"];day=row["session"];stamp=date.fromisoformat(day)
    if not policy.CAS_START<=stamp<policy.CAS_REVISION or stamp.weekday()>=5 or identity not in policy.BANK_CAS_IDENTITIES:
        raise ValueError("Outside reviewed CAS-bank weekday scope: "+identity+" "+day)
    prior=row["shared_daily"];old=prior["close"];new=daily.get("close")
    expected=policy.cash_bank_minutes(day,identity)
    if (expected!=360 or not legacy["left"]<=stamp<legacy["right"] or
        prior["source_sha256"]!=legacy["digest"] or
        legacy["bars"].get(day)!=expected or
        not audit.same(legacy["closes"].get(day),old) or
        not minute.get("complete_normal_grid") or minute.get("observed_normal_grid_minutes")!=expected or
        not audit.same(minute.get("close"),old) or not audit.same(row["daily"].get("close"),new) or
        not audit.same(row["continuous"].get("close"),old) or new is None or audit.same(old,new)):
        raise ValueError("Legacy or fresh original evidence disagrees: "+identity+" "+day)
    return {"identity":identity,"session":day,"legacy_close":old,
            "legacy_source_sha256":legacy["digest"],"daily_close":new,
            "daily_source_sha256":daily_sha,"verified_minute_source_sha256":minute_sha,
            "legacy_origin":ORIGIN,"audit_sha256":audit_sha}


def build_plan(root,report_path,expected,progress=print):
    path=safe_file(report_path,MAX_REPORT_BYTES)
    raw=path.read_bytes();report=json.loads(raw)
    from hashlib import sha256
    digest=sha256(raw).hexdigest()
    if report.get("version")!="banknifty_close_reconciliation_audit_v1" or report.get("price_mutations")!=0:
        raise ValueError("Choose the original read-only close reconciliation audit")
    start=date.fromisoformat(report["from_inclusive"]);stop=date.fromisoformat(report["to_exclusive"])
    if not policy.CAS_START<=start<stop<=policy.CAS_REVISION:
        raise ValueError("Choose the reviewed pre-revision CAS date interval")
    rows=[r for r in report["rows"] if r["classification"]=="canonical_daily_conflict_review"]
    if len(rows)!=expected or len({(r["identity"],r["session"]) for r in rows})!=expected:
        raise ValueError("Saved candidate count or uniqueness differs from explicitly reviewed count")
    legacy=legacy_evidence(root);plan=[]
    for identity in sorted({r["identity"] for r in rows}):
        progress("VERIFY MIGRATION "+identity)
        d,de=audit.read_source(root,identity,None,start,stop)
        m,me=audit.read_source(root,identity,1,start,stop)
        if de["state"]!="verified" or me["state"]!="verified":
            raise ValueError("Both original sources must verify: "+identity)
        for row in rows:
            if row["identity"]!=identity:continue
            day=row["session"]
            if not start<=date.fromisoformat(day)<stop:raise ValueError("Candidate outside report")
            plan.append(candidate(row,legacy[identity],d.get(day,{}),m.get(day,{}),de["source_sha256"],me["source_sha256"],digest))
    return plan


def inspect_row(conn,row):
    key=(row["identity"],row["session"])
    old=(row["legacy_close"],row["legacy_source_sha256"])
    new=(row["daily_close"],row["daily_source_sha256"])
    prior=conn.execute("SELECT close,source_sha256 FROM daily_closes WHERE identity=? AND session_date=?",key).fetchone()
    derived=conn.execute("SELECT close,source_sha256 FROM intraday_derived_closes WHERE identity=? AND session_date=? AND interval_minutes=1",key).fetchone()
    origin=conn.execute("SELECT 1 FROM ingestions WHERE origin=? AND identity=? AND source_sha256=?",
                        (row["legacy_origin"],key[0],old[1])).fetchone()
    if not origin or (derived is not None and not audit.same(derived[0],old[0])):
        raise ValueError("Original ingestion or intraday-derived evidence conflicts: "+str(key))
    journal_exists=conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='close_convention_migrations'").fetchone()
    journal=conn.execute("SELECT legacy_close,legacy_source_sha256,daily_close,daily_source_sha256 FROM close_convention_migrations WHERE identity=? AND session_date=?",key).fetchone() if journal_exists else None
    if journal is not None:
        if journal!=(*old,*new) or prior!=new or derived is None:
            raise ValueError("Previously migrated evidence changed: "+str(key))
        return "already_migrated"
    if prior!=old:raise ValueError("Canonical row no longer matches reviewed evidence: "+str(key))
    return "eligible"


def apply_rows(conn,plan):
    """Caller owns transaction. Validate every row before modifying any row."""
    states=[inspect_row(conn,row) for row in plan]
    conn.execute(SCHEMA)
    now=datetime.now(timezone.utc).isoformat()
    counts=Counter()
    origins=Counter()
    for row,state in zip(plan,states):
        counts[state]+=1
        if state!="eligible":continue
        key=(row["identity"],row["session"])
        old=(row["legacy_close"],row["legacy_source_sha256"])
        new=(row["daily_close"],row["daily_source_sha256"])
        conn.execute("INSERT OR IGNORE INTO intraday_derived_closes VALUES(?,?,1,?,?)",(*key,*old))
        conn.execute("INSERT INTO close_convention_migrations VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (*key,*old,*new,row["verified_minute_source_sha256"],row["legacy_origin"],row["audit_sha256"],now))
        changed=conn.execute("UPDATE daily_closes SET close=?,source_sha256=? WHERE identity=? AND session_date=? AND close=? AND source_sha256=?",
                             (*new,*key,*old))
        if changed.rowcount!=1:raise ValueError("Canonical row changed during migration")
        origins[(key[0],new[1])]+=1
    for (identity,digest),count in origins.items():
        conn.execute("INSERT OR IGNORE INTO ingestions VALUES(?,?,?,?,?)",(MIGRATION_ORIGIN,identity,digest,count,now))
    return dict(counts)


def require_offline():
    try:
        with socket.create_connection(("127.0.0.1",8765),timeout=1):
            pass
    except OSError:return
    raise ValueError("Stop QuantLab and finish all local data jobs before applying migration")


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shared-root",type=Path,default=service.ROOT)
    p.add_argument("--report",type=Path,required=True)
    p.add_argument("--expected-count",type=int,required=True)
    p.add_argument("--apply",action="store_true")
    p.add_argument("--confirm-reviewed",action="store_true")
    a=p.parse_args()
    if not 1<=a.expected_count<=2000:p.error("Expected count must be 1-2000")
    if a.apply and not a.confirm_reviewed:p.error("Apply requires --confirm-reviewed")
    root=a.shared_root.resolve();service.DATA=root/"data"
    if a.apply:require_offline()
    plan=build_plan(service.DATA,a.report,a.expected_count,lambda s:print(s,flush=True))
    path=database_file(shared.database_path())
    results=root/"results";results.mkdir(exist_ok=True)
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=10)) as conn:
        conn.execute("PRAGMA query_only=ON");conn.execute("BEGIN")
        counts=Counter(inspect_row(conn,row) for row in plan)
        capacity=backup_capacity(conn,path,results) if counts.get("eligible") else None
    print("MIGRATION PLAN "+json.dumps({"counts":dict(counts),"backup_capacity":capacity,"by_bank":dict(Counter(r["identity"] for r in plan)),
                                       "official_exchange_close_verified":False}),flush=True)
    if not a.apply:return
    require_offline()
    with shared.LOCK, closing(sqlite3.connect(path,timeout=10)) as conn:
        # Reserve the writer before the backup so another writer cannot
        # change the committed source between backup and migration.
        conn.execute("BEGIN IMMEDIATE")
        try:
            current=Counter(inspect_row(conn,row) for row in plan)
            if current.get("eligible"):
                capacity=backup_capacity(conn,path,results)
                print("BACKUP CAPACITY "+json.dumps(capacity),flush=True)
                pages=conn.execute("PRAGMA page_count").fetchone()[0]
                backup=create_backup(path,results,plan,pages,lambda msg:print(msg,flush=True))
                print("BACKUP "+str(backup),flush=True)
            else:
                print("BACKUP SKIPPED: already migrated; republishing views only",flush=True)
            applied=apply_rows(conn,plan)
            conn.commit()
        except BaseException:
            conn.rollback();raise
    # If publishing fails, rerun this same reviewed migration. The journal
    # recognizes already-migrated rows and preserves the original prices.
    view=shared.publish_views()
    print("MIGRATION COMPLETE "+json.dumps({"counts":applied,"views":view,
                                           "provider_requests":0,"original_candle_mutations":0,
                                           "official_exchange_close_verified":False}),flush=True)

if __name__=="__main__":main()
