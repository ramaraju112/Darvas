"""Bounded free SEC public-data screening, not comprehensive fundamental research.
Only called from GitHub background job; never sends portfolio or user data.
"""
from datetime import date, datetime, timezone, timedelta
from html.parser import HTMLParser
import json
import math
import os
import re
import time
import shutil
import tempfile
import zipfile
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError

PERIODIC = {"10-K","10-Q","20-F","40-F","10-K/A","10-Q/A","20-F/A","40-F/A"}
CURRENT = {"8-K","6-K","8-K/A","6-K/A"}
FILINGS = PERIODIC | CURRENT | {"S-1","S-3","F-1","F-3","424B5","424B3"}
CONTACT_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
# More conservative than SEC's 10 requests/sec limit.
REQUEST_GAP=0.34
BUDGET_SECONDS=180
MAX_BODY=12*1024**2
TAGS={
    "cash":("CashAndCashEquivalentsAtCarryingValue","CashAndCashEquivalents","CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"),
    "assets":("Assets",),
    "liabilities":("Liabilities",),
    "equity":("StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest","StockholdersEquity","Equity"),
    "current_assets":("AssetsCurrent","CurrentAssets"),
    "current_liabilities":("LiabilitiesCurrent","CurrentLiabilities"),
    "long_term_debt_current":("LongTermDebtCurrent",),
    "long_term_debt_noncurrent":("LongTermDebtNoncurrent",),
    "net_income":("NetIncomeLoss","ProfitLoss","ProfitLossAttributableToOwnersOfParent"),
    "revenue":("RevenueFromContractWithCustomerExcludingAssessedTax","Revenues","SalesRevenueNet","Revenue"),
    "operating_cash_flow":("NetCashProvidedByUsedInOperatingActivities","CashFlowsFromUsedInOperatingActivities"),
    "capex":("PaymentsToAcquirePropertyPlantAndEquipment","PurchaseOfPropertyPlantAndEquipment"),
    "shares":("CommonStockSharesOutstanding","EntityCommonStockSharesOutstanding","NumberOfSharesOutstanding"),

}
# Restricted cash is deliberately not treated as available to support green priority.
TAGS["cash"]=TAGS["cash"][:2]

class BudgetExceeded(Exception): pass
class SourceDenied(Exception): pass

def configured():
    return bool(CONTACT_RE.fullmatch(os.getenv("SEC_RESEARCH_CONTACT","").strip()))

def iso(v):
    try: return date.fromisoformat(v)
    except (ValueError, TypeError): return None

class SECClient:
    def __init__(self, contact, budget=BUDGET_SECONDS):
        if not CONTACT_RE.fullmatch(contact): raise ValueError("SEC contact not configured")
        self.ua="Darvas research "+contact
        self.deadline=time.monotonic()+budget
        self.last=0.
        self.denied=False
    def fetch(self,url, as_json=True):
        if self.denied: raise SourceDenied()
        if not url.startswith(("https://www.sec.gov/","https://data.sec.gov/")):
            raise ValueError("Unsupported SEC URL")
        if time.monotonic()+1 >= self.deadline: raise BudgetExceeded()
        time.sleep(max(0,REQUEST_GAP-(time.monotonic()-self.last)))
        self.last=time.monotonic()
        try:
            req=Request(url,headers={"User-Agent":self.ua,"Accept":"application/json" if as_json else "text/html","Accept-Encoding":"identity"})
            with urlopen(req,timeout=min(6,max(1,self.deadline-time.monotonic()))) as response:
                data=bytearray()
                while True:
                    if time.monotonic()>=self.deadline: raise BudgetExceeded()
                    chunk=response.read(64*1024)
                    if not chunk: break
                    data.extend(chunk)
                    if len(data)>MAX_BODY: raise ValueError("SEC response too large")
        except HTTPError as exc:
            if exc.code in (403,429):
                self.denied=True
                raise SourceDenied() from exc
            raise
        return json.loads(data) if as_json else bytes(data).decode("utf-8","replace")
    def ticker_map(self):
        data=self.fetch("https://www.sec.gov/files/company_tickers.json")
        mapping={}
        for rec in data.values():
            ticker=str(rec.get("ticker","")).upper().replace(".","-")
            cik=rec.get("cik_str")
            if not ticker or not isinstance(cik,int): continue
            if ticker in mapping and mapping[ticker]!=cik:
                mapping[ticker]=None
            else: mapping[ticker]=cik
        return mapping

def filing_list(submissions, cik, today):
    recent=submissions.get("filings",{}).get("recent",{})
    out=[]
    for i,form in enumerate(recent.get("form",[])):
        if form not in FILINGS: continue
        try:
            accn=recent["accessionNumber"][i]; filed=recent["filingDate"][i]
            report=recent["reportDate"][i]; doc=recent["primaryDocument"][i]
        except (IndexError,KeyError,TypeError): continue
        if not iso(filed) or iso(filed)>today: continue
        if not re.fullmatch(r"\d{10}-\d{2}-\d{6}",accn or ""): continue
        base=f"https://www.sec.gov/Archives/edgar/data/{cik}/{accn.replace('-','')}/"
        entry={"form":form,"filed":filed,"report_date":report,"accession":accn,
               "url":base+accn+"-index.htm"}
        if re.fullmatch(r"[A-Za-z0-9_.-]+",doc or "") and doc not in (".",".."):
            entry["document"]=base+doc
        out.append(entry)
    return sorted(out,key=lambda x:(x["filed"],x["accession"]),reverse=True)

def facts_for(data, name, periodic, today, start=None, end=None, prior=False):
    """Single filing accession, USD, same accounting period; never mix fiscal periods."""
    root=data.get("facts",{})
    end=end or periodic.get("report_date")
    if not iso(end): return None
    for tag in TAGS[name]:
        candidates=[]
        for taxonomy in ("us-gaap","ifrs-full","dei"):
            series=root.get(taxonomy,{}).get(tag,{}).get("units",{}).get("shares" if name=="shares" else "USD",[])
            for x in series:
                if x.get("accn")!=periodic["accession"] or x.get("end")!=end or x.get("form") not in PERIODIC:
                    continue
                filed=iso(x.get("filed"))
                if not filed or filed>today: continue
                value=x.get("val")
                if not isinstance(value,(int,float)) or isinstance(value,bool) or not math.isfinite(value): continue
                flow=name in ("net_income","revenue","operating_cash_flow","capex")
                a=iso(x.get("start"))
                if flow:
                    if not a: continue
                    days=(iso(end)-a).days
                    if not 65<=days<=400 or (start and x.get("start")!=start): continue
                elif a: continue
                candidates.append({"value":float(value),"start":x.get("start"),"end":end,"tag":taxonomy+":"+tag})
        if candidates:
            # Prefer YTD/annual, not a quarter if the matching cumulative period exists.
            best=sorted(candidates,key=lambda x:x["start"] or "")[0]
            if any(x["start"]==best["start"] and x["value"]!=best["value"] for x in candidates):
                return None  # conflicting facts
            return best
    return None

def analyze_facts(data, periodic, today):
    metrics={}
    for name in ("cash","assets","liabilities","equity","current_assets","current_liabilities","long_term_debt_current","long_term_debt_noncurrent"):
        metrics[name]=facts_for(data,name,periodic,today)
    ocf=facts_for(data,"operating_cash_flow",periodic,today)
    metrics["operating_cash_flow"]=ocf
    metrics["shares"]=facts_for(data,"shares",periodic,today)
    metrics["capex"]=facts_for(data,"capex",periodic,today,start=ocf["start"]) if ocf else None
    metrics["free_cash_flow"]=None
    if ocf and metrics["capex"] and metrics["capex"]["value"]>=0:
        metrics["free_cash_flow"]={"value":ocf["value"]-metrics["capex"]["value"],
                                   "start":ocf["start"],"end":ocf["end"],"tag":"derived:OCF-capex"}
    for name in ("net_income","revenue"):
        metrics[name]=facts_for(data,name,periodic,today,start=ocf["start"]) if ocf else None
    vals={k:(v["value"] if v else None) for k,v in metrics.items()}
    flags=[]; critical=False
    if vals["equity"] is not None and vals["equity"]<=0:
        flags.append("Non-positive reported shareholders' equity."); critical=True
    if vals["assets"] is not None and vals["liabilities"] is not None and vals["liabilities"]>vals["assets"]:
        flags.append("Reported liabilities exceed assets."); critical=True
    if vals["current_assets"] is not None and vals["current_liabilities"] is not None and vals["current_assets"]<vals["current_liabilities"]:
        flags.append("Negative reported working capital.")
    if vals["net_income"] is not None and vals["net_income"]<0:
        flags.append("Reported net loss for latest cumulative period.")
    if vals["operating_cash_flow"] is not None and vals["operating_cash_flow"]<0:
        flags.append("Negative operating cash flow.")
        if vals["cash"] is not None and ocf:
            days=(iso(ocf["end"])-iso(ocf["start"])).days+1
            if vals["cash"] < abs(vals["operating_cash_flow"])*180/days:
                flags.append("Historical cash-burn screen: cash below about six months of that burn.")
                critical=True
    required=("cash","assets","liabilities","equity","net_income","revenue","operating_cash_flow")
    complete=all(vals[x] is not None for x in required)
    positive=complete and all(vals[x]>0 for x in ("cash","equity","net_income","revenue","operating_cash_flow")) and vals["assets"]>0 and vals["liabilities"]>=0 and not flags
    # Revenue trend: same filing comparative period, only if equivalent duration.
    growth=None
    rv=metrics["revenue"]
    if rv:
        e=iso(rv["end"]); s=iso(rv["start"]); duration=(e-s).days
        # Look for comparable end date around a year earlier; 52/53-week calendars tolerated.
        from datetime import timedelta
        for days in sorted(range(358,373),key=lambda x:abs(x-365)):
            old_end=e-timedelta(days=days)
            old=facts_for(data,"revenue",periodic,today,end=old_end.isoformat())
            if old and old["value"]>0 and abs((old_end-iso(old["start"])).days-duration)<=7:
                growth=round((rv["value"]/old["value"]-1)*100,2); break
    return metrics, flags, critical, positive, complete, growth

class TextOnly(HTMLParser):
    def __init__(self):
        super().__init__(); self.parts=[]; self.skip=0
    def handle_starttag(self,tag,attrs):
        if tag in ("script","style"): self.skip+=1
    def handle_endtag(self,tag):
        if tag in ("script","style") and self.skip: self.skip-=1
    def handle_data(self,data):
        if not self.skip:self.parts.append(data)

def filing_warnings(text):
    parser=TextOnly(); parser.feed(text)
    flat=" ".join(" ".join(parser.parts).lower().split())
    flags=[]
    if re.search(r"(substantial doubt|material uncertainty).{0,300}going concern|going concern.{0,300}(substantial doubt|material uncertainty)",flat):
        flags.append("Filing contains going-concern uncertainty language; review the original context.")
    if re.search(r"reverse (?:stock |share )?split|share consolidation",flat):
        flags.append("Filing mentions a reverse split or share consolidation; verify dates and adjusted prices.")
    if re.search(r"warrant inducement|nasdaq.{0,120}(?:delisting determination|minimum bid price requirement)",flat):
        flags.append("Filing mentions potentially material financing/listing risk; review context.")
    return flags

FACTS_VERSION="v86-facts-1"
SUBMISSIONS_ZIP="https://www.sec.gov/Archives/edgar/daily-index/bulkdata/submissions.zip"
FACTS_ZIP="https://www.sec.gov/Archives/edgar/daily-index/xbrl/companyfacts.zip"
ARCHIVE_LIMIT=8*1024**3
MEMBER_LIMIT=64*1024**2
# Bound temp disk and wall time, never upload raw SEC archives.
BULK_BUDGET=55*60

def comparable_change(data,name,periodic,today,current):
    if not current: return None
    end=iso(current["end"])
    start=iso(current.get("start"))
    if not end: return None
    for days in sorted(range(358,373),key=lambda x:abs(x-365)):
        prior_end=end-timedelta(days=days)
        old=facts_for(data,name,periodic,today,end=prior_end.isoformat())
        if not old or old["value"]<=0: continue
        old_start=iso(old.get("start"))
        if start and (not old_start or abs((end-start).days-(prior_end-old_start).days)>7): continue
        return round((current["value"]/old["value"]-1)*100,2)
    return None

def financial_checks(metrics,growth,share_change):
    """Checklist, not a validated quality/return forecast. NA is not a zero."""
    def val(name):
        return (metrics.get(name) or {}).get("value")
    def gt(name):
        v=val(name); return v>0 if v is not None else None
    def compare(a,b):
        x,y=val(a),val(b);return x>=y if x is not None and y is not None else None
    checks={"positive_revenue":gt("revenue"),"positive_earnings":gt("net_income"),
            "positive_operating_cash_flow":gt("operating_cash_flow"),
            "positive_free_cash_flow":gt("free_cash_flow"),
            "positive_cash":gt("cash"),"positive_equity":gt("equity"),
            "assets_cover_liabilities":compare("assets","liabilities"),
            "nonnegative_working_capital":compare("current_assets","current_liabilities"),
            "revenue_not_declining":growth>=0 if growth is not None else None,
            "no_year_over_year_share_increase":share_change<=0 if share_change is not None else None}
    available=sum(v is not None for v in checks.values())
    passed=sum(v is True for v in checks.values())
    return {"financial_checks":checks,"financial_score":round(100*passed/available,1) if available else None,
            "financial_check_count":available,"financial_checks_total":len(checks)}

def metadata(docs,cik,today):
    if str(docs.get("cik",cik)).lstrip("0")!=str(cik): raise ValueError("SEC submissions CIK mismatch")
    filings=filing_list(docs,cik,today)
    periodic=max((x for x in filings if x["form"] in PERIODIC and iso(x["report_date"]) and iso(x["report_date"])<=today),
                 key=lambda x:(x["report_date"],x["filed"],x["accession"]),default=None)
    current=next((x for x in filings if x["form"] in CURRENT and (today-iso(x["filed"])).days<=45),None)
    return {"status":"INCOMPLETE","cik":cik,"company":str(docs.get("name",""))[:160],
            "filings":filings[:5],"flags":[],"critical":False,"positive_screen":False,
            "periodic":periodic,"recent_current":current,"sec_url":f"https://www.sec.gov/edgar/browse/?CIK={cik}",
            "checked_date":today.isoformat(),"filing_text_status":"NOT_REVIEWED"}

def apply_facts(evidence,facts,today):
    periodic=evidence.get("periodic")
    if not periodic:return evidence
    if str(facts.get("cik",evidence["cik"])).lstrip("0")!=str(evidence["cik"]):
        raise ValueError("SEC companyfacts CIK mismatch")
    metrics,flags,critical,positive,complete,growth=analyze_facts(facts,periodic,today)
    share_change=comparable_change(facts,"shares",periodic,today,metrics["shares"])
    if share_change is not None and share_change>=20:
        flags.append("Reported shares increased at least 20% year over year; verify issuance, dilution or splits.")
        positive=False
    age=(today-iso(periodic["report_date"])).days
    evidence.update(metrics=metrics,flags=flags,critical=critical,revenue_growth_pct=growth,
                    earnings_growth_pct=comparable_change(facts,"net_income",periodic,today,metrics["net_income"]),
                    ocf_growth_pct=comparable_change(facts,"operating_cash_flow",periodic,today,metrics["operating_cash_flow"]),
                    share_change_pct=share_change,financial_age_days=age,
                    facts_version=FACTS_VERSION,facts_checked_date=today.isoformat(),structured_complete=complete,
                    structured_positive=positive,structured_flags=list(flags))
    evidence.update(financial_checks(metrics,growth,share_change))
    evidence["status"]="FINANCIAL_SCREENED" if complete and 0<=age<=180 else "INCOMPLETE"
    evidence["positive_screen"]=bool(evidence["status"]=="FINANCIAL_SCREENED" and positive)
    return evidence

def screen(client,cik,today):
    docs=client.fetch(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")
    evidence=metadata(docs,cik,today)
    periodic=evidence["periodic"]
    if not periodic:return evidence
    facts=client.fetch(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json")
    apply_facts(evidence,facts,today)
    filings=filing_list(docs,cik,today)
    current=next((x for x in filings if x["form"] in CURRENT and (today-iso(x["filed"])).days<=45),None)
    checked=[]
    warnings_by_accession={}
    for filing in [periodic]+([current] if current else []):
        if not filing.get("document"):continue
        try:
            warnings=filing_warnings(client.fetch(filing["document"],as_json=False))
            warnings_by_accession[filing["accession"]]=warnings
            evidence["flags"]+=warnings
            checked.append(filing["accession"])
        except (BudgetExceeded,SourceDenied):break
        except Exception:continue
    evidence["text_screened_accessions"]=checked
    evidence["text_warnings"]=warnings_by_accession
    evidence["flags"]=list(dict.fromkeys(evidence["flags"]))
    full=len(checked)==(2 if current else 1)
    evidence["filing_text_status"]="REVIEWED" if full else "PARTIAL"
    if evidence["status"]=="FINANCIAL_SCREENED" and full:
        evidence["status"]="SCREENED"
    evidence["positive_screen"]=bool(evidence["positive_screen"] and not evidence["flags"])
    return evidence

def download_archive(client,url,path,deadline):
    if time.monotonic()>=deadline:raise BudgetExceeded()
    req=Request(url,headers={"User-Agent":client.ua,"Accept-Encoding":"identity"})
    # Use the same single-client pacing and stop on access denials.
    time.sleep(max(0,REQUEST_GAP-(time.monotonic()-client.last)))
    client.last=time.monotonic()
    try:
        with urlopen(req,timeout=30) as source, path.open("wb") as out:
            length=source.headers.get("Content-Length")
            length=int(length) if length is not None else None
            space=shutil.disk_usage(path.parent).free-1024**3
            cap=min(ARCHIVE_LIMIT,space)
            if cap<=0 or (length is not None and not 0<length<=cap):
                raise ValueError("SEC archive exceeds temporary disk budget")
            size=0
            while True:
                if time.monotonic()>=deadline:raise BudgetExceeded()
                block=source.read(1024*1024)
                if not block:break
                size+=len(block)
                if size>cap:raise ValueError("SEC archive exceeded bounded size")
                out.write(block)
            if not size or (length is not None and size!=length):raise ValueError("Incomplete SEC archive")
    except HTTPError as exc:
        if exc.code in (403,429): client.denied=True;raise SourceDenied() from exc
        raise

def archive_members(path,ciks,deadline):
    """Read only requested issuers, without extracting any files or trusting archive paths."""
    with zipfile.ZipFile(path) as archive:
        index={}
        for info in archive.infolist():
            m=re.fullmatch(r"CIK(\d{10})\.json",Path(info.filename).name)
            if not m:continue
            cik=int(m.group(1))
            if cik not in ciks:continue
            if cik in index:raise ValueError("Duplicate SEC archive issuer")
            index[cik]=info
        for cik in sorted(ciks):
            if time.monotonic()>=deadline:raise BudgetExceeded()
            info=index.get(cik)
            if not info or not 0<info.file_size<=MEMBER_LIMIT:
                yield cik,None;continue
            try:
                with archive.open(info) as f:
                    raw=f.read(MEMBER_LIMIT+1)
                if len(raw)!=info.file_size:raise ValueError("SEC member truncated")
                data=json.loads(raw)
                yield cik,data if isinstance(data,dict) else None
            except (ValueError,RuntimeError,zipfile.BadZipFile,OSError):
                yield cik,None

def reuse_facts(ev,old,today):
    """Reuse only full, same-accession structured facts. Recheck age and do not reuse text conclusions."""
    p=ev.get("periodic") or {}
    old_checked=iso(old.get("facts_checked_date"))
    if not (old_checked and 0<=(today-old_checked).days<=7 and p.get("accession") and old.get("cik")==ev["cik"] and old.get("facts_version")==FACTS_VERSION
            and old.get("structured_complete") and old.get("periodic")==p and isinstance(old.get("metrics"),dict)):
        return False
    for key in ("metrics","revenue_growth_pct","earnings_growth_pct","ocf_growth_pct","share_change_pct",
                "financial_checks","financial_score","financial_check_count","financial_checks_total",
                "facts_version","facts_checked_date","structured_complete","structured_positive","structured_flags","critical"):
        ev[key]=old.get(key)
    ev["flags"]=list(old.get("structured_flags") or [])
    age=(today-iso(p["report_date"])).days
    ev["financial_age_days"]=age
    ev["status"]="FINANCIAL_SCREENED" if 0<=age<=180 else "INCOMPLETE"
    ev["positive_screen"]=bool(ev["status"]=="FINANCIAL_SCREENED" and ev["structured_positive"] and not ev["flags"])
    return True

def retain_filing_warnings(evidence,old):
    """Do not forget a known warning simply because today's text budget did not select the issuer."""
    if old.get("cik")!=evidence.get("cik"):return
    current={f["accession"] for f in [evidence.get("periodic"),evidence.get("recent_current")] if f}
    previous=old.get("text_warnings") or {}
    known={k:v for k,v in previous.items() if k in current and v}
    if not known:return
    combined=dict(evidence.get("text_warnings") or {})
    for k,v in known.items():
        if k not in combined:combined[k]=v
    evidence["text_warnings"]=combined
    evidence["flags"]=list(dict.fromkeys(evidence.get("flags",[])+[w for v in combined.values() for w in v]))
    if evidence["flags"]:evidence["positive_screen"]=False

def enrich(symbols,previous=None,review_candidates=None):
    """Attempt all tickers, using nightly archives and bounded individual text review."""
    today=datetime.now(timezone.utc).date()
    previous=previous or {}
    context={"sec_status":"NOT_CONFIGURED","sec_configured":configured(),"sec_attempted":0,
             "sec_universe":len(symbols),"sec_mapped":0,"sec_screened":0,"sec_text_reviewed":0,
             "shortlist_count":0,"sec_checked_date":today.isoformat(),"sec_reused":0}
    if not context["sec_configured"]:return {},context
    client=SECClient(os.environ["SEC_RESEARCH_CONTACT"].strip(),budget=BULK_BUDGET)
    deadline=client.deadline
    result={}
    def missing(status):return {"status":status,"flags":[],"filings":[],"positive_screen":False}
    try:
        mapping=client.ticker_map()
        mapped={s:mapping.get(s.upper().replace(".","-")) for s in symbols}
        by_cik={}
        for s,cik in mapped.items():
            if cik:by_cik.setdefault(cik,[]).append(s)
            else:result[s]=missing("UNMATCHED")
        context["sec_mapped"]=sum(len(v) for v in by_cik.values())
        context["sec_attempted"]=len(symbols)
        issuer={}
        try:
            with tempfile.TemporaryDirectory(prefix="darvas-sec-") as tmp:
                path=Path(tmp)/"submissions.zip"
                print("Downloading SEC nightly submissions archive",flush=True)
                download_archive(client,SUBMISSIONS_ZIP,path,deadline)
                for cik,docs in archive_members(path,set(by_cik),deadline):
                    if docs is None:continue
                    try:issuer[cik]=metadata(docs,cik,today)
                    except (ValueError,TypeError,KeyError):continue
                path.unlink()
                pending=set()
                for cik,ev in issuer.items():
                    if not ev.get("periodic"):continue
                    old=next((previous[s] for s in by_cik[cik] if s in previous),{})
                    oldp=old.get("periodic") or {}
                    if old.get("cik")==cik and oldp.get("filed","")>ev["periodic"].get("filed",""):
                        # Nightly archive may temporarily lag a known newer live filing.
                        ev["status"]="ARCHIVE_LAG"
                        continue
                    if reuse_facts(ev,old,today):
                        context["sec_reused"]+=len(by_cik[cik])
                    else:pending.add(cik)
                if pending:
                    path=Path(tmp)/"companyfacts.zip"
                    print(f"Downloading SEC companyfacts archive for {len(pending)} new/incomplete issuers",flush=True)
                    download_archive(client,FACTS_ZIP,path,deadline)
                    for i,(cik,facts) in enumerate(archive_members(path,pending,deadline),1):
                        if facts is not None:
                            try:apply_facts(issuer[cik],facts,today)
                            except (ValueError,TypeError,KeyError,OverflowError):pass
                        if i%500==0:print(f"SEC facts processed {i}/{len(pending)} issuers",flush=True)
                context["sec_status"]="COMPLETED"
        except Exception as exc:
            # Partial results are usable only when the individual issuer has complete facts.
            print("SEC bulk fetch/processing incomplete:",type(exc).__name__,flush=True)
            context["sec_status"]="PARTIAL"
        for cik,tickers in by_cik.items():
            ev=issuer.get(cik,missing("UNAVAILABLE"))
            for s in tickers:
                result[s]=dict(ev)
                retain_filing_warnings(result[s],previous.get(s,{}))
        # Select among all positive structured candidates, not arbitrary technical winners.
        candidates=list(review_candidates(result))[:50] if review_candidates else []
        context["shortlist_count"]=len(candidates)
        if candidates and not client.denied:
            deep=SECClient(os.environ["SEC_RESEARCH_CONTACT"].strip(),budget=BUDGET_SECONDS)
            deep.last=client.last
            reviewed={}
            for s in candidates:
                cik=mapped.get(s)
                if not cik or deep.denied or time.monotonic()+1>=deep.deadline:break
                if cik in reviewed:continue
                try:
                    ev=screen(deep,cik,today)
                    reviewed[cik]=ev
                    # Live evidence, including negative/newer/incomplete filings, takes precedence.
                    for ticker in by_cik[cik]:
                        before=result[ticker]
                        result[ticker]=dict(ev)
                        retain_filing_warnings(result[ticker],before)
                except (BudgetExceeded,SourceDenied):break
                except Exception:continue
        context["sec_text_reviewed"]=sum(e.get("filing_text_status")=="REVIEWED" for e in result.values())
    except Exception as exc:
        print("SEC source unavailable:",type(exc).__name__,flush=True)
        context["sec_status"]="SOURCE_UNAVAILABLE"
    context["sec_screened"]=sum(e.get("status") in ("SCREENED","FINANCIAL_SCREENED") for e in result.values())
    context["sec_unmatched"]=sum(e.get("status")=="UNMATCHED" for e in result.values())
    return result,context
