import unittest
from scripts import benchmark_dhan_feeds as f


class FeedLabTests(unittest.TestCase):
    def test_protocol_and_matching(self):
        f.self_test()

    def test_repeated_states_not_matched(self):
        a={"bid":[[100,30,1]],"ask":[[101,30,1]],"mono_ns":1}
        b={**a,"bid":[[99,30,1]],"mono_ns":2}
        c={**a,"mono_ns":3}
        self.assertEqual(f.compare([a,b,c],[a])["matched_unambiguous_changes"],0)

    def test_empty_cadence(self):
        self.assertIsNone(f.cadence([])["gap_ms"])

    def test_crossed_book(self):
        with self.assertRaises(ValueError):
            f.validate_book([[101,30,1]],[[100,30,1]])

    def test_invalid_length(self):
        with self.assertRaises(ValueError):
            f.decode_full(f.FULL_HEADER.pack(8,162,2,123))

    def test_no_match_outside_window(self):
        a={"bid":[[100,30,1]],"ask":[[101,30,1]],"mono_ns":1}
        b={**a,"mono_ns":3_000_000_001}
        self.assertEqual(f.compare([a],[b])["matched_unambiguous_changes"],0)


if __name__=="__main__":
    unittest.main()
