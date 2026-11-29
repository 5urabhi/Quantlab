"""Import reviewed Nifty Bank CSV exports or original monthly PDF archives."""
import argparse
import csv
import json
from pathlib import Path
from workstation_api import banknifty_research_weights as w,banknifty_pdf_weights as pdf

def main():
    p=argparse.ArgumentParser(description=__doc__)
    g=p.add_mutually_exclusive_group(required=True)
    g.add_argument("--template",type=Path)
    g.add_argument("--manifest",type=Path)
    g.add_argument("--status",action="store_true")
    g.add_argument("--pdf-archive",type=Path,help="Original monthly NSE Indices ZIP or Nifty Bank PDF")
    p.add_argument("--source-url",default="https://www.niftyindices.com/reports/monthly-reports")
    p.add_argument("--published-at",help="Only if separately verified; date or timezone-aware timestamp")
    p.add_argument("--publication-evidence-url",help="Official publication evidence, not ZIP file modification time")
    p.add_argument("--confirm-reviewed",action="store_true")
    a=p.parse_args()
    if a.template:
        with a.template.open("x",encoding="utf-8",newline="") as f:
            csv.writer(f).writerow(w.FIELDS)
        print("TEMPLATE",a.template)
    elif a.status:
        records,audit=w.load()
        print(json.dumps({"audit":audit,"snapshots":[{k:r.get(k) for k in ("snapshot_date","effective_date","published_at","available_at","retrieved_at","receipt_sha256","availability_basis","weight_granularity")} for r in records]},indent=2))
    elif a.pdf_archive:
        row=pdf.import_file(a.pdf_archive,a.source_url,confirmed=a.confirm_reviewed,published_at=a.published_at,
                            publication_evidence_url=a.publication_evidence_url)
        print(json.dumps({k:v for k,v in row.items() if k!="constituent_rows"},indent=2))
    else:
        rows=w.import_manifest(a.manifest,confirmed=a.confirm_reviewed)
        print(json.dumps({"imported":len(rows),"receipts":[r["receipt_sha256"] for r in rows]},indent=2))

if __name__=="__main__":main()
