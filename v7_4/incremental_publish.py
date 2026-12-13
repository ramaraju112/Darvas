"""Isolated publication core. Storage adapter must implement immutable put and read.
No live OCI calls; no mutable latest pointer is published here.
"""
import hashlib
import json
from datetime import date


def publish_delta(storage, *, base_etag, target_etag, target_session, records, records_before):
    if not base_etag or not target_etag or base_etag == target_etag:
        raise ValueError('Invalid snapshot identity')
    if date.fromisoformat(target_session).isoformat() != target_session:
        raise ValueError('Invalid session')
    if type(records_before) is not int or records_before < 0 or not 0 < len(records) <= 250000:
        raise ValueError('Invalid count')
    import math
    seen = set()
    for symbol, day, o, h, l, c, v in records:
        if not isinstance(symbol, str) or not symbol or date.fromisoformat(day).isoformat() != day or day > target_session:
            raise ValueError('Invalid symbol/date')
        if (symbol, day) in seen:
            raise ValueError('Duplicate record')
        seen.add((symbol, day))
        if any(type(x) not in (int, float) or not math.isfinite(x) for x in (o,h,l,c,v)) or min(o,h,l,c)<=0 or l>min(o,c) or h<max(o,c) or v<0:
            raise ValueError('Invalid OHLCV')
    doc = dict(schema_version=1, base_etag=base_etag, target_etag=target_etag, target_session=target_session, records=sorted(records), records_before=records_before, records_after=records_before+len(records))
    encode = lambda x: json.dumps(x, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    payload = encode(doc)
    if len(payload)>32000000:
        raise ValueError('Payload too large')
    digest = hashlib.sha256(payload).hexdigest()
    key = 'increments/v83/'+digest+'.json'
    manifest = dict(schema_version=1, object=key, sha256=digest, bytes=len(payload), base_etag=base_etag, target_etag=target_etag, target_session=target_session, records=len(records))
    def verified_put(name, data):
        storage.put_immutable(name, data)
        if storage.read(name) != data:
            raise IOError('Publication verification failed')
    verified_put(key, payload)
    verified_put('increments/v83/'+digest+'.manifest.json', encode(manifest))
    return manifest
