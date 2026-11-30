"""Opt-in, local-only renewal for unexpired Dhan-Web access tokens.

Dhan GET /v2/RenewToken replaces and invalidates the old token. Never call
without a specific saved local opt-in. Tokens generated through other login
flows may not be renewable via this endpoint. Do not collect PINs or TOTP.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, time as clock, timezone
from hashlib import sha256
from threading import Event, RLock, Thread
import stat
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import fcntl
import json
import os
import time

from dotenv import dotenv_values, set_key

from . import auto_option_depth, dhan_auth, dhan_option_chain, service

RENEW_URL = "https://api.dhan.co/v2/RenewToken"
RENEW_BEFORE_SECONDS = 4 * 60 * 60
IMMINENT_SECONDS = 30 * 60
CHECK_SECONDS = 300
LOCK = RLock()
STOP = Event()
WAKE = Event()
WORKER = None
STATE = {"state":"not_checked", "message":"Waiting for the local token manager.",
         "last_check_utc":None, "next_check_utc":None, "last_renewal_utc":None,
         "expires_at_utc":None}
COOLDOWN_UNTIL = 0.0
BLOCKED_FINGERPRINT = ""
BLOCKED_UNTIL = 0.0


def _local_credentials_match(token: str) -> bool:
    target = service.ROOT / ".env"
    if target.is_symlink() or target.parent.is_symlink() or not target.is_file():
        return False
    if target.stat().st_mode & 0o077:
        # Existing local credentials must not be world/group readable.
        return False
    return (os.access(target,os.W_OK) and os.access(target.parent,os.W_OK)
            and dotenv_values(target,interpolate=False).get("DHAN_ACCESS_TOKEN")==token)


def _valid_token(value: object) -> bool:
    return (isinstance(value, str) and 16 <= len(value) <= 8192 and
            value == value.strip() and
            all(33 <= ord(char) <= 126 for char in value))


def authorized() -> bool:
    # Renewal consent is independent of the depth recorder's armed state.
    return bool(auto_option_depth._config().get("allow_token_renewal"))


@contextmanager
def credential_lock():
    """Serialize renewal and manual replacement across local API processes."""
    path = service.ROOT / ".dhan_renewal.lock"
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("Unsafe local credential lock.")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os,"O_NOFOLLOW",0), 0o600)
    try:
        mode=os.fstat(fd).st_mode
        if not stat.S_ISREG(mode) or mode & 0o077:
            raise ValueError("Local credential lock must be a private regular file.")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Dhan credential update is already in progress. Retry shortly.") from None
        yield
    finally:
        os.close(fd)


def _expiry_details(verified):
    return {"seconds_remaining":verified.get("seconds_remaining"),
            "expires_at_utc":verified.get("expires_at_utc")}


def _due(remaining, now):
    local=now.astimezone(auto_option_depth.IST)
    t=local.time().replace(tzinfo=None)
    # Prefer a pre-open refresh if expiry would occur during today's regular
    # session. Otherwise use the normal four-hour renewal window.
    preopen=(local.weekday()<5 and clock(8,0)<=t<clock(9,15)
             and remaining <= (datetime.combine(local.date(),clock(16),auto_option_depth.IST)-local).total_seconds())
    return remaining<=RENEW_BEFORE_SECONDS or preopen


def maintain(opener=urlopen, *, now=None) -> dict:
    """Check expiry and optionally renew once; never return secrets or IDs."""
    global BLOCKED_FINGERPRINT, BLOCKED_UNTIL, COOLDOWN_UNTIL
    now=now or datetime.now(timezone.utc)
    if not authorized():
        return {"state": "not_authorized", "message":
                "Automatic token renewal is disabled; market-data recording remains read-only."}
    token = os.getenv("DHAN_ACCESS_TOKEN", "").strip()
    if not token:
        return {"state": "token_missing", "message":
                "Add a Dhan access token in local Connections."}
    current_hash = sha256(token.encode()).hexdigest()
    if current_hash == BLOCKED_FINGERPRINT and time.monotonic() < BLOCKED_UNTIL:
        return {"state": "provider_renewal_unavailable", "message":
                "Dhan renewal was declined for this token; reauthorize if it expires."}
    if time.monotonic()<COOLDOWN_UNTIL:
        return {"state":"provider_cooldown","message":"Waiting for the Dhan provider cooldown."}
    verified = dhan_auth.check_profile(token_override=token)
    if verified.get("code")=="profile_rate_limited":
        COOLDOWN_UNTIL=time.monotonic()+max(CHECK_SECONDS,verified.get("provider_retry_after_seconds") or 0)
        return {"state":"provider_cooldown","message":"Dhan profile rate limited; waiting for provider cooldown."}
    if verified.get("token_valid") is False:
        return {"state":"reauthorization_required","message":
                "Dhan token expired or was rejected; sign in again in local Connections.",**_expiry_details(verified)}
    if verified.get("token_valid") is not True:
        return {"state":"profile_unverified","message":"Token expiry could not be verified; retrying safely."}
    if not verified.get("ok"):
        return {"state":"data_access_unverified","message":"Dhan Data API access is not verified; check the subscription.",**_expiry_details(verified)}
    remaining = verified.get("seconds_remaining")
    if not isinstance(remaining, int):
        return {"state": "expiry_unknown", "message":
                "Dhan did not provide a usable expiry time; no renewal attempted."}
    if not _local_credentials_match(token):
        return {"state":"private_storage_needed","message":
                "Re-save the current token through local Connections for automatic renewal.",**_expiry_details(verified)}
    if not _due(remaining,now):
        return {"state":"valid","message":"Dhan token valid; renewal not yet necessary.",**_expiry_details(verified)}
    if auto_option_depth._market_open(now) and remaining>IMMINENT_SECONDS:
        return {"state":"waiting_for_quiet_window","message":"Token is valid; preferring renewal outside regular market hours.",**_expiry_details(verified)}
    # No renewal unless the active token can be updated in a private,
    # explicitly saved .env. This avoids silently overwriting shell credentials.
    # Prevent overlapping rotations and manual token replacement.
    try:
        with credential_lock():
            return _rotate(token,current_hash,verified,opener)
    except (ValueError,OSError):
        return {"state":"maintenance_elsewhere_or_unsafe","message":"Credential storage is busy or unsafe; no renewal attempted."}


def _rotate(token,current_hash,verified,opener):
    global BLOCKED_FINGERPRINT, BLOCKED_UNTIL, COOLDOWN_UNTIL
    # Recheck after acquiring the lock to avoid invalidating a newer token.
    if not _local_credentials_match(token) or os.getenv("DHAN_ACCESS_TOKEN") != token:
        return {"state": "credentials_changed", "message":
                "Token changed since verification; next check will use the newer token."}
    try:
        client_id = dhan_option_chain._client_id(token)
        if not authorized():
            return {"state": "not_authorized", "message": "Renewal consent was withdrawn before the request."}
        request = Request(RENEW_URL, headers={
            "access-token": token, "dhanClientId": client_id,
            "Accept": "application/json"}, method="GET")
        with opener(request, timeout=15) as response:
            payload = json.loads(response.read(16384))
        if not isinstance(payload, dict):
            raise ValueError("Invalid Dhan renewal response")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        new_token = data.get("accessToken")
        if not _valid_token(new_token) or new_token == token:
            raise ValueError("Dhan did not provide a replacement access token")
    except HTTPError as exc:
        if exc.code==429:
            retry=str(exc.headers.get("Retry-After","")) if exc.headers else ""
            seconds=int(retry) if retry.isdigit() and len(retry)<=9 else CHECK_SECONDS
            COOLDOWN_UNTIL=time.monotonic()+max(CHECK_SECONDS,seconds)
            return {"state":"provider_cooldown","message":"Dhan renewal rate limited; respecting provider cooldown."}
        if exc.code in (400, 401, 403):
            BLOCKED_FINGERPRINT = current_hash
            BLOCKED_UNTIL = time.monotonic() + 3 * 3600
            return {"state": "provider_renewal_unavailable", "message":
                    "Dhan refused token renewal. This token may not be Dhan-Web generated."}
        return {"state": "provider_unavailable", "message":
                "Dhan renewal endpoint temporarily failed; retrying later."}
    except (URLError, TimeoutError, OSError, ValueError, TypeError):
        return {"state": "provider_unavailable", "message":
                "Dhan renewal response could not be verified. Try local Connections if expiry approaches."}
    # Dhan invalidates the old token on success. Preserve the new one
    # in memory immediately, even if a subsequent file write fails.
    os.environ["DHAN_ACCESS_TOKEN"] = new_token
    try:
        target = service.ROOT / ".env"
        if target.is_symlink() or target.parent.is_symlink():
            raise ValueError("Unsafe local credential path")
        set_key(str(target), "DHAN_ACCESS_TOKEN", new_token, quote_mode="always")
        os.chmod(target, 0o600)
        if dotenv_values(target).get("DHAN_ACCESS_TOKEN") != new_token:
            raise ValueError("Local verification of renewed token failed")
    except (OSError, ValueError):
        return {"state": "renewed_memory_only", "message":
                "Dhan renewed the token in memory, but private storage failed. Reconnect before a restart."}
    BLOCKED_FINGERPRINT = ""
    BLOCKED_UNTIL = 0.0
    checked=dhan_auth.check_profile(token_override=new_token)
    if not checked.get("ok"):
        return {"state":"renewed_unverified","message":"Replacement saved privately; waiting for profile verification."}
    return {"state":"renewed","message":"Dhan-Web token renewed, saved and verified.",**_expiry_details(checked)}


def status():
    """Cached, secret-free status; UI polling never invokes Dhan."""
    with LOCK:
        result=dict(STATE)
    result["enabled"]=authorized()
    result["worker_running"]=bool(WORKER and WORKER.is_alive())
    if not result["enabled"]:
        result.update(state="not_authorized",message="Automatic Dhan-Web renewal is disabled.")
    if result.get("expires_at_utc"):
        try:
            result["seconds_remaining"]=max(0,int((datetime.fromisoformat(result["expires_at_utc"])-datetime.now(timezone.utc)).total_seconds()))
        except (TypeError,ValueError):
            result["seconds_remaining"]=None
    return result


def wake():
    WAKE.set()


def _loop(on_verified):
    previous="not_checked"
    while not STOP.is_set():
        WAKE.clear()
        try:
            result=maintain()
        except (OSError,ValueError,TypeError):
            result={"state":"maintenance_unavailable","message":"Local Dhan renewal check could not complete safely."}
        now=datetime.now(timezone.utc)
        state=result["state"]
        with LOCK:
            STATE.update(result,last_check_utc=now.isoformat(),
                         next_check_utc=(now+timedelta(seconds=CHECK_SECONDS)).isoformat())
            if state in ("renewed","renewed_unverified","renewed_memory_only"):
                STATE["last_renewal_utc"]=now.isoformat()
            if state in ("token_missing","reauthorization_required","renewed_unverified","renewed_memory_only"):
                STATE["expires_at_utc"]=result.get("expires_at_utc")
                STATE["seconds_remaining"]=result.get("seconds_remaining")
        if on_verified and (state=="renewed" or (state in ("valid","waiting_for_quiet_window") and previous in
                           ("renewed_unverified","reauthorization_required","profile_unverified","token_missing"))):
            try:
                on_verified()
            except Exception:
                # Never log provider exception content or credentials.
                with LOCK:
                    STATE["wake_warning"]="Credential saved; maintenance wake did not complete."
        previous=state
        WAKE.wait(CHECK_SECONDS)


def start(on_verified=None):
    global WORKER
    with LOCK:
        if WORKER and WORKER.is_alive():
            return
        STOP.clear()
        WAKE.clear()
        WORKER=Thread(target=_loop,args=(on_verified,),daemon=True,name="quantlab-dhan-renewal")
        WORKER.start()


def shutdown():
    STOP.set()
    WAKE.set()
