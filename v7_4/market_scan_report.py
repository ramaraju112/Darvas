"""Background, research-only V7.5 scan. No market or personal object writes."""
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import gzip
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile

import numpy as np
import pandas as pd
from engines.v75 import VERSION, classic, recovery
from opportunity_radar import VERSION as RADAR_VERSION, market_metrics, text_review_candidates, combine, radar_ready
import sec_research
from market_snapshot import market_stats, latest_completed_session, freshness_status, utc_now

REPORT_KEY = "reports/v83/v75-market-scan.json.gz"
SNAPSHOT_KEY = "snapshots/darvas.db"
REPORT_VERSION = "v83-background-1"
MAX_COMPRESSED = 16 * 1024**2
MAX_JSON = 64 * 1024**2
TOP_LIMIT = 100

def read_saved(client, namespace, bucket):
    """Return (report, report ETag); missing report is a normal first-run state."""
    import oci
    try:
        head = client.head_object(namespace, bucket, REPORT_KEY)
    except oci.exceptions.ServiceError as exc:
        if exc.status == 404:
            return None, None
        raise
    etag = head.headers["etag"]
    size = int(head.headers["content-length"])
    if not etag or not 0 < size <= MAX_COMPRESSED:
        raise ValueError("Report size or identity invalid")
    obj = client.get_object(namespace, bucket, REPORT_KEY, if_match=etag)
    if obj.headers.get("etag") != etag:
        raise ValueError("Report changed during download")
    chunks = bytearray()
    for chunk in obj.data.raw.stream(1024*1024, decode_content=False):
        chunks.extend(chunk)
        if len(chunks) > size:
            raise ValueError("Report size exceeded")
    if len(chunks) != size:
        raise ValueError("Report truncated")
    with gzip.GzipFile(fileobj=io.BytesIO(chunks)) as stream:
        raw = stream.read(MAX_JSON+1)
    if len(raw) > MAX_JSON:
        raise ValueError("Expanded report too large")
    report = json.loads(raw)
    if not isinstance(report, dict):
        raise ValueError("Report schema invalid")
    return report, etag

def report_matches(report, snapshot_etag, expected):
    if not (report and snapshot_etag and expected):
        return False
    if (report.get("report_version") != REPORT_VERSION
        or report.get("engine_version") != VERSION
        or report.get("snapshot_etag") != snapshot_etag
        or report.get("session") != expected):
        return False
    results = report.get("results")
    if not isinstance(results, list) or not results or len(results) != report.get("total"):
        return False
    if not all(isinstance(r, dict) and isinstance(r.get("symbol"), str) and r.get("status") for r in results):
        return False
    return len({r["symbol"] for r in results}) == len(results)

def build_report(path, snapshot_etag, expected):
    stats = market_stats(path)
    if stats["latest_session"] != expected or stats["fresh_at_snapshot_session"]*100 < 99*stats["eligible_symbols"]:
        raise ValueError("Production snapshot not current at 99% eligible coverage")
    results = []
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True)) as db:
        symbols = [r[0] for r in db.execute("""
            SELECT symbol FROM market_universe WHERE active=1 AND eligible=1
            AND symbol NOT IN ('SPY','QQQ') ORDER BY symbol
        """)]
        if not symbols:
            raise ValueError("Empty eligible universe")
        for index, symbol in enumerate(symbols,1):
            item = {"symbol":symbol}
            try:
                # Engines only need OHLCV; avoid recalculating unused HMA/ATR indicators.
                d = pd.read_sql_query("SELECT day,open,high,low,close,volume FROM bars WHERE symbol=? ORDER BY day",db,params=(symbol,))
                day = str(d.iloc[-1]["day"]) if len(d) else None
                item.update(bars=len(d),date=day)
                if len(d)<65:
                    item.update(status="DATA_INCOMPLETE")
                elif freshness_status(day,expected)!="CURRENT":
                    item.update(status=freshness_status(day,expected))
                else:
                    numeric=d[["open","high","low","close","volume"]].to_numpy(dtype=float)
                    if not np.isfinite(numeric).all() or (numeric[:,:4]<=0).any() or (numeric[:,4]<0).any():
                        raise ValueError("Invalid price or volume")
                    if (numeric[:,1] < numeric[:,2]).any():
                        raise ValueError("High below low")
                    item.update(status="SHADOW_RESEARCH_ONLY",price=round(float(d.iloc[-1]["close"]),3),
                                classic=classic(d),recovery=recovery(d),radar_metrics=market_metrics(numeric))
                    # Reject non-finite output before report publication.
                    json.dumps(item,allow_nan=False)
            except Exception as exc:
                item={"symbol":symbol,"status":"CALCULATION_ERROR","error_type":type(exc).__name__}
            results.append(item)
            if index%500==0 or index==len(symbols):
                print(f"Evaluated {index}/{len(symbols)} eligible symbols",flush=True)
    report={"report_version":REPORT_VERSION,"engine_version":VERSION,"snapshot_etag":snapshot_etag,
            "session":expected,"generated_utc":utc_now(),"total":len(symbols),
            "market_coverage_pct":stats["snapshot_coverage_pct"],"results":results}
    if not report_matches(report,snapshot_etag,expected):
        raise ValueError("Scan results incomplete or inconsistent")
    return report

def summarize(report):
    rows=report["results"]
    good=[r for r in rows if r["status"]=="SHADOW_RESEARCH_ONLY"]
    classic_rows=[r for r in good if r.get("classic",{}).get("watch") or r.get("classic",{}).get("stage") not in ("NONE","DATA_INCOMPLETE","BOX_FORMING","TREND_CANDIDATE")]
    recovery_rows=[r for r in good if r.get("recovery",{}).get("stage") not in ("NONE","DATA_INCOMPLETE","DECLINE_MONITOR","RECOVERY_FAILED")]
    decline=[r for r in good if r.get("recovery",{}).get("stage")=="DECLINE_MONITOR" and r["recovery"].get("prior_decline_pct",0)>=15]
    problems=[r for r in rows if r["status"]!="SHADOW_RESEARCH_ONLY"]
    def ranked(items,key,field):
        return sorted(items,key=lambda r:(-float(r.get(key,{}).get(field,0) or 0),r["symbol"]))[:TOP_LIMIT]
    # Derive per-stage counts and top 20 from ALL evaluated stocks, not
    # from the already truncated combined top-100 lists. The published
    # report schema and engine rules remain unchanged.
    def groups(key, stages):
        result={}
        for stage in stages:
            members=[r for r in good if r.get(key,{}).get("stage")==stage]
            field="prior_decline_pct" if stage=="DECLINE_MONITOR" else "score"
            result[stage]={"count":len(members),"items":ranked(members,key,field)[:20]}
        return result
    strategy_groups={
        "classic":groups("classic",("BREAKOUT_CONFIRMED","NEAR_BREAKOUT","BREAKOUT_UNCONFIRMED","BOX_CONFIRMED")),
        "recovery":groups("recovery",("RECOVERY_WATCH","RECOVERY_EMERGING","STABILIZING","DECLINE_MONITOR"))
    }
    return {"session":report["session"],"generated_utc":report["generated_utc"],"total":report["total"],
            "radar_context":report.get("radar_context"),
            "radar_counts":dict(Counter(r["radar"]["tier"] for r in rows)) if radar_ready(report) else None,
            "strategy_groups":strategy_groups,"strategy_display_limit":20,
            "successful":len(good),"market_coverage_pct":report["market_coverage_pct"],
            "classic_count":len(classic_rows),"recovery_count":len(recovery_rows),"decline_count":len(decline),
            "problem_count":len(problems),"status_counts":dict(Counter(r["status"] for r in rows)),
            "display_limit":TOP_LIMIT,"classic":ranked(classic_rows,"classic","score"),
            "recovery":ranked(recovery_rows,"recovery","score"),"declines":ranked(decline,"recovery","prior_decline_pct"),
            "problems":problems[:TOP_LIMIT]}

def attach_radar(report,previous=None):
    rows=report["results"]
    symbols=[row["symbol"] for row in rows]
    cache={}
    if radar_ready(previous):
        cache={r["symbol"]:r["radar"].get("evidence",{}) for r in previous["results"]}
    old_context=(previous or {}).get("radar_context") or {}
    same_day=(sec_research.configured() and old_context.get("sec_status")=="COMPLETED"
              and old_context.get("sec_checked_date")==datetime.now(timezone.utc).date().isoformat()
              and set(cache)==set(symbols))
    if same_day:
        # More than one successful sync per UTC day need not re-download both nightly archives.
        evidence=cache
        context=dict(old_context,reused_same_day=True)
        print("Reusing today's full-universe SEC evidence; no duplicate archive download",flush=True)
    else:
        try:
            evidence, context=sec_research.enrich(symbols,cache,lambda ev:text_review_candidates(rows,ev))
        except Exception:
            evidence={}
            context={"sec_status":"SOURCE_UNAVAILABLE","sec_configured":sec_research.configured(),
                     "sec_attempted":0,"sec_universe":len(symbols),"shortlist_count":0}
    for row in rows:
        ev=evidence.get(row["symbol"]) or {"status":context["sec_status"],"flags":[],"filings":[]}
        row["radar"]=combine(row,ev)
    context["sec_universe"]=len(symbols)
    context["sec_available"]=len(evidence)
    context["sec_screened"]=sum(e.get("status") in ("SCREENED","FINANCIAL_SCREENED") for e in evidence.values())
    context.setdefault("sec_text_reviewed",0)
    context.setdefault("sec_mapped",0)
    context.setdefault("sec_reused",0)
    context.setdefault("sec_unmatched",0)
    report["radar_context"]=context
    report["radar_version"]=RADAR_VERSION
    if not radar_ready(report):
        raise ValueError("Radar report incomplete")
    return report

def run(client, namespace, bucket, expected):
    if not expected:
        raise ValueError("Trading calendar unavailable")
    source=client.head_object(namespace,bucket,SNAPSHOT_KEY)
    etag=source.headers["etag"]
    size=int(source.headers["content-length"])
    if not etag or size<=0:
        raise ValueError("Production snapshot identity invalid")
    existing, report_etag=read_saved(client,namespace,bucket)
    if (report_matches(existing,etag,expected) and radar_ready(existing)
        and existing["radar_context"].get("sec_configured")==sec_research.configured()
        and (not sec_research.configured() or
             (existing["radar_context"].get("sec_status")=="COMPLETED"
              and existing["radar_context"].get("sec_checked_date")==datetime.now(timezone.utc).date().isoformat()))):
        print("Saved scan and radar already match latest production snapshot",flush=True)
        return "UP_TO_DATE", summarize(existing)
    if report_matches(existing,etag,expected) and all("radar_metrics" in r or r.get("status")!="SHADOW_RESEARCH_ONLY" for r in existing["results"]):
        # Copy row containers: previous evidence is needed for accession-matched reuse.
        report=dict(existing,results=[dict(r) for r in existing["results"]],generated_utc=utc_now())
        print("Reusing verified technical scan; refreshing financial evidence",flush=True)
    else:
        report=None
    if report is None:
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/"production.db"
            obj=client.get_object(namespace,bucket,SNAPSHOT_KEY,if_match=etag)
            if obj.headers.get("etag")!=etag:
                raise ValueError("Production identity changed during download")
            with path.open("wb") as f:
                for chunk in obj.data.raw.stream(1024*1024,decode_content=False):
                    f.write(chunk)
            if path.stat().st_size!=size:
                raise ValueError("Production snapshot download incomplete")
            # A read-only query avoids a full scan on stale snapshots; build_report validates integrity.
            with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
                newest=db.execute("SELECT MAX(b.day) FROM bars b JOIN market_universe u ON u.symbol=b.symbol WHERE u.active=1 AND u.eligible=1").fetchone()[0]
            if newest!=expected:
                print(f"Waiting for production session {expected}; available {newest}",flush=True)
                return "WAITING_FOR_CURRENT_SNAPSHOT", None
            report=build_report(path,etag,expected)
    attach_radar(report,existing)
    raw=json.dumps(report,allow_nan=False,separators=(",",":")).encode()
    if len(raw)>MAX_JSON:
        raise ValueError("Expanded report exceeds bounded storage size")
    payload=gzip.compress(raw,compresslevel=5)
    if len(payload)>MAX_COMPRESSED:
        raise ValueError("Report exceeds bounded storage size")
    if client.head_object(namespace,bucket,SNAPSHOT_KEY).headers["etag"]!=etag:
        raise RuntimeError("Production changed during scan; not publishing older results")
    # Only one rolling research object; never mutate the market database or personal state.
    condition={"if_match":report_etag} if report_etag else {"if_none_match":"*"}
    saved=client.put_object(namespace,bucket,REPORT_KEY,payload,
                            content_length=len(payload),content_type="application/gzip",**condition)
    confirmed, confirmed_etag=read_saved(client,namespace,bucket)
    if confirmed_etag!=saved.headers["etag"] or not report_matches(confirmed,etag,expected) or not radar_ready(confirmed):
        raise RuntimeError("Saved report verification failed")
    print(f"Published verified research report ({len(payload):,} bytes)",flush=True)
    return "PUBLISHED", summarize(report)

def main():
    import oci
    config={"region":os.environ["OCI_REGION"].strip(),"tenancy":os.environ["OCI_TENANCY_OCID"].strip(),
            "user":os.environ["OCI_USER_OCID"].strip(),"fingerprint":os.environ["OCI_FINGERPRINT"].strip(),
            "key_content":os.environ["OCI_PRIVATE_KEY"].strip().replace("\\n","\n")}
    oci.config.validate_config(config)
    client=oci.object_storage.ObjectStorageClient(config,timeout=(30,300))
    status, report=run(client,os.environ["OCI_NAMESPACE"].strip(),os.environ["OCI_BUCKET_NAME"].strip(),latest_completed_session())
    lines=["# V7.5 Background Market Scan",f"- Result: {status}"]
    if report:
        lines += [f"- Session: {report['session']}",f"- Attempted: {report['total']}",f"- Successfully evaluated: {report['successful']}",
                  f"- Classic qualifying: {report['classic_count']}",f"- Recovery emerging/stabilizing: {report['recovery_count']}",
                  f"- Incomplete, stale or errors: {report['problem_count']}"]
        if report.get("radar_context"):
            lines += ["\n# V8.6 Full Market Financial Intelligence",
                      f"- SEC screening: {report['radar_context']['sec_status']}",
                      f"- SEC universe: {report['radar_context']['sec_universe']}",
                      f"- SEC mapped: {report['radar_context']['sec_mapped']}",
                      f"- Structured facts reused: {report['radar_context']['sec_reused']}",
                      f"- Deep text candidates: {report['radar_context']['shortlist_count']}",
                      f"- Limited filing texts reviewed: {report['radar_context']['sec_text_reviewed']}",
                      f"- SEC screened: {report['radar_context']['sec_screened']}",
                      *[f"- {key}: {count}" for key,count in sorted(report['radar_counts'].items())]]
    print("\n".join(lines))
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as f: f.write("\n".join(lines)+"\n")

if __name__=="__main__":
    main()
