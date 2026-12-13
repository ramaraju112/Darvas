"""Phase 1B core: apply a verified append-only market delta atomically.
No network access or automatic execution. Caller must verify publication identity.
"""
import hashlib
import json
import math
from datetime import date


def apply_delta(conn, payload, sha256, base_etag, target_etag):
    if conn.in_transaction:
        raise ValueError('Dedicated connection required')
    if len(payload) > 32_000_000 or hashlib.sha256(payload).hexdigest() != sha256:
        raise ValueError('Invalid payload size or digest')
    doc = json.loads(payload)
    if doc['schema_version'] != 1 or doc['base_etag'] != base_etag or doc['target_etag'] != target_etag or not base_etag or not target_etag or base_etag == target_etag:
        raise ValueError('Invalid snapshot identity')
    session = date.fromisoformat(doc['target_session'])
    records = doc['records']
    if not isinstance(records, list) or not records or len(records) > 250_000:
        raise ValueError('Invalid record count')
    seen = set()
    for row in records:
        symbol, day, o, h, l, c, v = row
        if not isinstance(symbol, str) or not symbol or date.fromisoformat(day).isoformat() != day or date.fromisoformat(day) > session:
            raise ValueError('Invalid symbol or date')
        if any(type(x) not in (int,float) or not math.isfinite(x) for x in (o,h,l,c,v)) or min(o,h,l,c)<=0 or l>min(o,c) or h<max(o,c) or v<0:
            raise ValueError('Invalid OHLCV')
        if (symbol,day) in seen:
            raise ValueError('Duplicate delta record')
        seen.add((symbol,day))
    try:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('CREATE TABLE IF NOT EXISTS market_snapshot_identity (id INTEGER PRIMARY KEY CHECK(id=1), etag TEXT NOT NULL)')
        state = conn.execute('SELECT etag FROM market_snapshot_identity WHERE id=1').fetchone()
        if state and state[0] == target_etag:
            conn.rollback()
            return 'already_applied'
        if not state or state[0] != base_etag:
            raise ValueError('Local snapshot identity mismatch')
        before = conn.execute('SELECT COUNT(*) FROM bars').fetchone()[0]
        if before != doc['records_before'] or before + len(records) != doc['records_after']:
            raise ValueError('Record count mismatch')
        eligible = {r[0] for r in conn.execute('SELECT symbol FROM market_universe WHERE active=1 AND eligible=1')}
        if any(r[0] not in eligible for r in records):
            raise ValueError('Ineligible symbol')
        conn.executemany('INSERT INTO bars(symbol,day,open,high,low,close,volume) VALUES (?,?,?,?,?,?,?)', records)
        if conn.execute('SELECT COUNT(*) FROM bars').fetchone()[0] != doc['records_after']:
            raise ValueError('Final count mismatch')
        conn.executemany('DELETE FROM screen_cache WHERE symbol=?', [(s,) for s in sorted({r[0] for r in records})])
        conn.execute('UPDATE market_snapshot_identity SET etag=? WHERE id=1', (target_etag,))
        conn.commit()
        return 'applied'
    except BaseException:
        conn.rollback()
        raise
