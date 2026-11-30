from datetime import datetime,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from io import BytesIO
from zipfile import ZipFile
import csv
import httpx
from workstation_api import banknifty_weight_sync as s,banknifty_pdf_weights as p,banknifty_research_weights as w

TEXT=("Constituents of NIFTY Bank\nOctober 30, 2026\n"
      "Symbol  Security Name  Index Mcap  Weightage\nIndustry  Close Price\n(Rs. Crores)  (%)\n"+
      "\n".join(f"{x}  Bank Ltd.  Financial Services  100.00  1000  20.00" for x in "ABCDE")+
      "\nDisclaimer: Reference only.\n")

def archive():
    out=BytesIO()
    with ZipFile(out,"w") as z:z.writestr("NIFTY_Bank_Oct2026.pdf",b"%PDF-1.4 fixture")
    return out.getvalue()

class WeightSyncTests(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.local=self.root/"inbox";self.local.mkdir()
        mock=patch.object(w,"folder",return_value=self.root/"weights");mock.start();self.addCleanup(mock.stop)
        mock=patch.object(p,"extract_text",return_value=TEXT);mock.start();self.addCleanup(mock.stop)
        p._parse.cache_clear();self.addCleanup(p._parse.cache_clear)

    def test_60_months(self):
        months=s.month_keys("2021-11","2026-10")
        self.assertEqual(len(months),60)
        self.assertEqual(s.filename(months[-1]),"indices_dataOct2026.zip")

    def test_local_import_resumes_without_network_and_does_not_invent_publication(self):
        f=self.local/"indices_dataOct2026.zip";f.write_bytes(archive())
        args=(self.local,"2026-09","2026-10")
        with patch.object(s.httpx,"Client",side_effect=AssertionError("No network")):
            first=s.sync(*args,confirmed=True)
            second=s.sync(*args,confirmed=True)
        self.assertEqual(first["imports"],[f.name]);self.assertEqual(second["reused_originals"],[f.name])
        self.assertEqual(second["network_requests"],0)
        self.assertEqual(second["missing_months"],["2026-09"])
        self.assertEqual(second["observation_only_months"],["2026-10"])

    def test_consent_required_before_network(self):
        with patch.object(s.httpx,"Client",side_effect=AssertionError("No network")):
            with self.assertRaises(ValueError):s.sync(self.local,"2026-10","2026-10",confirmed=True,download_authorized=True)
            with self.assertRaises(ValueError):s.sync(self.local,"2026-10","2026-10",confirmed=True,download_authorized=True,
                                                     written_consent=True,permission_reference="YOUR_PERMISSION_REFERENCE")

    def test_authorized_download_then_reuse(self):
        calls=[]
        def fetch(request):
            calls.append(str(request.url));return httpx.Response(200,content=archive())
        with httpx.Client(transport=httpx.MockTransport(fetch)) as client:
            args=(self.local,"2026-10","2026-10")
            opts=dict(confirmed=True,download_authorized=True,written_consent=True,permission_reference="test permission",client=client,pace=lambda _:None)
            a=s.sync(*args,**opts);b=s.sync(*args,**opts)
        self.assertEqual(a["network_requests"],1);self.assertEqual(b["network_requests"],0)
        self.assertEqual(calls,[s.source_url("2026-10")])
        self.assertEqual(a["months_with_snapshots"],1)

    def test_rate_limit_stops_without_retry(self):
        with httpx.Client(transport=httpx.MockTransport(lambda _:httpx.Response(429))) as client:
            r=s.sync(self.local,"2026-09","2026-10",confirmed=True,download_authorized=True,written_consent=True,
                     permission_reference="test permission",client=client,pace=lambda _:None)
        self.assertEqual(r["network_requests"],1)
        self.assertEqual(r["download_results"],{"2026-09":"rate_limited_stop"})

    def test_hash_bound_publication_evidence(self):
        f=self.local/"indices_dataOct2026.zip";f.write_bytes(archive())
        with (self.local/"publication_evidence.csv").open("w",newline="") as h:
            a=csv.writer(h);a.writerow(s.PUBLICATION_FIELDS);a.writerow([f.name,"0"*64,"2026-11-02","https://niftyindices.com/reports/monthly-reports"])
        r=s.sync(self.local,"2026-10","2026-10",confirmed=True)
        self.assertEqual(r["months_with_snapshots"],0);self.assertIn(f.name,r["errors"])
        with (self.local/"publication_evidence.csv").open("w",newline="") as h:
            a=csv.writer(h);a.writerow(s.PUBLICATION_FIELDS);a.writerow([f.name,w.digest(f.read_bytes()),"2026-11-02","https://niftyindices.com/reports/monthly-reports"])
        r=s.sync(self.local,"2026-10","2026-10",confirmed=True)
        self.assertEqual(r["publication_supported_months"],1)

    def test_worker_inbox_requires_explicit_enable_and_no_network(self):
        state={};now=datetime(2026,11,29,12,tzinfo=timezone.utc)
        with patch.object(s,"inbox",return_value=self.local),patch.object(s.httpx,"Client",side_effect=AssertionError("No network")):
            self.assertEqual(s.maintenance_summary(state,now)["state"],"local_inbox_not_enabled")
            s.enable_inbox(confirmed=True)
            (self.local/"indices_dataOct2026.zip").write_bytes(archive())
            self.assertEqual(s.maintenance_summary(state,now)["months_with_snapshots"],1)
            s.maintenance_summary(state,now)
            self.assertTrue(s.maintenance_summary(state,now)["scan_reused"])
