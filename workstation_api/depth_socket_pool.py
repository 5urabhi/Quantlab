"""Local four-slot subscription lifecycle; no provider or broker calls here."""
from threading import Event, Thread

SLOTS=4
CAPACITY=50


def signature(rows):
    return frozenset((r["identity"],r["security_id"],r["side"],r["expiry"],
                      r["strike"],r["lot_size"]) for r in rows)


def stable_groups(selected, previous=None):
    """Keep retained IDs in their prior slot. Core is packed first initially.

    Empty slots remain explicit. Changing rank, premium or sample cadence
    must not force a reconnect when the verified subscription is unchanged.
    """
    selected=list(selected)
    ids=[r["security_id"] for r in selected]
    if len(ids)>SLOTS*CAPACITY or len(set(ids))!=len(ids):
        raise ValueError("Invalid depth subscription size or duplicate ID")
    if any(not isinstance(i,str) or not i.isdigit() for i in ids):
        raise ValueError("Unverified security ID")
    by_id={r["security_id"]:r for r in selected}
    groups=[[] for _ in range(SLOTS)]
    assigned=set()
    for slot,old in enumerate(previous or groups):
        for row in old:
            key=row["security_id"]
            if key in by_id and key not in assigned:
                groups[slot].append({**by_id[key],"socket_index":slot})
                assigned.add(key)
    ordered=sorted(selected,key=lambda r:r.get("coverage_role")!="core")
    for row in ordered:
        key=row["security_id"]
        if key in assigned:continue
        slot=next(i for i,g in enumerate(groups) if len(g)<CAPACITY)
        groups[slot].append({**row,"socket_index":slot})
        assigned.add(key)
    return groups


class SocketPool:
    """Coordinator-owned lifecycle. Reader owns its own retry/backoff.

    Retire changed subscriptions without disturbing the other slots. Do not
    start any replacement until all affected old readers have actually exited.
    An unchanged worker keeps its original list/dict objects; only metadata
    is refreshed. No two readers can own the same subscription concurrently.
    """
    def __init__(self,run,thread_factory=Thread):
        self.run=run
        self.thread_factory=thread_factory
        self.groups=[[] for _ in range(SLOTS)]
        self.workers={}
        self.retiring=set()
        self.closed=False

    def update(self,selected):
        if self.closed:raise RuntimeError("Closed depth pool")
        if self.retiring:raise RuntimeError("Subscription transition pending")
        desired=stable_groups(selected,self.groups)
        changed=set()
        for i,(old,new) in enumerate(zip(self.groups,desired)):
            if signature(old)==signature(new):
                by_id={r["security_id"]:r for r in new}
                for row in old:
                    row.update(by_id[row["security_id"]])
                desired[i]=old
            else:
                changed.add(i)
                if i in self.workers:
                    self.workers[i][0].set()
                    self.retiring.add(i)
        self.groups=desired
        return changed

    def advance(self):
        if self.closed:return
        if any(self.workers[i][1].is_alive() for i in self.retiring):
            return
        for i in self.retiring:
            self.workers.pop(i,None)
        self.retiring.clear()
        for i,group in enumerate(self.groups):
            if i in self.workers and not self.workers[i][1].is_alive():
                self.workers.pop(i)
            if not group or i in self.workers:continue
            retire=Event()
            cohort=[r.copy() for g in self.groups for r in g]
            worker=self.thread_factory(target=self.run,args=(i,group,retire,cohort),
                daemon=True,name="quantlab-depth-slot-"+str(i))
            self.workers[i]=(retire,worker)
            worker.start()

    def close(self):
        self.closed=True
        for retire,_ in self.workers.values():retire.set()
        # A provider connect has a bounded open/close timeout. Never release
        # the recorder's exclusivity lock while a previous reader is alive.
        for _,worker in self.workers.values():
            while worker.is_alive():worker.join(timeout=1)
        self.workers.clear()
        self.retiring.clear()
