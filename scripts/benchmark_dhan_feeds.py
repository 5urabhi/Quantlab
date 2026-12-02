"""Bounded, read-only Dhan feed comparison. No order endpoints.
Run with the workstation and other Dhan sockets stopped. No credentials in reports.
Five-level Full packets follow DhanHQ-py v2 process_full (162 bytes, code 8).
20/200-level packets use QuantLab's existing validated depth decoder.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import math
import os
from pathlib import Path
import re
import struct
import time
from urllib.parse import quote
from uuid import uuid4
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
IST = ZoneInfo("Asia/Kolkata")
MAX_EVENTS = 150_000
MAX_FRAME = 2_000_000
MAX_SKEW_NS = 100_000_000
FULL_HEADER = struct.Struct("<BHBI")
FULL_LEVEL = struct.Struct("<IIHHff")


def stamp():
    return datetime.now(timezone.utc).isoformat()


def percentiles(values):
    vals = sorted(values)
    return {k: round(vals[round((len(vals)-1)*p)], 4) for k,p in
            (("p50", .5), ("p95", .95), ("p99", .99), ("max", 1))} if vals else None


def cadence(times):
    gaps = [(b-a)/1e6 for a,b in zip(times,times[1:])]
    return {"count": len(times), "gap_ms": percentiles(gaps),
            "gap_counts_le_ms": {str(x): sum(g<=x for g in gaps)
                                 for x in (10,25,50,100,200,250,500,1000)},
            "span_seconds": round((times[-1]-times[0])/1e9, 3) if len(times)>1 else 0}


def level(price, quantity, orders):
    if not math.isfinite(price) or price <= 0 or quantity <= 0 or orders <= 0:
        raise ValueError("Invalid depth level")
    return [round(price, 2), int(quantity), int(orders)]


def validate_book(bids, asks):
    if not bids or not asks or bids[0][0]>=asks[0][0]:
        raise ValueError("Missing/crossed book")
    for rows, reverse in ((bids, True), (asks, False)):
        prices = [r[0] for r in rows]
        if prices!=sorted(set(prices),reverse=reverse):
            raise ValueError("Unordered or duplicate depth prices")
    return bids, asks


def decode_full(blob):
    """Return one event per original Full packet; never interpret trade time as quote time."""
    if not isinstance(blob, bytes) or len(blob)>MAX_FRAME:
        raise ValueError("Invalid Full frame")
    packets = []
    offset = 0
    while offset < len(blob):
        if len(blob)-offset < 8:
            raise ValueError("Truncated market feed header")
        code, length, segment, sid = FULL_HEADER.unpack_from(blob, offset)
        if length<8 or offset+length>len(blob):
            raise ValueError("Invalid market feed length")
        raw = blob[offset:offset+length]
        offset += length
        if code==50:
            raise ConnectionError("Provider disconnect")
        if code!=8 or segment!=2:
            continue
        if length!=162:
            raise ValueError("Unexpected Full packet size")
        bids, asks = [], []
        for i in range(5):
            bq, aq, bn, an, bp, ap = FULL_LEVEL.unpack_from(raw,62+i*20)
            if (bp,bq,bn)!=(0,0,0):
                bids.append(level(bp,bq,bn))
            if (ap,aq,an)!=(0,0,0):
                asks.append(level(ap,aq,an))
        validate_book(bids,asks)
        packets.append({"id":str(sid),"bid":bids,"ask":asks,
                        "last_trade_epoch":struct.unpack_from("<I",raw,14)[0],
                        "packet_sha256":sha256(raw).hexdigest()})
    return packets


def depth_packets(blob, depth):
    from workstation_api.market_depth import packet_stream
    for p in packet_stream(blob,depth):
        if p["segment_code"]==2:
            yield {"id":p["security_id"],"side":p["side"],
                   "levels":[level(r["price"],r["quantity"],r["orders"]) for r in p["levels"]],
                   "packet_sha256":p["raw_packet_sha256"],
                   "sequence":p["message_sequence"]}


def book_key(row):
    # Cross-feed equality requires both best prices AND displayed quantities.
    return tuple(row["bid"][0][:2]+row["ask"][0][:2])


def unique_states(rows):
    out = []
    prior = None
    for r in rows:
        state = book_key(r)
        if state!=prior:
            out.append(r)
        prior = state
    return out


def compare(a,b,window_ns=2_000_000_000):
    """Match only mutually unambiguous state changes; repeated states are excluded.
    This is an observed receipt-time difference, NOT exchange event latency.
    """
    aa, bb = defaultdict(list), defaultdict(list)
    for r in unique_states(a):
        aa[book_key(r)].append(r["mono_ns"])
    for r in unique_states(b):
        bb[book_key(r)].append(r["mono_ns"])
    diffs = []
    for key, times in aa.items():
        other = bb.get(key,[])
        if len(times)==len(other)==1 and abs(other[0]-times[0])<=window_ns:
            diffs.append((other[0]-times[0])/1e6)
    return {"matched_unambiguous_changes":len(diffs),
            "second_minus_first_ms":percentiles(diffs),
            "first_arrived_earlier":sum(x>0 for x in diffs),
            "second_arrived_earlier":sum(x<0 for x in diffs),
            "simultaneous":sum(x==0 for x in diffs)}


def credentials():
    # Read only expected keys, never execute the .env as shell code.
    env = ROOT/".env"
    if env.is_file():
        for line in env.read_text(encoding="utf-8").splitlines():
            m = re.fullmatch(r"\s*(?:export\s+)?(DHAN_ACCESS_TOKEN|DHAN_CLIENT_ID)\s*=\s*(.*?)\s*",line)
            if m:
                os.environ.setdefault(m[1],m[2].strip("'\""))
    from workstation_api.option_chain_live import _credentials
    return _credentials()


def endpoint(depth,token,client):
    if depth==5:
        return ("wss://api-feed.dhan.co?version=2&token="+quote(token,safe="")
                +"&clientId="+quote(client,safe="")+"&authType=2")
    from workstation_api.market_depth import _live_endpoint
    return _live_endpoint(depth,client,token)


def capture_worker(depth, ids, token, client, begin, end, folder):
    from websockets.sync.client import connect
    name = str(depth) if depth!=200 else "200_"+ids[0]
    journal = folder/("feed_"+name+".jsonl")
    frames, packets, books = [], defaultdict(list), defaultdict(list)
    pending, counts = {}, Counter()
    subscriptions = [{"ExchangeSegment":"NSE_FNO","SecurityId":sid} for sid in ids]
    req = {"RequestCode":21 if depth==5 else 23,
           "InstrumentCount":len(ids),"InstrumentList":subscriptions}
    if depth==200:
        req = {"RequestCode":23,**subscriptions[0]}
    state = "complete"
    # Isolate exceptions: WebSocket errors can include the authenticated URL.
    try:
        with connect(endpoint(depth,token,client),open_timeout=12,close_timeout=2,
                     max_size=MAX_FRAME,compression=None) as socket:
            counts["connections"]+=1
            socket.send(json.dumps(req))
            with journal.open("x",encoding="utf-8",buffering=1024*1024) as fd:
                while time.monotonic_ns()<end:
                    try:
                        payload = socket.recv(timeout=min(1,max(.001,(end-time.monotonic_ns())/1e9)))
                    except TimeoutError:
                        continue
                    mono = time.monotonic_ns()
                    wall = time.time_ns()
                    if mono>=end:
                        break
                    if not isinstance(payload,bytes):
                        counts["text_frames"]+=1
                        continue
                    counts["binary_frames"]+=1
                    frames.append(mono)
                    if len(frames)>=MAX_EVENTS:
                        state="event_cap_reached"
                        break
                    try:
                        events = decode_full(payload) if depth==5 else list(depth_packets(payload,depth))
                    except ValueError:
                        counts["rejected_frames"]+=1
                        continue
                    counts["decoded_frames"]+=1
                    for p in events:
                        sid = p["id"]
                        if sid not in ids:
                            counts["unexpected_identity"]+=1
                            continue
                        kind = p.get("side","full")
                        packets[(sid,kind)].append(mono)
                        counts["decoded_packets"]+=1
                        if depth==5:
                            bid, ask = p["bid"], p["ask"]
                            skew=0
                        else:
                            # Log each side independently before pairing.
                            counts["depth_side_packets"]+=1
                            fd.write(json.dumps({"kind":"side","id":sid,"mono_ns":mono,
                                "utc_ns":wall,"side":kind,"levels":p["levels"],
                                "sequence":p["sequence"],"packet_sha256":p["packet_sha256"]})+"\n")
                            cache=pending.setdefault(sid,{})
                            cache[kind]=(mono,p)
                            if not {"bid","ask"}<=cache.keys():
                                continue
                            bt,bp=cache["bid"]
                            at,ap=cache["ask"]
                            skew=abs(bt-at)
                            if skew>MAX_SKEW_NS:
                                counts["skew_rejected"]+=1
                                cache.pop("bid" if bt<at else "ask")
                                continue
                            bid,ask=bp["levels"],ap["levels"]
                            cache.clear()
                            try:
                                validate_book(bid,ask)
                            except ValueError:
                                counts["invalid_pairs"]+=1
                                continue
                        row={"kind":"book","id":sid,"mono_ns":mono,"utc_ns":wall,
                             "bid":bid,"ask":ask,"pair_skew_ms":skew/1e6,
                             "last_trade_epoch":p.get("last_trade_epoch"),
                             "decode_to_book_ms":(time.monotonic_ns()-mono)/1e6}
                        books[sid].append(row)
                        fd.write(json.dumps(row,allow_nan=False)+"\n")
                        counts["books"]+=1
                    if counts["decoded_packets"]>=MAX_EVENTS:
                        state="event_cap_reached"
                        break
    except Exception as exc:
        state="interrupted"
        counts["error_"+type(exc).__name__]+=1
    summary={"state":state,"counts":dict(counts),"frames":cadence(frames),
             "contracts":{},"journal":journal.name}
    for sid in ids:
        rows=books[sid]
        changed=unique_states(rows)
        summary["contracts"][sid]={
            "book_receipts":cadence([r["mono_ns"] for r in rows]),
            "unique_top_changes":cadence([r["mono_ns"] for r in changed]),
            "duplicate_top_state":len(rows)-len(changed),
            "decode_to_book_ms":percentiles([r["decode_to_book_ms"] for r in rows]),
            "pair_skew_ms":percentiles([r["pair_skew_ms"] for r in rows]),
            "raw_packets_by_kind":{k:cadence(v) for (i,k),v in packets.items() if i==sid}}
    if not counts["books"] and state=="complete":
        summary["state"]="no_valid_books"
    return name,summary,dict(books)


def choose_contracts(capture, ids):
    manifest=json.loads((capture/"manifest.json").read_text())
    if manifest.get("state")!="complete":
        raise ValueError("Use a completed reference capture")
    today=datetime.now(IST).date().isoformat()
    cohort={x["identity"].split(":")[1]:x for x in manifest["cohort"]
            if re.fullmatch(r"NSE_FNO:[0-9]+",x["identity"]) and x["expiry"]>=today}
    if ids:
        selected=ids.split(",")
        if len(set(selected))!=len(selected) or any(s not in cohort for s in selected):
            raise ValueError("IDs must be distinct active contracts in the reference manifest")
    else:
        report=json.loads((capture/"replay_report.json").read_text())
        counts=report["contracts"]
        selected=[]
        for side in ("CE","PE"):
            ranked=sorted((s for s in cohort if cohort[s]["side"]==side),
                          key=lambda s:counts.get(cohort[s]["identity"],{}).get("books",0))
            if ranked:
                selected.append(ranked[-1])
                if len(ranked)>1:
                    selected.append(ranked[0])
    if not 1<=len(selected)<=4:
        raise ValueError("Choose one to four active option IDs")
    return selected,[cohort[s] for s in selected]


def self_test():
    top=FULL_LEVEL.pack(30,60,1,2,100.,100.5)
    raw=FULL_HEADER.pack(8,162,2,123)+bytes(54)+top+bytes(80)
    data=decode_full(raw+raw)
    assert len(data)==2 and data[0]["bid"]==[[100.,30,1]]
    assert data[0]["ask"]==[[100.5,60,2]]
    try:
        decode_full(raw[:-1])
    except ValueError:
        pass
    else:
        raise AssertionError("Truncated frame accepted")
    r={"bid":[[100.,30,1]],"ask":[[101.,30,1]],"mono_ns":100_000_000}
    s={**r,"mono_ns":150_000_000}
    assert compare([r],[s])["second_minus_first_ms"]["p50"]==50
    assert len(unique_states([r,s]))==1
    assert cadence([0,200_000_000])["gap_ms"]["p50"]==200
    print("PASS: Full decoder, stacked packets, truncation, state matching, cadence")


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--self-test",action="store_true")
    p.add_argument("--capture",type=Path)
    p.add_argument("--ids",help="Comma-separated exact IDs from reference capture")
    p.add_argument("--seconds",type=int,default=600)
    p.add_argument("--feeds",default="5,20")
    p.add_argument("--location",default="local")
    p.add_argument("--exclusive",action="store_true",
                   help="Confirm workstation and other Dhan consumers are stopped")
    a=p.parse_args()
    if a.self_test:
        self_test()
        return
    if not a.exclusive:
        p.error("Stop all other Dhan feed consumers before using --exclusive")
    if not a.capture or not 30<=a.seconds<=1800:
        p.error("Specify a completed --capture and 30-1800 seconds")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}",a.location):
        p.error("Invalid location label")
    try:
        feeds=[int(x) for x in a.feeds.split(",")]
    except ValueError:
        p.error("Use --feeds 5,20 or 5,20,200")
    if not feeds or len(set(feeds))!=len(feeds) or not set(feeds)<={5,20,200}:
        p.error("Unsupported or repeated feeds")
    try:
        ids,cohort=choose_contracts(a.capture,a.ids)
        token,client=credentials()
    except Exception:
        raise SystemExit("Reference capture or local Dhan credentials unavailable; details hidden")
    tasks=[(f,ids) for f in feeds if f!=200]
    # 200-level requires a separate socket per instrument: cap total at five.
    if 200 in feeds:
        tasks.extend((200,[s]) for s in ids)
    if len(tasks)>5:
        p.error("Maximum five concurrent sockets; choose fewer IDs for 200-level")
    logging.getLogger("websockets").setLevel(logging.CRITICAL)
    os.umask(0o077)
    folder=ROOT/"data"/"dhan"/"feed_lab"/("capture_"+uuid4().hex[:16])
    folder.mkdir(parents=True,mode=0o700)
    begin=time.monotonic_ns()
    end=begin+a.seconds*1_000_000_000
    started=stamp()
    print("Read-only feed comparison:",folder, "contracts:",",".join(ids),flush=True)
    reports, rows={},{}
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futures=[pool.submit(capture_worker,f,s,token,client,begin,end,folder) for f,s in tasks]
        for future in futures:
            name,report,books=future.result()
            reports[name]=report
            rows[name]=books
    comparisons={}
    names=sorted(rows)
    for i,first in enumerate(names):
        for second in names[i+1:]:
            shared=set(rows[first])&set(rows[second])
            if shared:
                comparisons[first+"_vs_"+second]={sid:compare(rows[first][sid],rows[second][sid])
                                                  for sid in sorted(shared)}
    report={"started_utc":started,"ended_utc":stamp(),"requested_seconds":a.seconds,
            "location":a.location,"cohort":cohort,"feeds":reports,"comparisons":comparisons,
            "broker_orders_enabled":False,
            "limitations":["Socket receive time, not exchange event time.",
                           "Receipt intervals exclude undecoded packets at book level; raw frame counts are separate.",
                           "Repeated top-of-book states are excluded from matching; identical unique states are not proof of identical exchange events.",
                           "Connection interruptions terminate affected capture; no silent reconnection.",
                           "Last-trade time is not a depth timestamp. No fill or profitability claim."]}
    (folder/"report.json").write_text(json.dumps(report,indent=2,allow_nan=False))
    print(json.dumps(report,indent=2,allow_nan=False))
    print("REPORT",folder/"report.json")
    if any(r["state"]!="complete" for r in reports.values()):
        raise SystemExit(2)


if __name__=="__main__":
    main()
