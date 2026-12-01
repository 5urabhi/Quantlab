"""Fast scanner reads only recent committed original recorder IDs."""
from datetime import datetime,timedelta,timezone
from unittest import TestCase
from unittest.mock import patch
from contextlib import contextmanager
import sqlite3

from workstation_api import spread_scanner as scanner,spread_execution_gate as gate,auto_option_depth as recorder


class SecondLevelSpreadTests(TestCase):
    def test_recent_lookup_skips_stale_and_uncommitted_ids(self):
        now=datetime(2026,11,26,4,0,tzinfo=timezone.utc)
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE live_depth_books(identity TEXT,received_utc TEXT,book_json TEXT,packet_pair_sha256 TEXT,PRIMARY KEY(identity,received_utc))")
        for identity,age in (("NSE_FNO:123",1),("NSE_FNO:123",5),("NSE_FNO:456",12),("NSE_FNO:789",1)):
            db.execute("INSERT INTO live_depth_books VALUES(?,?,?,?)",(identity,(now-timedelta(seconds=age)).isoformat(timespec="microseconds"),"{}",str(age)))
        state={"latest":{key:{"received_utc":(now-timedelta(seconds=age)).isoformat()} for key,age in
                         (("NSE_FNO:123",1),("NSE_FNO:456",12),("NSE_FNO:999",1))}}
        @contextmanager
        def connection():
            yield db
        with patch.object(recorder,"STATE",state),patch.object(scanner.live_market,"_database",connection):
            day,rows,capped=scanner._recent_saved_books("2026-11-26",now)
        self.assertEqual(day,"2026-11-26")
        self.assertEqual([r[0] for r in rows],["NSE_FNO:123"])
        self.assertEqual(rows[0][3],"1")
        self.assertFalse(capped)

    def test_empty_recent_scope_never_reads_history(self):
        now=datetime(2026,11,26,4,0,tzinfo=timezone.utc)
        with patch.object(recorder,"STATE",{"latest":{}}),patch.object(scanner.live_market,"_database") as db:
            self.assertEqual(scanner._recent_saved_books("2026-11-26",now),("2026-11-26",[],False))
            self.assertEqual(gate.recent_depth_receipts(day="2026-11-26",now=now,identities=[]),{})
            self.assertEqual(gate.recent_trade_activity(day="2026-11-26",now=now,identities=[]),{})
            db.assert_not_called()

    def test_scoped_evidence_queries_exclude_unselected_contracts(self):
        now=datetime(2026,11,26,4,0,tzinfo=timezone.utc)
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE live_depth_books(identity TEXT,received_utc TEXT,packet_pair_sha256 TEXT)")
        db.execute("CREATE TABLE dhan_option_live_events(identity TEXT,received_utc TEXT,exchange_trade_utc TEXT,kind TEXT,volume INTEGER)")
        for ident in ("NSE_FNO:123","NSE_FNO:456"):
            for age,volume in ((20,100),(10,200)):
                stamp=(now-timedelta(seconds=age)).isoformat(timespec="microseconds")
                db.execute("INSERT INTO live_depth_books VALUES(?,?,?)",(ident,stamp,str(age)))
                db.execute("INSERT INTO dhan_option_live_events VALUES(?,?,?,?,?)",(ident,stamp,stamp,"quote",volume))
        @contextmanager
        def connection():
            yield db
        with patch.object(scanner.live_market,"_init_db"),patch.object(scanner.live_market,"_database",connection):
            depth=gate.recent_depth_receipts(day="2026-11-26",now=now,identities=["NSE_FNO:123"])
            trades=gate.recent_trade_activity(day="2026-11-26",now=now,identities=["NSE_FNO:123"])
        self.assertEqual(set(depth),{"NSE_FNO:123"})
        self.assertEqual(set(trades),{"NSE_FNO:123"})
        self.assertEqual(depth["NSE_FNO:123"]["packet_receipts_120s"],2)
        self.assertEqual(trades["NSE_FNO:123"]["cumulative_volume_delta_units"],100)
