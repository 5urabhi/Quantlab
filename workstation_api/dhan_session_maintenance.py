"""Opt-in, local-only renewal for unexpired Dhan-Web access tokens.

Dhan GET /v2/RenewToken replaces and invalidates the old token. Never call
without a specific saved local opt-in. Tokens generated through other login
flows may not be renewable via this endpoint. Do not collect PINs or TOTP.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, time as clock, timezone
from hashlib import sha256
from http.client import HTTPException
from threading import Event, RLock, Thread
import stat
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import fcntl
import json
import logging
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
LOG = logging.getLogger("quantlab.dhan.renewal")
# Process-private only. If a save fails, retain the returned token until
# it is persisted or the operator replaces the active credentials.
PENDING_ROTATION = None


def _audit(event, *, http_status=None, provider_code=None, remaining=None,
           response_shape=None, state=None):
    """Fixed-vocabulary, secret-free renewal events, including across restarts."""
    entry={"at_utc":datetime.now(timezone.utc).isoformat(),"event":event}
    for key,value in (("http_status",http_status),("provider_code",provider_code),
                      ("seconds_remaining",remaining),("response_shape",response_shape),("state",state)):
        if value is not None:entry[key]=value
    line=json.dumps(entry,separators=(",",":"))
    LOG.info("Dhan renewal %s",line)
    # Never write a raw provider response, token, client ID or exception.
    directory=service.ROOT / ".local-state"
    try:
        if directory.is_symlink():raise OSError("Unsafe audit directory")
        directory.mkdir(mode=0o700,exist_ok=True)
        path=directory / "dhan-renewal-history.jsonl"
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_APPEND|os.O_NONBLOCK|getattr(os,"O_NOFOLLOW",0),0o600)
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise OSError("Unsafe audit file")
            fcntl.flock(fd,fcntl.LOCK_EX)
            if os.fstat(fd).st_size>=1024*1024:
                os.ftruncate(fd,0)
            os.write(fd,(line+"\n").encode("utf-8"))
        finally:
            os.close(fd)
    except OSError:
        LOG.warning("Dhan renewal history could not be saved locally")
    if event=="request":
        with LOCK:
            STATE.update(last_attempt_utc=entry["at_utc"],last_attempt_state="request_sent",
                         last_attempt_http_status=None,last_attempt_provider_code=None)
    elif event=="outcome":
        with LOCK:
            STATE.update(last_attempt_utc=entry["at_utc"],last_attempt_state=state,
                         last_attempt_http_status=http_status,last_attempt_provider_code=provider_code)


def _outcome(state,message,*,http_status=None,provider_code=None,**details):
    _audit("outcome",state=state,http_status=http_status,provider_code=provider_code)
    return {"state":state,"message":message,**details}


def _replacement_token(payload,old):
    """Accept explicit known renewal fields, never arbitrary response strings.

    The documented accessToken and observed live-gateway token aliases may
    appear at the top level or in the existing data envelope. All supplied
    non-null aliases must agree; do not guess when a response is ambiguous.
    """
    if not isinstance(payload,dict):
        return None,"non_object"
    data=payload.get("data")
    fields=[("top_accessToken",payload.get("accessToken")),
            ("top_token",payload.get("token"))]
    if isinstance(data,dict):
        fields.extend([("nested_accessToken",data.get("accessToken")),
                       ("nested_token",data.get("token"))])
    supplied=[(shape,value) for shape,value in fields if value is not None]
    if not supplied:
        return None,"missing_accessToken"
    shape,candidate=supplied[0]
    if any(not isinstance(value,str) or value!=candidate for _,value in supplied):
        return None,"conflicting_token_fields"
    if not _valid_token(candidate) or candidate==old:
        return None,shape
    return candidate,shape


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


def maintain(opener=urlopen, *, now=None, force=False) -> dict:
    """Check expiry and optionally renew once; never return secrets or IDs."""
    global BLOCKED_FINGERPRINT, BLOCKED_UNTIL, COOLDOWN_UNTIL
    now=now or datetime.now(timezone.utc)
    global PENDING_ROTATION
    if PENDING_ROTATION is not None:
        old,new=PENDING_ROTATION
        if os.getenv("DHAN_ACCESS_TOKEN","").strip()!=new:
            PENDING_ROTATION=None  # manual replacement takes precedence
        else:
            try:
                with credential_lock():
                    return _persist_replacement(old,new)
            except (OSError,ValueError):
                return {"state":"renewed_memory_only","message":"A replacement is retained in memory; private save is still pending. Do not restart."}
    if not authorized():
        return {"state": "not_authorized", "message":
                "Automatic token renewal is disabled; market-data recording remains read-only."}
    token = os.getenv("DHAN_ACCESS_TOKEN", "").strip()
    if not token:
        return {"state": "token_missing", "message":
                "Add a Dhan access token in local Connections."}
    current_hash = sha256(token.encode()).hexdigest()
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
    if current_hash == BLOCKED_FINGERPRINT and time.monotonic() < BLOCKED_UNTIL:
        return {"state":"provider_renewal_unavailable","message":"Dhan declined the previous renewal; waiting before another attempt.",**_expiry_details(verified)}
    if not _local_credentials_match(token):
        return {"state":"private_storage_needed","message":
                "Re-save the current token through local Connections for automatic renewal.",**_expiry_details(verified)}
    if not force and not _due(remaining,now):
        return {"state":"valid","message":"Dhan token valid; renewal not yet necessary.",**_expiry_details(verified)}
    if auto_option_depth._market_open(now) and remaining>IMMINENT_SECONDS:
        # A forced operator check also respects the live-market guard.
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
    global BLOCKED_FINGERPRINT, BLOCKED_UNTIL, COOLDOWN_UNTIL, PENDING_ROTATION
    if not _local_credentials_match(token) or os.getenv("DHAN_ACCESS_TOKEN") != token:
        return _outcome("credentials_changed","Token changed since verification; next check will use the newer token.")
    try:
        client_id=dhan_option_chain._client_id(token)
    except (HTTPError,URLError,TimeoutError,OSError,ValueError,TypeError):
        return _outcome("client_id_unverified","Could not resolve the Dhan client ID; no rotation request was sent.")
    if not authorized():
        return {"state":"not_authorized","message":"Renewal consent was withdrawn before the request."}
    request=Request(RENEW_URL,headers={"access-token":token,"dhanClientId":client_id,
                                     "Accept":"application/json"},method="GET")
    _audit("request",remaining=verified.get("seconds_remaining"))
    try:
        with opener(request,timeout=15) as response:
            raw=response.read(65537)
            http_status=response.getcode() if hasattr(response,"getcode") else 200
    except HTTPError as exc:
        try:
            payload=json.loads(exc.read(4096))
        except (OSError,ValueError,TypeError,AttributeError):
            payload=None
        detail=dhan_auth._profile_error(exc.code,payload,exc.headers)
        vendor=detail.get("provider_error_code")
        if detail.get("code")=="profile_rate_limited":
            COOLDOWN_UNTIL=time.monotonic()+max(CHECK_SECONDS,detail.get("provider_retry_after_seconds") or 0)
            return _outcome("provider_cooldown","Dhan renewal rate limited; respecting provider cooldown.",
                            http_status=exc.code,provider_code=vendor)
        if exc.code in (400,401,403):
            BLOCKED_FINGERPRINT=current_hash
            BLOCKED_UNTIL=time.monotonic()+15*60
            return _outcome("provider_renewal_unavailable","Dhan refused token renewal. Check the recorded provider code.",
                            http_status=exc.code,provider_code=vendor)
        return _outcome("provider_unavailable","Dhan renewal endpoint temporarily failed; verify the current token before retrying.",
                        http_status=exc.code,provider_code=vendor)
    except (URLError,TimeoutError,OSError,HTTPException,ValueError,TypeError):
        return _outcome("renewal_response_lost","Renewal request outcome is unknown. Dhan may already have invalidated the old token.")
    try:
        if len(raw)>65536:raise ValueError("oversize")
        payload=json.loads(raw)
    except (ValueError,TypeError):
        _audit("response",http_status=http_status,response_shape="unreadable_or_oversize")
        return _outcome("renewal_response_invalid","Dhan returned an unreadable renewal response. The old token may have been invalidated.",
                        http_status=http_status)
    new_token,shape=_replacement_token(payload,token)
    vendor=dhan_auth._provider_error_code(payload)
    _audit("response",http_status=http_status,response_shape=shape,provider_code=vendor)
    if not new_token:
        if vendor in ("DH-904","805"):
            COOLDOWN_UNTIL=time.monotonic()+CHECK_SECONDS
            return _outcome("provider_cooldown","Dhan renewal rate limited; respecting provider cooldown.",
                            http_status=http_status,provider_code=vendor)
        return _outcome("renewal_response_invalid","No usable replacement token was returned. Verify the current session before another attempt.",
                        http_status=http_status,provider_code=vendor)
    # Broker rotation is destructive. Retain the replacement immediately;
    # a failed save must not cause the next check to discard it or rotate again.
    PENDING_ROTATION=(token,new_token)
    os.environ["DHAN_ACCESS_TOKEN"]=new_token
    return _persist_replacement(token,new_token)


def _persist_replacement(old,new):
    global PENDING_ROTATION,BLOCKED_FINGERPRINT,BLOCKED_UNTIL
    try:
        target=service.ROOT / ".env"
        if os.getenv("DHAN_ACCESS_TOKEN")!=new:
            raise ValueError("Active credentials changed")
        if not (_local_credentials_match(old) or _local_credentials_match(new)):
            raise ValueError("Private credential file changed or unsafe")
        if not _local_credentials_match(new):
            set_key(str(target),"DHAN_ACCESS_TOKEN",new,quote_mode="always")
            os.chmod(target,0o600)
        if not _local_credentials_match(new):
            raise ValueError("Local replacement verification failed")
    except (OSError,ValueError):
        return _outcome("renewed_memory_only","Replacement retained in memory but private save failed; automatic save retry pending. Do not restart.")
    PENDING_ROTATION=None
    BLOCKED_FINGERPRINT=""
    BLOCKED_UNTIL=0.0
    _audit("replacement_saved")
    checked=dhan_auth.check_profile(token_override=new)
    if not checked.get("ok"):
        return _outcome("renewed_unverified","Replacement saved privately; waiting for profile verification.",
                        provider_code=checked.get("provider_error_code"))
    return _outcome("renewed","Dhan-Web token renewed, saved and verified.",**_expiry_details(checked))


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
        if state!=previous:
            _audit("worker_state",state=state,remaining=result.get("seconds_remaining"))
        with LOCK:
            STATE.update(result,last_check_utc=now.isoformat(),
                         next_check_utc=(now+timedelta(seconds=CHECK_SECONDS)).isoformat())
            if state in ("renewed","renewed_unverified"):
                STATE["last_renewal_utc"]=now.isoformat()
            if state in ("token_missing","reauthorization_required","renewed_unverified","renewed_memory_only"):
                STATE["expires_at_utc"]=result.get("expires_at_utc")
                STATE["seconds_remaining"]=result.get("seconds_remaining")
        if on_verified and not STOP.is_set() and (state=="renewed" or (state in ("valid","waiting_for_quiet_window") and previous in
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
