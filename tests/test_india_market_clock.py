"""IST calendar contract across US, UTC and Indian host settings."""
from datetime import date, datetime, timezone
import os
import time
from unittest import TestCase
from zoneinfo import ZoneInfo

from workstation_api.india_market_clock import india_today, india_day_bounds_utc


class IndianMarketClockTests(TestCase):
    def test_midnight_ist_is_independent_of_host_timezone(self):
        before=datetime(2026,11,29,18,29,59,tzinfo=timezone.utc)
        after=datetime(2026,11,29,18,30,tzinfo=timezone.utc)
        old=os.environ.get("TZ")
        try:
            for tz in ("America/Los_Angeles","UTC","Asia/Kolkata"):
                with self.subTest(tz=tz):
                    os.environ["TZ"]=tz
                    time.tzset()
                    self.assertEqual(india_today(before),date(2026,11,29))
                    self.assertEqual(india_today(after),date(2026,11,30))
                    self.assertEqual(india_today(after.astimezone(ZoneInfo(tz))),date(2026,11,30))
                    self.assertEqual(india_day_bounds_utc(date(2026,11,30),date(2026,12,1)),
                        ("2026-11-29T18:30:00+00:00","2026-11-30T18:30:00+00:00"))
        finally:
            if old is None:
                os.environ.pop("TZ",None)
            else:
                os.environ["TZ"]=old
            time.tzset()

    def test_naive_inputs_fail_closed(self):
        with self.assertRaises(ValueError):
            india_today(datetime(2026,11,30))
        with self.assertRaises(ValueError):
            india_day_bounds_utc(date(2026,11,30),date(2026,11,30))
