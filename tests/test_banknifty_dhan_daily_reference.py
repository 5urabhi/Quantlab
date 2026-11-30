from datetime import date,datetime,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from index_research.dhan_data import Instrument
from workstation_api import banknifty_dhan_daily_reference as r,service

class DailyBrokerReferenceTests(TestCase):
    def setUp(self):
        temp=TemporaryDirectory();self.addCleanup(temp.cleanup)
        p=patch.object(service,"DATA",Path(temp.name)/"data");p.start();self.addCleanup(p.stop)
        self.inst=Instrument("BANKNIFTY_INDEX","25","IDX_I","INDEX")
        p=patch.object(r.index_spot,"resolve_with_evidence",return_value=(self.inst,"fixture"));p.start();self.addCleanup(p.stop)
        self.first=date(2025,1,1);self.stop=date(2026,1,3)
        self.now=datetime(2026,1,5,tzinfo=timezone.utc)
        self.calls=[]
    def fetch(self,endpoint,body):
        self.calls.append((endpoint,body))
        stamp=datetime.fromisoformat(body["fromDate"]+"T00:00:00+05:30").timestamp()
        return {"timestamp":[stamp],"open":[100],"high":[103],"low":[99],"close":[102],"volume":[0]}
    def test_bounded_resumable_windows_no_exchange_claim(self):
        a=r.sync(self.first,self.stop,download=True,fetcher=self.fetch,now=self.now)
        self.assertEqual(a["provider_requests"],2)
        self.assertEqual(a["observed_dates"],2)
        self.assertEqual(a["state"],"complete_requested_windows")
        self.assertFalse(a["independent_exchange_reference"])
        b=r.sync(self.first,self.stop,download=True,fetcher=self.fetch,now=self.now)
        self.assertEqual(b["provider_requests"],0)
        self.assertEqual(b["rows"],a["rows"])
        self.assertEqual(len(self.calls),2)
        self.assertTrue(all(x["state"]=="reused" for x in b["windows"]))
    def test_read_only_missing_and_stop_after_failure(self):
        a=r.sync(self.first,self.stop,now=self.now)
        self.assertEqual(a["provider_requests"],0)
        self.assertEqual(a["state"],"partial")
        def fail(endpoint,body):
            self.calls.append(body);raise RuntimeError("provider unavailable")
        b=r.sync(self.first,self.stop,download=True,fetcher=fail,now=self.now)
        self.assertEqual(b["provider_requests"],1)
        self.assertEqual(b["windows"][0]["state"],"blocked")
    def test_duplicate_dates_rejected(self):
        body=r._body(self.inst,self.first,self.stop)
        data=self.fetch("/charts/historical",body)
        for key in data:data[key]*=2
        with self.assertRaises(ValueError):r._normalize(data,self.inst,self.first,self.stop)
    def test_comparison_no_closure_assumption(self):
        a=r.sync(self.first,self.stop,download=True,fetcher=self.fetch,now=self.now)
        out=r.compare_audit(a,{"from_inclusive":self.first.isoformat(),"to_exclusive":self.stop.isoformat(),
                  "calendar":{"unclassified_weekdays":["2025-01-01","2025-01-02"],"regular_expected_dates":[]}})
        self.assertEqual(out["unclassified_with_broker_daily_activity"],["2025-01-01"])
        self.assertEqual(out["unclassified_without_broker_daily_activity"],["2025-01-02"])
