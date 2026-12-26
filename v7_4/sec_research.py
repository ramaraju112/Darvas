"""Bounded free SEC public-data screening, not comprehensive fundamental research.
Only called from GitHub background job; never sends portfolio or user data.
"""
from datetime import date, datetime, timezone
from html.parser import HTMLParser
import json
import math
import os
import re
import time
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
        for taxonomy in ("us-gaap","ifrs-full"):
            series=root.get(taxonomy,{}).get(tag,{}).get("units",{}).get("USD",[])
            for x in series:
                if x.get("accn")!=periodic["accession"] or x.get("end")!=end or x.get("form") not in PERIODIC:
                    continue
                filed=iso(x.get("filed"))
                if not filed or filed>today: continue
                value=x.get("val")
                if not isinstance(value,(int,float)) or isinstance(value,bool) or not math.isfinite(value): continue
                flow=name in ("net_income","revenue","operating_cash_flow")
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

def screen(client,cik,today):
    docs=client.fetch(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")
    filings=filing_list(docs,cik,today)
    periodic=next((x for x in filings if x["form"] in PERIODIC and iso(x["report_date"])),None)
    evidence={"status":"INCOMPLETE","cik":cik,"company":str(docs.get("name",""))[:160],
              "filings":filings[:5],"flags":[],"critical":False,"positive_screen":False,
              "sec_url":f"https://www.sec.gov/edgar/browse/?CIK={cik}","checked_date":today.isoformat()}
    if not periodic:
        return evidence
    evidence["periodic"]=periodic
    facts=client.fetch(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json")
    metrics,flags,critical,positive,complete,growth=analyze_facts(facts,periodic,today)
    evidence.update(metrics=metrics,flags=flags,critical=critical,revenue_growth_pct=growth)
    age=(today-iso(periodic["report_date"])).days
    evidence["financial_age_days"]=age
    # Only the latest periodic filing and latest recent current report are text screened.
    current=next((x for x in filings if x["form"] in CURRENT and (today-iso(x["filed"])).days<=45),None)
    checked=[]
    for filing in [periodic]+([current] if current else []):
        if not filing.get("document"): continue
        try:
            warnings=filing_warnings(client.fetch(filing["document"],as_json=False))
            evidence["flags"]+=warnings
            checked.append(filing["accession"])
        except (BudgetExceeded,SourceDenied):
            # Preserve already retrieved facts and fail closed; caller stops or budgets next request.
            break
        except Exception:
            continue
    evidence["text_screened_accessions"]=checked
    evidence["flags"]=list(dict.fromkeys(evidence["flags"]))
    evidence["status"]="SCREENED" if complete and 0<=age<=180 and len(checked)==(2 if current else 1) else "INCOMPLETE"
    # Green requires a positive structured screen AND fresh evidence AND no wording flags.
    evidence["positive_screen"]=bool(evidence["status"]=="SCREENED" and positive and not evidence["flags"])
    return evidence

def enrich(symbols):
    today=datetime.now(timezone.utc).date()
    result={}
    if not configured():
        return result, {"sec_status":"NOT_CONFIGURED","sec_configured":False,"sec_attempted":0,"shortlist_count":len(symbols)}
    client=SECClient(os.environ["SEC_RESEARCH_CONTACT"].strip())
    try:
        mapping=client.ticker_map()
    except Exception:
        return result, {"sec_status":"SOURCE_UNAVAILABLE","sec_configured":True,"sec_attempted":0,"shortlist_count":len(symbols)}
    attempted=0
    stop_reason=None
    for symbol in symbols:
        if client.denied:
            stop_reason="SOURCE_UNAVAILABLE"; break
        if time.monotonic()+1>=client.deadline:
            stop_reason="BUDGET_REACHED"; break
        cik=mapping.get(symbol.upper().replace(".","-"))
        if not cik:
            result[symbol]={"status":"UNMATCHED","flags":[],"filings":[]}
            continue
        attempted+=1
        try:
            result[symbol]=screen(client,cik,today)
        except BudgetExceeded:
            stop_reason="BUDGET_REACHED";break
        except SourceDenied:
            stop_reason="SOURCE_UNAVAILABLE";break
        except Exception:
            result[symbol]={"status":"UNAVAILABLE","flags":[],"filings":[],
                            "sec_url":f"https://www.sec.gov/edgar/browse/?CIK={cik}"}
    if client.denied: stop_reason="SOURCE_UNAVAILABLE"
    elif time.monotonic()>=client.deadline and stop_reason is None: stop_reason="BUDGET_REACHED"
    return result, {"sec_status":stop_reason or "COMPLETED","sec_configured":True,
                    "sec_attempted":attempted,"shortlist_count":len(symbols),
                    "sec_screened":sum(x.get("status")=="SCREENED" for x in result.values()),
                    "sec_checked_date":today.isoformat()}
