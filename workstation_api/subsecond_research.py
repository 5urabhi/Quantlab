"""Opt-in bounded event capture on existing wide depth sockets; no orders.

A separate journal within the local market data directory isolates research
writes from the canonical recorder. Only validated paired books, not a raw
exchange tape. The normal recorder keeps its original sampling and limits.
"""
from datetime import datetime, timezone
from hashlib import sha256
from math import isfinite
from queue import Queue, Full, Empty
from threading import Thread, Lock
from pathlib import Path
import json
import logging
import os
import time
import uuid

from . import service, recorder_storage
from . import liquidity_spreads as fees

LOG=logging.getLogger("quantlab.subsecond")
MAX_BYTES=128*1024*1024
MAX_ROWS=50000
QUEUE_SIZE=2048
CAPITAL=100000.
FIXED_FEE=30.
MAX_LOTS=5


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def duration_from_env():
    try:
        value=int(os.getenv("QUANTLAB_SUBSECOND_RESEARCH_SECONDS","0"))
    except ValueError:
        return 0
    return value if 30<=value<=900 else 0


def choose(selected):
    """Fixed cohort, already subscribed; rank source chain terms only."""
    out=[]
    for side in ("CE","PE"):
        candidates=[]
        for row in selected:
            if row.get("side")!=side:continue
            try:
                bid,ask,volume=float(row["bid"]),float(row["ask"]),float(row["volume"])
                lot=row["lot_size"]
                if not (all(isfinite(x) for x in (bid,ask,volume)) and
                        150<=bid<ask<=450 and volume>0 and type(lot) is int and
                        0<lot<=1000 and ask*lot+FIXED_FEE<=CAPITAL and
                        fees.ID.fullmatch(row["identity"])):
                    continue
                candidates.append((abs(ask-300),-volume,row["identity"],row))
            except (ValueError,TypeError,KeyError):
                continue
        candidates.sort(key=lambda x:x[:3])
        out.extend(dict(r) for _,_,_,r in candidates[:6])
    return out


def candidate(book,lot,improve=0.):
    """One hypothetical decision from one original paired book.

    A 0.05 INR improvement on both sides is a research assumption, not a
    venue tick-size check or an executable order. Compare both fee models.
    """
    bid,ask=book["bid"][0],book["ask"][0]
    buy=round(bid["price"]+improve,8)
    sell=round(ask["price"]-improve,8)
    if not 150<=buy<sell<=450:return None
    best=None
    for lots in range(1,MAX_LOTS+1):
        qty=lots*lot
        # Restrict size using displayed quantities (not proof of fills).
        if qty>min(bid["quantity"],ask["quantity"]):continue
        charge=fees.fee_schedule(buy*qty,sell*qty,broker_profile="zerodha")
        if max(buy*qty+FIXED_FEE,charge["buy_leg"]["cash_debit"])>CAPITAL:continue
        gross=(sell-buy)*qty
        fixed=gross-2*FIXED_FEE
        broker=gross-charge["total_estimated"]
        if fixed<=0 and broker<=0:continue
        value={"buy":buy,"sell":sell,"qty":qty,"lots":lots,
               "fixed_bound":fixed,"broker_bound":broker}
        if best is None or (broker,fixed,-qty)>(best["broker_bound"],best["fixed_bound"],-best["qty"]):
            best=value
    return best


class Capture:
    def __init__(self,seconds,root=None):
        self.seconds=seconds
        self.root=Path(root) if root is not None else service.DATA/"dhan"/"subsecond_research"
        self.lock=Lock()
        self.queue=Queue(maxsize=QUEUE_SIZE)
        self.cohort={}
        self.epoch=0
        self.deadline=0.
        self.thread=None
        self.closed=False
        self.reason=None
        self.stats={"offered":0,"saved":0,"dropped_queue":0,"dropped_writer":0,
                    "hook_errors":0,"bytes":0,"connections":0}
        self.run_dir=None
        self.started_utc=None

    def begin_connection(self,selected):
        # Capture faults must never terminate an existing recording socket.
        if not self.seconds or self.closed:return None
        try:
            with self.lock:
                if self.closed:return None
                if self.thread is None:
                    cohort=choose(selected)
                    if not cohort:return None
                    if not recorder_storage.allow("subsecond_research"):return None
                    self.root.mkdir(parents=True,exist_ok=True)
                    self.run_dir=self.root/("capture_"+uuid.uuid4().hex[:16])
                    self.run_dir.mkdir(mode=0o700)
                    self.cohort={r["identity"]:{k:r[k] for k in ("identity","side","expiry","strike","lot_size")} for r in cohort}
                    self.started_utc=stamp()
                    self.deadline=time.monotonic()+self.seconds
                    self.thread=Thread(target=self._write,daemon=True,name="quantlab-subsecond-research")
                    self.thread.start()
                    LOG.warning("Subsecond research started: %s (%s contracts, %ss)",self.run_dir,len(cohort),self.seconds)
                self.epoch+=1
                self.stats["connections"]+=1
                return self.epoch
        except Exception:
            self.stop("setup_error")
            LOG.warning("Subsecond research setup failed; normal recorder continues")
            return None

    def offer(self,epoch,book,contract,received_ns):
        if epoch is None or self.closed:return
        term=self.cohort.get(book.get("identity"))
        if term is None or any(contract.get(k)!=v for k,v in term.items()):return
        try:
            with self.lock:
                if self.closed or time.monotonic()>=self.deadline:return
            began=time.perf_counter_ns()
            # The existing socket thread performs only a small in-memory
            # computation and bounded enqueue; it never writes research data.
            top=candidate(book,term["lot_size"])
            elapsed=time.perf_counter_ns()
            row={"connection_epoch":epoch,"contract":term,"book":book,
                 "pair_sha256":sha256((book["bid_packet_sha256"]+book["ask_packet_sha256"]).encode()).hexdigest(),
                 "decision_ns":elapsed-began,
                 "receive_to_decision_ns":max(0,elapsed-received_ns),"touch_candidate":top}
            with self.lock:
                if self.closed or time.monotonic()>=self.deadline:return
                self.stats["offered"]+=1
                try:self.queue.put_nowait(row)
                except Full:self.stats["dropped_queue"]+=1
        except Exception:
            with self.lock:self.stats["hook_errors"]+=1

    def stop(self,reason="recorder_stopped"):
        with self.lock:
            self.closed=True
            if self.reason is None:self.reason=reason

    def close(self):
        self.stop()
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=5)

    def _status(self,state):
        with self.lock:
            result={"version":1,"state":state,"reason":self.reason,"started_utc":self.started_utc,
                    "updated_utc":stamp(),"requested_seconds":self.seconds,
                    "cohort":list(self.cohort.values()),"stats":dict(self.stats),
                    "broker_orders_enabled":False,"clock":"local_receive_not_exchange",
                    "source":"validated paired Dhan twentydepth; not full trade tape"}
        temp=self.run_dir/"manifest.tmp"
        temp.write_text(json.dumps(result,indent=2,allow_nan=False),encoding="utf-8")
        temp.replace(self.run_dir/"manifest.json")

    def _write(self):
        state="complete"
        try:
            with (self.run_dir/"books.jsonl").open("x",encoding="utf-8") as handle:
                self._status("recording")
                updated=time.monotonic()
                while True:
                    if time.monotonic()>=self.deadline:self.stop("duration_elapsed")
                    try:
                        row=self.queue.get(timeout=.25)
                    except Empty:
                        if self.closed:break
                        if time.monotonic()-updated>=5:
                            self._status("recording");updated=time.monotonic()
                        continue
                    line=json.dumps(row,separators=(",",":"),allow_nan=False)+"\n"
                    size=len(line.encode("utf-8"))
                    if (self.stats["saved"]>=MAX_ROWS or self.stats["bytes"]+size>MAX_BYTES or
                            not recorder_storage.allow("subsecond_research")):
                        self.stop("research_cap_or_disk_reserve")
                        with self.lock:self.stats["dropped_writer"]+=1
                        continue
                    handle.write(line)
                    with self.lock:
                        self.stats["saved"]+=1
                        self.stats["bytes"]+=size
                    if time.monotonic()-updated>=5:
                        handle.flush();self._status("recording");updated=time.monotonic()
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            self.stop("writer_error")
            state="failed"
            LOG.warning("Subsecond journal writer failed; normal recorder continues")
        finally:
            self.stop()
            with self.lock:
                # All accepted but uncommitted rows are visible as missing.
                self.stats["unaccounted"]=max(0,self.stats["offered"]-self.stats["saved"]-
                    self.stats["dropped_queue"]-self.stats["dropped_writer"])
            try:self._status(state)
            except Exception:LOG.warning("Subsecond research manifest could not be saved")
            LOG.warning("Subsecond research finished: %s (%s)",self.run_dir,self.reason)
