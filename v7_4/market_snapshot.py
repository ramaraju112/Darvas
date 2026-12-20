"""Read-only Oracle snapshot refresh; SQLite local promotion preserves user state.

Designed for one Uvicorn worker. Never writes or deletes any OCI object.
"""
import asyncio
from contextlib import asynccontextmanager, closing
from datetime import date, datetime, timezone
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import time


PRESERVE_TABLES = ("positions", "notes", "alerts", "runs", "sync_log")
REQUIRED_TABLES = {"bars", "market_universe", "screen_cache", *PRESERVE_TABLES}
MIN_FREE_EXTRA = 128 * 1024**2


def utc_now():
    return datetime.now(timezone.utc).isoformat()


class RequestDrain:
    """Allow concurrent requests; pause new ones and drain active ones for promotion."""
    def __init__(self):
        self.condition = asyncio.Condition()
        self.active = 0
        self.promoting = False

    @asynccontextmanager
    async def request(self):
        async with self.condition:
            await self.condition.wait_for(lambda: not self.promoting)
            self.active += 1
        try:
            yield
        finally:
            async with self.condition:
                self.active -= 1
                self.condition.notify_all()

    @asynccontextmanager
    async def promotion(self):
        acquired = False
        try:
            async with self.condition:
                await self.condition.wait_for(lambda: not self.promoting)
                self.promoting = True
                acquired = True
                await self.condition.wait_for(lambda: self.active == 0)
            yield
        finally:
            if acquired:
                async with self.condition:
                    self.promoting = False
                    self.condition.notify_all()


def market_stats(path, check=True):
    """Validate a local Oracle snapshot and summarize latest eligible session."""
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=30)) as db:
        if check and db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Snapshot SQLite integrity validation failed")
        tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not REQUIRED_TABLES.issubset(tables):
            raise ValueError("Snapshot schema missing expected tables")
        dates=[r[0] for r in db.execute("""
            SELECT (SELECT MAX(b.day) FROM bars b WHERE b.symbol=u.symbol)
            FROM market_universe u WHERE u.active=1 AND u.eligible=1
        """)]
        valid=[d for d in dates if d is not None]
        if not dates or not valid:
            raise ValueError("Snapshot eligible universe or history empty")
        for d in valid:
            if date.fromisoformat(d).isoformat()!=d:
                raise ValueError("Invalid latest trading date")
        latest=max(valid)
        fresh=valid.count(latest)
        return {
            "latest_session": latest,
            "eligible_symbols": len(dates),
            "fresh_at_snapshot_session": fresh,
            "snapshot_coverage_pct": round(100*fresh/len(dates),4),
            "bar_count": db.execute("SELECT COUNT(*) FROM bars").fetchone()[0],
        }


def check_candidate(stats, loaded, expected_session):
    if not expected_session:
        raise ValueError("Exchange calendar unavailable")
    if stats["latest_session"] > expected_session:
        raise ValueError("Candidate has future or incomplete session")
    if stats["fresh_at_snapshot_session"] * 100 < 99 * stats["eligible_symbols"]:
        raise ValueError("Candidate coverage below 99% at its latest session")
    if loaded and (
        stats["latest_session"] < loaded["latest_session"]
        or stats["bar_count"] < loaded["bar_count"]
    ):
        raise ValueError("Candidate regresses market history; manual review required")


def remote_candidate(client, namespace, bucket, key, data_dir, loaded_etag,
                     loaded_stats, expected_session):
    """HEAD cheap; download only a new ETag, then validate before any local write."""
    head=client.head_object(namespace,bucket,key)
    etag=head.headers["etag"]
    if not etag:
        raise ValueError("Missing snapshot identity")
    if etag==loaded_etag:
        return None
    size=int(head.headers["content-length"])
    if size<=0:
        raise ValueError("Invalid snapshot size")
    if shutil.disk_usage(data_dir).free<size+MIN_FREE_EXTRA:
        raise OSError("Insufficient local disk headroom for safe snapshot refresh")
    path=None
    try:
        with tempfile.NamedTemporaryFile(dir=data_dir,prefix="refresh-",suffix=".db",delete=False) as f:
            path=Path(f.name)
            response=client.get_object(namespace,bucket,key,if_match=etag)
            if response.headers["etag"]!=etag:
                raise ValueError("Snapshot identity changed during download")
            for chunk in response.data.raw.stream(1024*1024,decode_content=False):
                f.write(chunk)
        if path.stat().st_size!=size:
            raise ValueError("Incomplete snapshot download")
        stats=market_stats(path)
        check_candidate(stats,loaded_stats,expected_session)
        return path,etag,stats
    except BaseException:
        if path is not None:
            path.unlink(missing_ok=True)
        raise


def _check_no_sidecars(path):
    if any(Path(str(path)+suffix).exists() for suffix in ("-wal","-shm","-journal")):
        raise RuntimeError("SQLite journal sidecar present; refusing to replace active database")


def _table_columns(db,table,schema):
    return [r[1] for r in db.execute(f"PRAGMA {schema}.table_info({table})")]


def promote_candidate(candidate, local, before_replace=None):
    """Called only with active API requests drained and the existing writer lock held.

    Copy the five known local state tables and preserve AUTOINCREMENT high-water
    marks. No market or personal-state uploads to Oracle. Any error before
    atomic os.replace leaves the old DB untouched.
    """
    import os
    candidate,local=Path(candidate),Path(local)
    if candidate.resolve()==local.resolve():
        raise ValueError("Candidate equals live DB")
    _check_no_sidecars(local)
    _check_no_sidecars(candidate)
    # Fail closed if app schema has unknown local tables that could hold user data.
    allowed=REQUIRED_TABLES | {"sqlite_sequence","sqlite_stat1","sqlite_stat4"}
    with closing(sqlite3.connect(candidate.resolve().as_uri()+'?mode=rw',uri=True,timeout=30)) as db:
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("ATTACH DATABASE ? AS previous",(local.resolve().as_uri()+"?mode=ro",))
        old_tables={x[0] for x in db.execute("SELECT name FROM previous.sqlite_master WHERE type='table'")}
        if old_tables-allowed:
            raise ValueError("Unexpected local database tables; manual review required")
        db.execute("BEGIN IMMEDIATE")
        try:
            for table in PRESERVE_TABLES:
                columns=_table_columns(db,table,"main")
                old_columns=_table_columns(db,table,"previous")
                if not columns or columns!=old_columns:
                    raise ValueError("Local-state schema mismatch: "+table)
                quoted=",".join('"'+col.replace('"','""')+'"' for col in columns)
                db.execute(f"DELETE FROM main.{table}")
                db.execute(f"INSERT INTO main.{table} ({quoted}) SELECT {quoted} FROM previous.{table}")
                old_count=db.execute(f"SELECT COUNT(*) FROM previous.{table}").fetchone()[0]
                new_count=db.execute(f"SELECT COUNT(*) FROM main.{table}").fetchone()[0]
                if old_count!=new_count:
                    raise ValueError("Local-state copy count mismatch")
            # Avoid reusing old deleted IDs in alert/run log tables.
            if "sqlite_sequence" in old_tables:
                for table in ("alerts","runs","sync_log"):
                    seq=db.execute("SELECT seq FROM previous.sqlite_sequence WHERE name=?",(table,)).fetchone()
                    if seq is not None:
                        current=db.execute("SELECT seq FROM main.sqlite_sequence WHERE name=?",(table,)).fetchone()
                        db.execute("DELETE FROM main.sqlite_sequence WHERE name=?",(table,))
                        db.execute("INSERT INTO main.sqlite_sequence(name,seq) VALUES (?,?)",
                                   (table,max(seq[0],current[0] if current else 0)))
            # Recompute screening results from newly authoritative bars.
            db.execute("DELETE FROM main.screen_cache")
            db.commit()
        except BaseException:
            db.rollback()
            raise
        db.execute("DETACH DATABASE previous")
        if db.execute("PRAGMA quick_check").fetchall()!=[("ok",)]:
            raise ValueError("Candidate integrity failed after local-state copy")
    _check_no_sidecars(local)
    _check_no_sidecars(candidate)
    if before_replace:
        before_replace() # remote ETag recheck immediately before local publication
    os.replace(candidate,local)


_session_cache={"checked":0.0,"session":None}
_calendar_lock=threading.Lock()


def latest_completed_session():
    """NYSE calendar incl. weekends, holidays and early closes. Fail closed."""
    with _calendar_lock:
        current=time.monotonic()
        if current-_session_cache["checked"] < 30 and _session_cache["checked"]>0:
            return _session_cache["session"]
        session=None
        try:
            import pandas as pd
            import pandas_market_calendars as mcal
            now=pd.Timestamp.now(tz="UTC")
            schedule=mcal.get_calendar("NYSE").schedule(
                start_date=(now-pd.Timedelta(days=30)).date(),end_date=now.date())
            completed=schedule[schedule.market_close<=now]
            if not completed.empty:
                session=completed.index[-1].strftime("%Y-%m-%d")
        except Exception:
            pass
        _session_cache.update(checked=current,session=session)
        return session


def freshness_status(day,expected):
    if not expected:
        return "DATA_FRESHNESS_UNKNOWN"
    if not day:
        return "DATA_INCOMPLETE"
    if day!=expected:
        return "DATA_STALE" if day<expected else "DATA_FUTURE"
    return "CURRENT"


def block_stale_signal(result,expected):
    """Gate even previously cached positive watches; keep date/price for research."""
    state=freshness_status(result.get("date"),expected)
    result["expected_session"]=expected
    result["freshness_status"]=state
    if state!="CURRENT":
        # Preserve an existing insufficient-history classification, but always
        # suppress any flags if freshness is not established.
        result["status"]=state
        for key in ("darvas_watch","recovery_watch","recovery_discovery"):
            result[key]=False
        for key in ("stage","darvas_stage","recovery_stage"):
            result[key]=state
        for key in ("darvas","recovery","classic"):
            if key in result:
                result[key]={**result[key],"stage":state,"watch":False,"discovery":False,
                             "score":0,"reasons":["Stored session is not verified current; no actionable signal."]}
    return result
