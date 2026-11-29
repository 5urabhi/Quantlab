"""Import official, reviewed Nifty Bank weight CSV exports for research only."""
import argparse
import csv
import json
from pathlib import Path
from workstation_api import banknifty_research_weights as w

def main():
    p=argparse.ArgumentParser(description=__doc__)
    g=p.add_mutually_exclusive_group(required=True)
    g.add_argument("--template",type=Path)
    g.add_argument("--manifest",type=Path)
    g.add_argument("--status",action="store_true")
    p.add_argument("--confirm-reviewed",action="store_true")
    a=p.parse_args()
    if a.template:
        with a.template.open("x",encoding="utf-8",newline="") as f:
            csv.writer(f).writerow(w.FIELDS)
        print("TEMPLATE",a.template)
    elif a.status:
        records,audit=w.load()
        print(json.dumps({"audit":audit,"snapshots":[{k:r[k] for k in ("snapshot_date","effective_date","published_at","available_at","retrieved_at","receipt_sha256")} for r in records]},indent=2))
    else:
        rows=w.import_manifest(a.manifest,confirmed=a.confirm_reviewed)
        print(json.dumps({"imported":len(rows),"receipts":[r["receipt_sha256"] for r in rows]},indent=2))

if __name__=="__main__":main()
