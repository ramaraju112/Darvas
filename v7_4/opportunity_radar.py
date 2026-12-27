"""V8.6 research prioritization. Pure, deterministic scoring; no trading decisions."""
from collections import Counter
import math
import numpy as np

VERSION = "v86-radar-1"
MUST_SCORE = 75
ATTRACTIVE_SCORE = 65
EXTREME_RVOL = 10
MIN_PRICE = 2.0
MIN_DOLLAR_VOLUME = 500_000
STRONG_DOLLAR_VOLUME = 2_000_000
TIERS = ("MUST_CHECK", "ATTRACTIVE", "DEVELOPING", "SPECULATIVE", "BLOCKED", "NO_SETUP")
CLASSIC = {"BREAKOUT_CONFIRMED": 4, "NEAR_BREAKOUT": 3,
           "BREAKOUT_UNCONFIRMED": 2, "BOX_CONFIRMED": 1}
RECOVERY = {"RECOVERY_WATCH": 4, "RECOVERY_EMERGING": 3, "STABILIZING": 1}

def finite(value):
    try:
        f = float(value)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError, OverflowError):
        return None

def market_metrics(numeric):
    """All values from saved OHLCV; no claim of split-adjusted source accuracy.
    Liquidity uses prior 20 completed bars, not a shortened current session.
    """
    d = np.asarray(numeric[-127:], dtype=float)
    op, hi, lo, cl, vol = d.T
    prev = cl[:-1]
    prior_dv = float(np.mean(cl[-21:-1] * vol[-21:-1]))
    prior_vol = float(np.mean(vol[-21:-1]))
    tr = np.maximum(hi[1:] - lo[1:], np.maximum(abs(hi[1:] - prev), abs(lo[1:] - prev)))
    # Gap screening is a caution, not actual corporate-action detection.
    # Includes 126-session early recovery lookback; rounded-price data can have jumps too.
    ratio = op[1:] / prev
    close_ratio = cl[1:] / prev
    jump = bool(np.any((ratio >= 1.8) | (ratio <= 1/1.8) |
                       (close_ratio >= 1.8) | (close_ratio <= 1/1.8)))
    return dict(price=float(cl[-1]), avg_dollar_volume20=round(prior_dv,2),
                last_dollar_volume=round(float(cl[-1]*vol[-1]),2),
                rvol20=round(float(vol[-1]/prior_vol),3) if prior_vol>0 else None,
                atr14_pct=round(float(np.mean(tr[-14:])/cl[-1]*100),2),
                discontinuity=jump, zero_volume=bool(vol[-1]<=0))

def technical(row):
    if row.get("status") != "SHADOW_RESEARCH_ONLY":
        return {"tier": "BLOCKED", "technical_score": None, "strategy": "NONE",
                "reasons": ["Price history not current, incomplete or calculation failed."],
                "classic_strength": 0, "recovery_strength": 0, "metrics": {}}
    m = row.get("radar_metrics") or {}
    c, r = row.get("classic") or {}, row.get("recovery") or {}
    cs, rs = CLASSIC.get(c.get("stage"),0), RECOVERY.get(r.get("stage"),0)
    # Rank independent engines without allowing one model to confirm the other.
    # Recovery engine max is 80 (relative strength unavailable); do not renormalize to 100.
    c_score = finite(c.get("score")) or 0
    r_score = finite(r.get("score")) or 0
    strategy = "CLASSIC" if (cs,c_score) >= (rs,r_score) and cs else "RECOVERY" if rs else "NONE"
    if cs and rs:
        strategy = "BOTH"
    score = round(max(c_score if cs else 0, r_score if rs else 0),1)
    base = dict(technical_score=score, strategy=strategy, classic_strength=cs,
                recovery_strength=rs, classic_score=c_score if cs else 0, recovery_score=r_score if rs else 0, metrics=m)
    if not m or any(finite(m.get(k)) is None for k in ("price","avg_dollar_volume20","atr14_pct")):
        return dict(base, tier="BLOCKED", reasons=["Liquidity/price data unavailable."])
    if m.get("zero_volume"):
        return dict(base, tier="BLOCKED", reasons=["No volume on latest stored session."])
    if m.get("discontinuity") is not False:
        return dict(base, tier="BLOCKED", reasons=["Large historical price discontinuity; verify split/corporate action and adjusted OHLCV."])
    if not cs and not rs:
        return dict(base, tier="NO_SETUP", reasons=["No qualifying independent Classic or Early Recovery stage."])
    concerns = []
    if m["price"] < MIN_PRICE:
        concerns.append("Price below $2; penny-stock/liquidity risk.")
    if m["avg_dollar_volume20"] < MIN_DOLLAR_VOLUME:
        concerns.append("Prior 20-session average dollar volume below $500,000.")
    if m["atr14_pct"] > 10:
        concerns.append("Simple 14-session average true range exceeds 10% of price.")
    if concerns:
        return dict(base, tier="SPECULATIVE", reasons=concerns)
    return dict(base, tier="DEVELOPING", reasons=["Technical candidate; financial and filing review required."])

def qualifies(t,min_stage,min_score):
    return any(t.get(k+"_strength",0)>=min_stage and t.get(k+"_score",0)>=min_score
               for k in ("classic","recovery"))

def combine(row, evidence=None):
    t = technical(row)
    evidence = evidence or {"status":"UNAVAILABLE", "flags":[], "filings":[]}
    out = dict(t, evidence=evidence)
    tier = t["tier"]
    if tier in ("BLOCKED","NO_SETUP"):
        return out
    flags = evidence.get("flags") or []
    if flags:
        # Scoped critical flags are not an automatic sell recommendation.
        out["tier"] = "BLOCKED" if evidence.get("critical") else "SPECULATIVE"
        out["reasons"] = t["reasons"] + flags
        return out
    if tier == "SPECULATIVE":
        return out
    if evidence.get("status") not in ("SCREENED","FINANCIAL_SCREENED"):
        out["reasons"] = ["Technical candidate; SEC financial evidence missing, incomplete or out of date."]
        return out
    if not evidence.get("positive_screen"):
        out["reasons"] = ["SEC facts do not pass every conservative core financial check."]
        return out
    m=t["metrics"]; rvol=finite(m.get("rvol20")) or 0
    strong=qualifies(t,4,MUST_SCORE)
    attractive=qualifies(t,3,ATTRACTIVE_SCORE)
    if rvol>=EXTREME_RVOL:
        out["reasons"] = ["Unusual relative volume (10x or greater); verify news, corporate actions and price/volume quality before promotion."]
    elif t["technical_score"]<ATTRACTIVE_SCORE:
        out["reasons"] = ["Financial screen passed; technical score below 65. Green requires a stronger setup."]
    elif strong and rvol>=1.2 and m["avg_dollar_volume20"]>=STRONG_DOLLAR_VOLUME and evidence.get("status")=="SCREENED":
        out.update(tier="MUST_CHECK",reasons=["Technical score at least 75; strong stage, liquidity, positive core financial screen and limited filing-text review. Independently verify catalysts and corporate actions."])
    elif attractive and rvol>=1:
        out.update(tier="ATTRACTIVE",reasons=["Technical score at least 65; qualifying stage and positive core financial screen. "+("Limited filing-text review completed." if evidence.get("status")=="SCREENED" else "Full filing-text review pending.")+" Research only."])
    else:
        out.update(reasons=["Financial screen passed; setup or relative volume has not reached high-priority thresholds."])
    return out

def shortlisted(rows, max_each=20, speculative=10):
    """Fixed and balanced network budget: top Classic + Recovery, plus distressed candidates."""
    pairs=[(r,technical(r)) for r in rows]
    chosen={}
    for key in ("classic","recovery"):
        candidates=[(r,t) for r,t in pairs if t["tier"]=="DEVELOPING" and t[key+"_strength"]>=1]
        candidates.sort(key=lambda p:(-p[1][key+"_strength"],-(finite((p[0].get(key) or {}).get("score")) or 0),
                                      -p[1]["metrics"]["avg_dollar_volume20"],p[0]["symbol"]))
        for r,_ in candidates[:max_each]:
            chosen[r["symbol"]]=r
    candidates=[(r,t) for r,t in pairs if t["tier"]=="SPECULATIVE"]
    candidates.sort(key=lambda p:(-max(p[1]["classic_strength"],p[1]["recovery_strength"]),-p[1]["technical_score"],p[0]["symbol"]))
    for r,_ in candidates[:speculative]:
        chosen[r["symbol"]]=r
    return list(chosen)

def text_review_candidates(rows,evidence,limit=50):
    candidates=[]
    for row in rows:
        ev=evidence.get(row["symbol"])
        ranked=combine(row,ev)
        if ranked["tier"]!="ATTRACTIVE":continue
        m=ranked["metrics"]
        dark=(qualifies(ranked,4,MUST_SCORE) and (m.get("rvol20") or 0)>=1.2 and
              m["avg_dollar_volume20"]>=STRONG_DOLLAR_VOLUME)
        candidates.append((not dark,-ranked["technical_score"],-m["avg_dollar_volume20"],row["symbol"]))
    return [item[-1] for item in sorted(candidates)[:limit]]

def radar_ready(report):
    return bool(report and report.get("radar_version")==VERSION and isinstance(report.get("radar_context"),dict)
                and isinstance(report.get("results"),list)
                and all(isinstance(r.get("radar"),dict) and r["radar"].get("tier") in TIERS
                        for r in report["results"]))

def view(report, strategy="ALL", tier="ALL", symbol="", offset=0, limit=20):
    rows=report["results"]
    counts=Counter(r["radar"]["tier"] for r in rows)
    selected=[]
    for r in rows:
        a=r["radar"]
        if symbol:
            if r["symbol"]!=symbol: continue
        else:
            if strategy=="CLASSIC" and not a["classic_strength"]: continue
            if strategy=="RECOVERY" and not a["recovery_strength"]: continue
            if tier!="ALL" and a["tier"]!=tier: continue
        selected.append(r)
    def order(r):
        a=r["radar"]
        return (TIERS.index(a["tier"]),-max(a["classic_strength"],a["recovery_strength"]),
                -(a["technical_score"] or 0),-(a["metrics"].get("avg_dollar_volume20") or 0),r["symbol"])
    selected.sort(key=order)
    items=[]
    for r in selected[offset:offset+limit]:
        items.append({"symbol":r["symbol"],"date":r.get("date"),"price":r.get("price"),
                      "classic_stage":(r.get("classic") or {}).get("stage","—"),
                      "recovery_stage":(r.get("recovery") or {}).get("stage","—"),
                      **r["radar"]})
    return dict(session=report["session"],generated_utc=report["generated_utc"],total=len(rows),
                market_coverage_pct=report["market_coverage_pct"],counts={t:counts[t] for t in TIERS},
                context=report["radar_context"],matched=len(selected),offset=offset,limit=limit,items=items)
