"""Darvas V7.4 integrated browser MVP. Research only, no trading."""
from pathlib import Path
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import secrets
from contextlib import closing
import csv, io, json, os, sqlite3, threading, time, re
import numpy as np
import pandas as pd
import requests
import yfinance as yf
from fastapi import FastAPI, HTTPException, UploadFile, File, Header
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

ROOT=Path(__file__).resolve().parent
DATA=ROOT/'data'; DATA.mkdir(exist_ok=True)
DB=DATA/'darvas.db'
DEFAULT=['ORCL','ACN','INTC','NKE','SEZL','MSFT','NVDA','PLTR','AMD','META','AMZN','AVGO','SPY','QQQ']
LOCK=threading.Lock()
app=FastAPI(title='Darvas V7.4 — Browser MVP',version='0.1.0')
app.mount('/static',StaticFiles(directory=ROOT/'static'),name='static')

from fastapi import Request
from fastapi.responses import Response
import base64
@app.middleware('http')
async def require_auth(request: Request, call_next):
    if request.url.path == "/health" and request.method in ("GET", "HEAD"):
        return await call_next(request)
    user = os.getenv('DARVAS_AUTH_USER')
    password = os.getenv('DARVAS_AUTH_PASSWORD')
    if not user or not password:
        return Response('Authentication is not configured', status_code=503)
    expected = 'Basic '+base64.b64encode((user+':'+password).encode()).decode()
    if not secrets.compare_digest(request.headers.get('authorization','').encode(), expected.encode()):
        return Response('Authentication required', status_code=401, headers={'WWW-Authenticate':'Basic realm="Darvas"'})
    return await call_next(request)


@app.api_route('/health', methods=['GET', 'HEAD'], include_in_schema=False)
def health():
    return Response(status_code=200)

@app.get('/api/market/freshness')
def market_freshness():
    """Read-only coverage against the latest stored eligible price date."""
    with closing(conn()) as c:
        c.execute('BEGIN')
        result = dict(c.execute("""WITH latest AS (
            SELECT u.symbol, (SELECT MAX(b.day) FROM bars b WHERE b.symbol=u.symbol) AS last_day
            FROM market_universe u WHERE u.active=1 AND u.eligible=1
        ), target AS (SELECT MAX(last_day) AS day FROM latest)
        SELECT COUNT(*) AS eligible, COUNT(last_day) AS with_history,
            (SELECT day FROM target) AS latest_stored_session,
            COUNT(CASE WHEN last_day=(SELECT day FROM target) THEN 1 END) AS fresh,
            COUNT(CASE WHEN last_day<(SELECT day FROM target) THEN 1 END) AS older,
            COUNT(CASE WHEN last_day IS NULL THEN 1 END) AS missing
        FROM latest""").fetchone())
        result['historical_records'] = c.execute('SELECT COUNT(*) FROM bars').fetchone()[0]
    result['coverage_percent'] = round(100 * result['fresh'] / result['eligible'], 4) if result['eligible'] else None
    result['note'] = 'Coverage relative to latest stored eligible price date, not the latest exchange session. Legacy sync logs are not used.'
    return result

def conn():
    c=sqlite3.connect(DB,timeout=30); c.row_factory=sqlite3.Row; return c

def init():
    with closing(conn()) as c:
        c.executescript('''CREATE TABLE IF NOT EXISTS bars(symbol TEXT, day TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, PRIMARY KEY(symbol,day));
        CREATE TABLE IF NOT EXISTS positions(symbol TEXT PRIMARY KEY, quantity REAL, cost_basis REAL, horizon TEXT DEFAULT 'position', thesis TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY AUTOINCREMENT, created TEXT, symbol_count INTEGER, notes TEXT);
        CREATE TABLE IF NOT EXISTS alerts(id INTEGER PRIMARY KEY AUTOINCREMENT, created TEXT, symbol TEXT, severity TEXT, message TEXT, delivered INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS notes(symbol TEXT PRIMARY KEY, text TEXT, updated TEXT);
        CREATE TABLE IF NOT EXISTS market_universe(symbol TEXT PRIMARY KEY, exchange TEXT, name TEXT, updated TEXT);
        CREATE TABLE IF NOT EXISTS sync_log(id INTEGER PRIMARY KEY AUTOINCREMENT, run_day TEXT, batch_offset INTEGER, attempted INTEGER, succeeded INTEGER, errors INTEGER, backup TEXT, created TEXT);
        CREATE TABLE IF NOT EXISTS screen_cache(symbol TEXT PRIMARY KEY, payload TEXT NOT NULL, updated TEXT NOT NULL);''')
        existing={r[1] for r in c.execute('PRAGMA table_info(market_universe)')}
        for col,definition in {
            'eligible':'INTEGER NOT NULL DEFAULT 0', 'active':'INTEGER NOT NULL DEFAULT 1',
            'reason':'TEXT', 'last_attempt':'TEXT', 'last_success':'TEXT',
            'failures':'INTEGER NOT NULL DEFAULT 0', 'last_error':'TEXT'
        }.items():
            if col not in existing: c.execute(f'ALTER TABLE market_universe ADD COLUMN {col} {definition}')
        c.execute('CREATE INDEX IF NOT EXISTS ix_universe_queue ON market_universe(active,eligible,last_attempt)')
        c.commit()
# Database initialization runs after the Oracle restore attempt below.

def clean_symbol(s):
    s=str(s).strip().upper()
    if not s or len(s)>16 or any(x not in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-^' for x in s):
        raise ValueError('Invalid ticker')
    return s

def rows(sql,params=()):
