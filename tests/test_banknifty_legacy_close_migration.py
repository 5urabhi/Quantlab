import sqlite3
import unittest
from contextlib import closing
from datetime import date
from scripts import migrate_banknifty_legacy_closes as m

class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
        CREATE TABLE daily_closes(identity TEXT,session_date TEXT,close REAL,source_sha256 TEXT,PRIMARY KEY(identity,session_date));
        CREATE TABLE intraday_derived_closes(identity TEXT,session_date TEXT,interval_minutes INTEGER,close REAL,source_sha256 TEXT,PRIMARY KEY(identity,session_date,interval_minutes));
        CREATE TABLE ingestions(origin TEXT,identity TEXT,source_sha256 TEXT,observed_rows INTEGER,ingested_utc TEXT,PRIMARY KEY(origin,identity,source_sha256));
        """)
        self.old="a"*64;self.new="b"*64;self.minute="c"*64
        self.key=("NSE_EQ:1023","2026-08-03")
        self.conn.execute("INSERT INTO daily_closes VALUES(?,?,?,?)",(*self.key,361.4,self.old))
        self.conn.execute("INSERT INTO ingestions VALUES(?,?,?,?,?)",(m.ORIGIN,self.key[0],self.old,1,"2026-11-29"))
        self.row={"identity":self.key[0],"session":self.key[1],"shared_daily":{"close":361.4,"source_sha256":self.old},
                  "daily":{"close":371.7},"continuous":{"close":361.4}}
        self.legacy={"left":date(2026,8,3),"right":date(2026,10,14),"digest":self.old,
                     "closes":{self.key[1]:361.4},"bars":{self.key[1]:360}}
        self.minute_row={"close":361.4,"complete_normal_grid":True,"observed_normal_grid_minutes":360}
    def plan(self):
        return m.candidate(self.row,self.legacy,{"close":371.7},self.minute_row,self.new,self.minute,"d"*64)
    def test_preserves_original_and_is_idempotent(self):
        plan=self.plan()
        self.assertEqual(m.apply_rows(self.conn,[plan]),{"eligible":1})
        self.assertEqual(self.conn.execute("SELECT close,source_sha256 FROM daily_closes").fetchone(),(371.7,self.new))
        self.assertEqual(self.conn.execute("SELECT close,source_sha256 FROM intraday_derived_closes").fetchone(),(361.4,self.old))
        self.assertEqual(self.conn.execute("SELECT legacy_close,legacy_source_sha256 FROM close_convention_migrations").fetchone(),(361.4,self.old))
        self.assertEqual(m.apply_rows(self.conn,[plan]),{"already_migrated":1})
    def test_incomplete_or_unproven_legacy_row_rejected(self):
        self.minute_row["complete_normal_grid"]=False
        with self.assertRaisesRegex(ValueError,"evidence disagrees"):self.plan()
        self.minute_row["complete_normal_grid"]=True
        self.legacy["digest"]="e"*64
        with self.assertRaisesRegex(ValueError,"evidence disagrees"):self.plan()
    def test_conflicting_derived_or_changed_canonical_block(self):
        plan=self.plan()
        self.conn.execute("INSERT INTO intraday_derived_closes VALUES(?,?,1,?,?)",(*self.key,362.,self.minute))
        with self.assertRaisesRegex(ValueError,"conflicts"):m.apply_rows(self.conn,[plan])
        self.assertEqual(self.conn.execute("SELECT close FROM daily_closes").fetchone()[0],361.4)
    def test_missing_ingestion_blocks(self):
        self.conn.execute("DELETE FROM ingestions")
        with self.assertRaisesRegex(ValueError,"conflicts"):m.apply_rows(self.conn,[self.plan()])

if __name__=="__main__":unittest.main()
