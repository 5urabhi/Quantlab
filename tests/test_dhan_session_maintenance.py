"""Offline safety regression for opt-in Dhan-Web token renewal."""
from __future__ import annotations

from pathlib import Path
from datetime import datetime, timezone
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
import json
import os

from dotenv import dotenv_values

from workstation_api import dhan_session_maintenance as session


class MockResponse:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode()
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return None
    def read(self, limit=-1):
        return self.payload[:limit]


class RenewalTests(TestCase):
    def setUp(self):
        session.BLOCKED_FINGERPRINT = ""
        session.BLOCKED_UNTIL = 0
        session.COOLDOWN_UNTIL = 0
        session.PENDING_ROTATION = None
        self.addCleanup(setattr,session,"PENDING_ROTATION",None)
        market=patch.object(session.auto_option_depth,"_market_open",return_value=False)
        market.start();self.addCleanup(market.stop)

    def test_explicit_opt_in_is_required(self):
        with patch.object(session.auto_option_depth, "_config",
                          return_value={"enabled": True,
                                        "allow_token_renewal": False}), \
             patch.object(session.dhan_auth, "check_profile") as check:
            value = session.maintain()
        self.assertEqual(value["state"], "not_authorized")
        check.assert_not_called()

    def test_long_valid_token_never_renewed(self):
        with patch.object(session.auto_option_depth, "_config",
                          return_value={"enabled": True,
                                        "allow_token_renewal": True}), \
             patch.object(session,"_local_credentials_match",return_value=True), \
             patch.dict(os.environ, {"DHAN_ACCESS_TOKEN": "VALID_OLD_TOKEN_123456789"}), \
             patch.object(session.dhan_auth, "check_profile",
                          return_value={"ok": True, "token_valid": True,
                                        "seconds_remaining": 36000}), \
             patch.object(session.dhan_option_chain, "_client_id") as ident:
            value = session.maintain()
        self.assertEqual(value["state"], "valid")
        ident.assert_not_called()

    def test_expired_token_requires_user_reauthentication(self):
        with patch.object(session.auto_option_depth, "_config",
                          return_value={"enabled": True,
                                        "allow_token_renewal": True}), \
             patch.dict(os.environ, {"DHAN_ACCESS_TOKEN": "EXPIRED_TOKEN_123456789"}), \
             patch.object(session.dhan_auth, "check_profile",
                          return_value={"ok": False, "token_valid": False}):
            value = session.maintain()
        self.assertEqual(value["state"], "reauthorization_required")

    def test_pre_expiry_web_token_rotates_only_private_local_file(self):
        old = "VALID_OLD_DHAN_WEB_TOKEN_123456789"
        new = "VALID_NEW_DHAN_WEB_TOKEN_123456789"
        with TemporaryDirectory() as temp:
            target = Path(temp) / ".env"
            target.write_text('DHAN_ACCESS_TOKEN="' + old + '"\n', encoding="utf-8")
            target.chmod(0o600)
            with patch.object(session.service, "ROOT", Path(temp)), \
                 patch.object(session.auto_option_depth, "_config",
                              return_value={"enabled": True,
                                            "allow_token_renewal": True}), \
                 patch.dict(os.environ, {"DHAN_ACCESS_TOKEN": old}), \
                 patch.object(session.dhan_auth, "check_profile",
                              return_value={"ok": True, "token_valid": True,
                                            "seconds_remaining": 2400}), \
                 patch.object(session.dhan_option_chain, "_client_id",
                              return_value="1000001234"):
                def vendor(request, timeout):
                    self.assertEqual(request.full_url, session.RENEW_URL)
                    self.assertEqual(request.get_method(), "GET")
                    self.assertEqual(timeout, 15)
                    return MockResponse({"accessToken": new})
                value = session.maintain(opener=vendor)
                self.assertEqual(value["state"], "renewed")
                self.assertEqual(os.environ["DHAN_ACCESS_TOKEN"], new)
                self.assertEqual(dotenv_values(target)["DHAN_ACCESS_TOKEN"], new)
                self.assertNotIn(old, target.read_text())
                self.assertNotIn(old, str(value))
                self.assertNotIn(new, str(value))

    def test_missing_private_file_never_invalidates_valid_token(self):
        token = "VALID_OLD_DHAN_WEB_TOKEN_123456789"
        with TemporaryDirectory() as temp:
            with patch.object(session.service, "ROOT", Path(temp)), \
                 patch.object(session.auto_option_depth, "_config",
                              return_value={"enabled": True,
                                            "allow_token_renewal": True}), \
                 patch.dict(os.environ, {"DHAN_ACCESS_TOKEN": token}), \
                 patch.object(session.dhan_auth, "check_profile",
                              return_value={"ok": True, "token_valid": True,
                                            "seconds_remaining": 2400}), \
                 patch.object(session.dhan_option_chain, "_client_id") as ident:
                value = session.maintain()
                self.assertEqual(value["state"], "private_storage_needed")
                ident.assert_not_called()

    def test_rejected_renewal_does_not_leak_provider_body_or_token(self):
        old = "VALID_OLD_DHAN_WEB_TOKEN_123456789"
        with TemporaryDirectory() as temp:
            target = Path(temp) / ".env"
            target.write_text('DHAN_ACCESS_TOKEN="' + old + '"\n')
            target.chmod(0o600)
            with patch.object(session.service, "ROOT", Path(temp)), \
                 patch.object(session.auto_option_depth, "_config",
                              return_value={"enabled": True,
                                            "allow_token_renewal": True}), \
                 patch.dict(os.environ, {"DHAN_ACCESS_TOKEN": old}), \
                 patch.object(session.dhan_auth, "check_profile",
                              return_value={"ok": True, "token_valid": True,
                                            "seconds_remaining": 2400}), \
                 patch.object(session.dhan_option_chain, "_client_id",
                              return_value="1000001234"):
                def denied(request, timeout):
                    raise HTTPError(request.full_url, 401, "secret broker response",
                                    {}, None)
                value = session.maintain(opener=denied)
            self.assertEqual(value["state"], "provider_renewal_unavailable")
            self.assertNotIn(old, str(value))
            self.assertNotIn("secret broker response", str(value))
            self.assertEqual(dotenv_values(target)["DHAN_ACCESS_TOKEN"], old)


    def test_renewal_consent_independent_of_recorder(self):
        with patch.object(session.auto_option_depth,"_config",return_value={"enabled":False,"allow_token_renewal":True}), \
             patch.dict(os.environ,{"DHAN_ACCESS_TOKEN":"VALID_OLD_TOKEN_123456789"}), \
             patch.object(session.dhan_auth,"check_profile",return_value={"ok":True,"token_valid":True,"seconds_remaining":36000}), \
             patch.object(session,"_local_credentials_match",return_value=True):
            self.assertEqual(session.maintain()["state"],"valid")

    def test_quiet_window_and_preopen(self):
        # Monday 08:30 IST: a token expiring at 14:30 should be renewed pre-open.
        preopen=datetime(2026,11,30,3,0,tzinfo=timezone.utc)
        self.assertTrue(session._due(6*3600,preopen))
        self.assertFalse(session._due(10*3600,preopen))
        intraday=datetime(2026,11,30,5,0,tzinfo=timezone.utc)
        with patch.object(session.auto_option_depth,"_config",return_value={"allow_token_renewal":True}), \
             patch.object(session.auto_option_depth,"_market_open",return_value=True), \
             patch.object(session.dhan_auth,"check_profile",return_value={"ok":True,"token_valid":True,"seconds_remaining":3600}), \
             patch.object(session,"_local_credentials_match",return_value=True), \
             patch.dict(os.environ,{"DHAN_ACCESS_TOKEN":"VALID_OLD_TOKEN_123456789"}), \
             patch.object(session,"_rotate") as rotate:
            self.assertEqual(session.maintain(now=intraday)["state"],"waiting_for_quiet_window")
            rotate.assert_not_called()

    def test_profile_cooldown_and_unknown_expiry_do_not_rotate(self):
        with patch.object(session.auto_option_depth,"_config",return_value={"allow_token_renewal":True}), \
             patch.dict(os.environ,{"DHAN_ACCESS_TOKEN":"VALID_OLD_TOKEN_123456789"}), \
             patch.object(session.dhan_auth,"check_profile",return_value={"ok":False,"token_valid":None,"code":"profile_rate_limited","provider_retry_after_seconds":900}) as check:
            self.assertEqual(session.maintain()["state"],"provider_cooldown")
            self.assertEqual(session.maintain()["state"],"provider_cooldown")
            self.assertEqual(check.call_count,1)
        session.COOLDOWN_UNTIL=0
        with patch.object(session.auto_option_depth,"_config",return_value={"allow_token_renewal":True}), \
             patch.dict(os.environ,{"DHAN_ACCESS_TOKEN":"VALID_OLD_TOKEN_123456789"}), \
             patch.object(session.dhan_auth,"check_profile",return_value={"ok":False,"token_valid":None}), \
             patch.object(session,"_rotate") as rotate:
            self.assertEqual(session.maintain()["state"],"profile_unverified")
            rotate.assert_not_called()

    def test_concurrent_credential_update_lock(self):
        with TemporaryDirectory() as temp, patch.object(session.service,"ROOT",Path(temp)):
            with session.credential_lock():
                with self.assertRaisesRegex(ValueError,"already in progress"):
                    with session.credential_lock():
                        self.fail("Concurrent rotation acquired the lock")
            with session.credential_lock():
                self.assertTrue((Path(temp)/".dhan_renewal.lock").is_file())

    def test_status_poll_is_secret_free_and_does_not_call_provider(self):
        with patch.object(session.auto_option_depth,"_config",return_value={"allow_token_renewal":True}), \
             patch.object(session.dhan_auth,"check_profile") as check, \
             patch.dict(os.environ,{"DHAN_ACCESS_TOKEN":"VALID_OLD_TOKEN_123456789"}):
            status=session.status()
            self.assertTrue(status["enabled"])
            self.assertNotIn("VALID_OLD_TOKEN_123456789",str(status))
            check.assert_not_called()


    def test_rotation_retries_failed_save_without_second_provider_request(self):
        old="VALID_OLD_DHAN_WEB_TOKEN_123456789"
        new="VALID_NEW_DHAN_WEB_TOKEN_123456789"
        with TemporaryDirectory() as temp:
            root=Path(temp);target=root/".env"
            target.write_text("DHAN_ACCESS_TOKEN="+old+"\n")
            target.chmod(0o600)
            with patch.object(session.service,"ROOT",root), \
                 patch.object(session.auto_option_depth,"_config",return_value={"allow_token_renewal":True}), \
                 patch.dict(os.environ,{"DHAN_ACCESS_TOKEN":old}), \
                 patch.object(session.dhan_auth,"check_profile",return_value={"ok":True,"token_valid":True,
                              "seconds_remaining":2400}), \
                 patch.object(session.dhan_option_chain,"_client_id",return_value="1000001234"), \
                 patch.object(session,"set_key",side_effect=OSError("simulated disk write failure")):
                result=session.maintain(opener=lambda *a,**kw:MockResponse({"data":{"accessToken":new}}))
                self.assertEqual(result["state"],"renewed_memory_only")
                self.assertEqual(os.environ["DHAN_ACCESS_TOKEN"],new)
                self.assertEqual(dotenv_values(target)["DHAN_ACCESS_TOKEN"],old)
                self.assertIsNotNone(session.PENDING_ROTATION)
            with patch.object(session.service,"ROOT",root), \
                 patch.object(session.auto_option_depth,"_config",return_value={"allow_token_renewal":True}), \
                 patch.dict(os.environ,{"DHAN_ACCESS_TOKEN":new}), \
                 patch.object(session.dhan_auth,"check_profile",return_value={"ok":True,"token_valid":True,
                              "seconds_remaining":86000}), \
                 patch.object(session.dhan_option_chain,"_client_id") as ident:
                def never_rotate(*args,**kwargs):
                    self.fail("Replacement already received; do not contact RenewToken again")
                result=session.maintain(opener=never_rotate)
                self.assertEqual(result["state"],"renewed")
                self.assertEqual(dotenv_values(target)["DHAN_ACCESS_TOKEN"],new)
                self.assertIsNone(session.PENDING_ROTATION)
                ident.assert_not_called()
                history=(root/".local-state"/"dhan-renewal-history.jsonl").read_text()
                self.assertNotIn(old,history)
                self.assertNotIn(new,history)
                self.assertNotIn("1000001234",history)
                self.assertIn("renewed_memory_only",history)
                self.assertIn("nested_accessToken",history)
                self.assertIn("replacement_saved",history)

    def test_unrecognized_success_response_is_audited_without_body(self):
        old="VALID_OLD_DHAN_WEB_TOKEN_123456789"
        secret="secret_body_do_not_log"
        with TemporaryDirectory() as temp:
            root=Path(temp);target=root/".env"
            target.write_text("DHAN_ACCESS_TOKEN="+old+"\n");target.chmod(0o600)
            with patch.object(session.service,"ROOT",root), \
                 patch.object(session.auto_option_depth,"_config",return_value={"allow_token_renewal":True}), \
                 patch.dict(os.environ,{"DHAN_ACCESS_TOKEN":old}), \
                 patch.object(session.dhan_auth,"check_profile",return_value={"ok":True,"token_valid":True,
                              "seconds_remaining":2400}), \
                 patch.object(session.dhan_option_chain,"_client_id",return_value="1000001234"):
                result=session.maintain(opener=lambda *a,**kw:MockResponse({"message":secret}))
                self.assertEqual(result["state"],"renewal_response_invalid")
                self.assertEqual(dotenv_values(target)["DHAN_ACCESS_TOKEN"],old)
                history=(root/".local-state"/"dhan-renewal-history.jsonl").read_text()
                self.assertIn("missing_accessToken",history)
                self.assertNotIn(secret,history)
                self.assertNotIn(old,history)
                self.assertNotIn(secret,str(result))

    def test_blocked_renewal_still_checks_for_invalidated_token(self):
        from hashlib import sha256
        import time
        old="VALID_OLD_DHAN_WEB_TOKEN_123456789"
        session.BLOCKED_FINGERPRINT=sha256(old.encode()).hexdigest()
        session.BLOCKED_UNTIL=time.monotonic()+900
        with patch.object(session.auto_option_depth,"_config",return_value={"allow_token_renewal":True}), \
             patch.dict(os.environ,{"DHAN_ACCESS_TOKEN":old}), \
             patch.object(session.dhan_auth,"check_profile",return_value={"ok":False,"token_valid":False}), \
             patch.object(session,"_rotate") as rotate:
            self.assertEqual(session.maintain()["state"],"reauthorization_required")
            rotate.assert_not_called()

    def test_force_does_not_bypass_authorization_or_market_guard(self):
        with patch.object(session.auto_option_depth,"_config",return_value={"allow_token_renewal":False}), \
             patch.object(session.dhan_auth,"check_profile") as check:
            self.assertEqual(session.maintain(force=True)["state"],"not_authorized")
            check.assert_not_called()
        with patch.object(session.auto_option_depth,"_config",return_value={"allow_token_renewal":True}), \
             patch.object(session.auto_option_depth,"_market_open",return_value=True), \
             patch.dict(os.environ,{"DHAN_ACCESS_TOKEN":"VALID_OLD_TOKEN_123456789"}), \
             patch.object(session.dhan_auth,"check_profile",return_value={"ok":True,"token_valid":True,"seconds_remaining":36000}), \
             patch.object(session,"_local_credentials_match",return_value=True), \
             patch.object(session,"_rotate") as rotate:
            self.assertEqual(session.maintain(force=True)["state"],"waiting_for_quiet_window")
            rotate.assert_not_called()


    def test_live_token_alias_is_saved_and_verified(self):
        old="VALID_OLD_DHAN_WEB_TOKEN_123456789"
        new="VALID_NEW_DHAN_WEB_TOKEN_123456789"
        with TemporaryDirectory() as temp:
            root=Path(temp)
            target=root/".env"
            target.write_text("DHAN_ACCESS_TOKEN="+old+"\n")
            target.chmod(0o600)
            with patch.object(session.service,"ROOT",root), \
                 patch.object(session.auto_option_depth,"_config",return_value={"allow_token_renewal":True}), \
                 patch.dict(os.environ,{"DHAN_ACCESS_TOKEN":old}), \
                 patch.object(session.dhan_auth,"check_profile",side_effect=[
                     {"ok":True,"token_valid":True,"seconds_remaining":14300},
                     {"ok":True,"token_valid":True,"seconds_remaining":86000}]) as check, \
                 patch.object(session.dhan_option_chain,"_client_id",return_value="1000001234"):
                value=session.maintain(opener=lambda *a,**kw:MockResponse({
                    "token":new,"createTime":"2026-12-02T06:57:40",
                    "expiryTime":"2026-12-03T06:57:40"}))
                self.assertEqual(value["state"],"renewed")
                self.assertEqual(dotenv_values(target)["DHAN_ACCESS_TOKEN"],new)
                self.assertEqual(os.environ["DHAN_ACCESS_TOKEN"],new)
                self.assertEqual(check.call_args.kwargs["token_override"],new)
                self.assertEqual(check.call_count,2)
                history=(root/".local-state"/"dhan-renewal-history.jsonl").read_text()
                self.assertIn("top_token",history)
                self.assertIn("replacement_saved",history)
                self.assertNotIn(old,history)
                self.assertNotIn(new,history)
                self.assertNotIn(new,str(value))

    def test_known_aliases_agree_or_fail_closed(self):
        old="VALID_OLD_DHAN_WEB_TOKEN_123456789"
        new="VALID_NEW_DHAN_WEB_TOKEN_123456789"
        other="OTHER_DHAN_WEB_TOKEN_123456789"
        for payload,expected in [
            ({"token":new},(new,"top_token")),
            ({"data":{"token":new}},(new,"nested_token")),
            ({"accessToken":new,"token":new},(new,"top_accessToken")),
            ({"accessToken":new,"data":{"token":new}},(new,"top_accessToken")),
            ({"accessToken":new,"token":other},(None,"conflicting_token_fields")),
            ({"token":new,"data":{"accessToken":other}},(None,"conflicting_token_fields")),
            ({"token":old},(None,"top_token")),
            ({"token":"short"},(None,"top_token")),
            ({"message":new},(None,"missing_accessToken")),
        ]:
            with self.subTest(payload_shape=list(payload)):
                self.assertEqual(session._replacement_token(payload,old),expected)
