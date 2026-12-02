"""Stable content fingerprints for exact V5 research input slices.

Hash canonical little-endian arrays, shape, schema and finite masks, not file
modification times or entire mutable source caches. Nonfinite feature values
are canonicalized; their finite mask is separately hashed. No data writes.
"""
from hashlib import sha256
import json
import numpy as np


def array_digest(array,rows=None):
    x=np.asarray(array)
    if x.dtype.kind not in "bif uUS".replace(" ",""):
        raise ValueError("Unsupported fingerprint array type")
    if rows is not None:
        rows=np.asarray(rows,dtype=np.int64)
        shape=(len(rows),)+x.shape[1:]
    else:
        shape=x.shape
    if x.dtype.kind in "US":
        dtype=np.dtype("S"+str(x.dtype.itemsize//4 if x.dtype.kind=="U" else x.dtype.itemsize))
    else:
        dtype=x.dtype.newbyteorder("<")
    h=sha256()
    h.update(json.dumps([list(shape),dtype.str],separators=(",",":")).encode())
    for i in range(0,shape[0],1024):
        block=x[i:i+1024] if rows is None else x[rows[i:i+1024]]
        if x.dtype.kind=="f":
            finite=np.isfinite(block)
            h.update(np.ascontiguousarray(finite,dtype=np.uint8).tobytes())
            block=np.where(finite,block,0)
            block=np.where(block==0,0,block)
        h.update(np.ascontiguousarray(block,dtype=dtype).tobytes())
    return h.hexdigest()


def fingerprint(data,split,prepared=None):
    schema={"feature_names":data["names"],"bank_identities":data["bank_identities_frozen_before_first_fold"],
            "horizons":list(data["horizons"])}
    result={"version":"v5_slice_sha256_v1","schema_sha256":sha256(json.dumps(schema,sort_keys=True,
            separators=(",",":")).encode()).hexdigest(),"partitions":{}}
    for name,days in split.items():
        rows=np.flatnonzero(np.isin(data["days"],days))
        if not len(rows):
            raise ValueError("Empty fingerprint partition: "+name)
        arrays={k:data[k] for k in ("days","minutes","targets","classes_by_horizon","observed_by_horizon",
                                   "scheduled_by_horizon","passage","passage_valid","timing") if k in data}
        arrays.update({"raw/"+k:v for k,v in data["blocks"].items()})
        arrays.update({"support/"+k:v for k,v in data["support"].items()})
        if prepared is not None:
            values,bank_valid,ix,hv,normalizers,bank_known=prepared
            arrays.update({"packed/"+k:v for k,v in values.items()})
            arrays.update(bank_valid=bank_valid,history_valid=hv)
            # Store causal history offsets, not absolute row numbers which
            # shift when unrelated sessions are prepended.
            arrays["history_offset"]=np.where(hv,ix-np.arange(len(ix))[:,None],0)
        result["partitions"][name]={"grid_rows":len(rows),"first":str(data["days"][rows[0]]),
                                    "last":str(data["days"][rows[-1]]),
                                    "arrays":{k:array_digest(v,rows) for k,v in sorted(arrays.items())}}
    if prepared is not None:
        result["fit_normalizer_sha256"]={k:{n:array_digest(v) for n,v in f.items()}
                                         for k,f in prepared[4].items()}
        result["bank_known_sha256"]=array_digest(prepared[5])
    result["sha256"]=sha256(json.dumps(result,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    return result
