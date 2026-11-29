import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from datetime import date
from workstation_api import options_history_sync as s, service

class ReceiptAuditTests(unittest.TestCase):
    def test_corrupt_receipt_named_and_preserved(self):
        with TemporaryDirectory() as tmp, patch.object(service,"DATA",Path(tmp)):
            root=Path(tmp)/"dhan_expired_options";root.mkdir()
            p=root/("a"*64+".json");p.write_text("{broken")
            errors=[]
            _,_,n=s._saved_windows(date(2026,10,1),date(2026,10,3),0,rejections=errors)
            self.assertEqual(n,1)
            self.assertEqual(errors,[{"file":p.name,"reason":"invalid_json"}])
            self.assertEqual(p.read_text(),"{broken")
    def test_fixed_reason_labels_do_not_echo_payload(self):
        self.assertEqual(s.receipt_error_reason(ValueError("Receipt integrity mismatch")),"payload_hash_or_data_structure")
        self.assertEqual(s.receipt_error_reason(ValueError("arbitrary private content")),"other_validation_error")
