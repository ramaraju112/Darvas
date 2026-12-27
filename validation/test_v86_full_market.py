import os,sys,json,tempfile,zipfile,unittest,copy
from datetime import datetime,timezone,timedelta
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"v7_4"))
import sec_research as sec
import opportunity_radar as radar
import market_scan_report as report
from test_opportunity_radar import row

def make_fixture(cik,today):
    end=today-timedelta(days=45); start=end-timedelta(days=90)
    p={"form":"10-Q","accession":f"{cik:010d}-26-000001","report_date":end.isoformat(),"filed":(end+timedelta(days=20)).isoformat()}
    docs={"cik":cik,"name":f"Test {cik}","filings":{"recent":{"form":[p["form"]],"accessionNumber":[p["accession"]],
           "filingDate":[p["filed"]],"reportDate":[p["report_date"]],"primaryDocument":["q.htm"]}}}
    facts={"cik":cik,"facts":{"us-gaap":{}}}
    for key,value in dict(cash=100,assets=300,liabilities=100,equity=200,current_assets=110,current_liabilities=70,
                          net_income=25,revenue=200,operating_cash_flow=30,capex=5,shares=100).items():
        fact={"val":value,"accn":p["accession"],"form":p["form"],"filed":p["filed"],"end":p["report_date"]}
        if key in ("net_income","revenue","operating_cash_flow","capex"):fact["start"]=start.isoformat()
        facts["facts"]["us-gaap"][sec.TAGS[key][0]]={"units":{"shares" if key=="shares" else "USD":[fact]}}
    return docs,facts

class V86Tests(unittest.TestCase):
    def test_revised_thresholds(self):
        x=row();e={"status":"SCREENED","positive_screen":True}
        x["classic"]["score"]=52;x["recovery"]["score"]=0
        self.assertEqual(radar.combine(x,e)["tier"],"DEVELOPING")
        for score,tier in [(64.9,"DEVELOPING"),(65,"ATTRACTIVE"),(74.9,"ATTRACTIVE"),(75,"MUST_CHECK")]:
            x["classic"]["score"]=score
            self.assertEqual(radar.combine(x,e)["tier"],tier)
        x["radar_metrics"]["rvol20"]=48.45
        self.assertEqual(radar.combine(x,e)["tier"],"DEVELOPING")
    def test_financial_pass_not_dark_without_text(self):
        x=row();e={"status":"FINANCIAL_SCREENED","positive_screen":True}
        self.assertEqual(radar.combine(x,e)["tier"],"ATTRACTIVE")
        self.assertEqual(radar.combine(x,{"status":"SCREENED","positive_screen":True})["tier"],"MUST_CHECK")
    def test_score_stage_from_same_engine(self):
        x=row(tier="BREAKOUT_UNCONFIRMED",recovery="RECOVERY_WATCH")
        x["recovery"]["score"]=40;x["classic"]["score"]=90
        self.assertEqual(radar.combine(x,{"status":"SCREENED","positive_screen":True})["tier"],"DEVELOPING")
    def test_entire_universe_bulk_and_reuse(self):
        today=datetime.now(timezone.utc).date()
        n=65;syms=[f"T{i}" for i in range(1,n+1)]+["MISSING"]
        fixtures={i:make_fixture(i,today) for i in range(1,n+1)}
        downloads=[]
        def download(client,url,path,deadline):
            downloads.append(url)
            with zipfile.ZipFile(path,"w") as z:
                for i,(docs,facts) in fixtures.items():
                    z.writestr(f"CIK{i:010d}.json",json.dumps(docs if url==sec.SUBMISSIONS_ZIP else facts))
        with patch.dict(os.environ,{"SEC_RESEARCH_CONTACT":"test@example.com"}),patch.object(sec.SECClient,"ticker_map",return_value={f"T{i}":i for i in fixtures}),patch.object(sec,"download_archive",side_effect=download):
            evidence,ctx=sec.enrich(syms)
            self.assertEqual(ctx["sec_attempted"],66)
            self.assertEqual(ctx["sec_screened"],65)
            self.assertEqual(evidence["MISSING"]["status"],"UNMATCHED")
            self.assertEqual(evidence["T65"]["metrics"]["free_cash_flow"]["value"],25)
            self.assertTrue(evidence["T65"]["positive_screen"])
            self.assertIsNone(evidence["T65"]["share_change_pct"])
            self.assertEqual(downloads,[sec.SUBMISSIONS_ZIP,sec.FACTS_ZIP])
            downloads.clear()
            second,ctx=sec.enrich(syms,evidence)
            self.assertEqual(ctx["sec_reused"],65)
            self.assertEqual(downloads,[sec.SUBMISSIONS_ZIP])
            self.assertEqual(second["T65"]["status"],"FINANCIAL_SCREENED")
            # New accession cannot reuse old facts.
            docs,facts=fixtures[65]
            new="0000000065-26-000002"
            docs["filings"]["recent"]["accessionNumber"]=[new]
            for tag in facts["facts"]["us-gaap"].values():
                for seq in tag["units"].values():seq[0]["accn"]=new
            downloads.clear()
            third,ctx=sec.enrich(syms,second)
            self.assertEqual(ctx["sec_reused"],64)
            self.assertEqual(downloads,[sec.SUBMISSIONS_ZIP,sec.FACTS_ZIP])
            self.assertEqual(third["T65"]["periodic"]["accession"],new)
    def test_bulk_failure_no_cached_green(self):
        with patch.dict(os.environ,{"SEC_RESEARCH_CONTACT":"test@example.com"}),patch.object(sec.SECClient,"ticker_map",return_value={"GOOD":1}),patch.object(sec,"download_archive",side_effect=sec.SourceDenied):
            ev,ctx=sec.enrich(["GOOD"],{"GOOD":{"status":"SCREENED","positive_screen":True}})
            self.assertEqual(ctx["sec_status"],"PARTIAL")
            self.assertNotIn(ev["GOOD"]["status"],("SCREENED","FINANCIAL_SCREENED"))
            self.assertEqual(radar.combine(row(),ev["GOOD"])["tier"],"DEVELOPING")
    def test_filing_warning_persistence(self):
        today=datetime.now(timezone.utc).date()
        docs,facts=make_fixture(1,today)
        old=sec.apply_facts(sec.metadata(docs,1,today),facts,today)
        old["text_warnings"]={old["periodic"]["accession"]:["Going concern language"]}
        new=sec.metadata(docs,1,today)
        self.assertTrue(sec.reuse_facts(new,old,today))
        sec.retain_filing_warnings(new,old)
        self.assertFalse(new["positive_screen"])
        self.assertIn("Going concern language",new["flags"])
    def test_attach_all_not_shortlist(self):
        rows=[row(f"A{i}") for i in range(83)]
        r={"results":rows}
        def enrich(symbols,old,select):
            self.assertEqual(len(symbols),83)
            e={s:{"status":"FINANCIAL_SCREENED","positive_screen":True} for s in symbols}
            self.assertEqual(len(select(e)),50)
            return e,{"sec_status":"COMPLETED"}
        with patch.object(sec,"enrich",side_effect=enrich):
            report.attach_radar(r)
        self.assertEqual(r["radar_context"]["sec_screened"],83)
        self.assertTrue(all(x["radar"]["tier"]=="ATTRACTIVE" for x in rows))
    def test_same_day_new_snapshot_reuses_financial_coverage(self):
        d=datetime.now(timezone.utc).date().isoformat()
        old={"results":[row("GOOD")],"radar_version":radar.VERSION,
             "radar_context":{"sec_status":"COMPLETED","sec_checked_date":d}}
        old["results"][0]["radar"]=radar.combine(old["results"][0],{"status":"FINANCIAL_SCREENED","positive_screen":True})
        refreshed={"results":[row("GOOD")]}
        with patch.object(sec,"configured",return_value=True),patch.object(sec,"enrich",side_effect=AssertionError("duplicate download")):
            report.attach_radar(refreshed,old)
        self.assertTrue(refreshed["radar_context"]["reused_same_day"])
        self.assertEqual(refreshed["results"][0]["radar"]["tier"],"ATTRACTIVE")
    def test_latest_periodic_not_older_amendment(self):
        today=datetime.now(timezone.utc).date(); docs,_=make_fixture(1,today)
        recent=docs["filings"]["recent"]
        for key,value in {"form":"10-K/A","accessionNumber":"0000000001-26-000002","filingDate":today.isoformat(),"reportDate":(today-timedelta(days=300)).isoformat(),"primaryDocument":"amend.htm"}.items():
            recent[key].insert(0,value)
        self.assertEqual(sec.metadata(docs,1,today)["periodic"]["form"],"10-Q")

if __name__=="__main__":unittest.main()
