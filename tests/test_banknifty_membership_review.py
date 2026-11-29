from unittest import TestCase
from workstation_api import banknifty_membership_review as r

class ReviewTests(TestCase):
    def setUp(self):
        self.anchor={s:f"NSE_EQ:{i+1}" for i,s in enumerate(sorted(r.SYMBOLS))}
    def test_bounded_reconstruction_preserves_pinned(self):
        days=["2026-10-13","2026-10-14","2026-11-26","2026-11-27"]
        out,meta=r.reconstruct(days,self.anchor,{"2026-10-13":self.anchor},[])
        self.assertEqual(set(out),{"2026-10-14","2026-11-26"})
        self.assertFalse(meta["independently_certified"])
    def test_contradictory_evidence_blocks_entire_bridge(self):
        different=dict(self.anchor);different["HDFCBANK"]="NSE_EQ:1000"
        out,meta=r.reconstruct(["2026-10-14"],self.anchor,{"2026-11-26":different},[])
        self.assertEqual(out,{})
        self.assertEqual(meta["state"],"overlap_conflict")
    def test_unresolved_anchor_or_conflict_blocks(self):
        for anchor,conflicts in (({},[]),(self.anchor,["2026-10-20"])):
            out,_=r.reconstruct(["2026-10-14"],anchor,{},conflicts)
            self.assertEqual(out,{})
