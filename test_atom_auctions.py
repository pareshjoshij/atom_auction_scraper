import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
import json
import atom_auctions as a

NOW=datetime(2026,12,27,15,30,tzinfo=timezone.utc)

def raw(aid=1,status="Active",**overrides):
    r=dict(domain_auction_id=aid, domain_name="Test.com", a_status=status,
           a_reserve_status="No Reserve", a_bids_count=12, a_bid_price=20,
           tld_taken_count=55, domain_age_years=12, domain_score=8.5,
           a_end_date=int((NOW+timedelta(hours=3)).timestamp()))
    r.update(overrides)
    return r

def page(rows,n=1,pages=1,total=None,sort="ad_ending_asc"):
    data=dict(domains=rows,page=n,totalPages=pages,nbHits=len(rows) if total is None else total,sortBy=sort)
    return "<script>window.MARKETPLACE_ES_DATA = {\n"+",\n".join(k+": "+json.dumps(v) for k,v in data.items())+"\n};</script>"

class TestAtom(unittest.TestCase):
    def test_priority(self):
        r=a.normalize(raw(),NOW,"ending")
        self.assertEqual(r["priority"],"P1 HIGH PRIORITY")
        self.assertEqual(r["hours_to_end"],"3.0")
        self.assertEqual(a.normalize(raw(a_reserve_status="Reserve Not Met"),NOW,"ending")["priority"],"P3 REVIEW")
        r=a.normalize(raw(a_end_date=int((NOW+timedelta(hours=30)).timestamp())),NOW,"ending")
        self.assertEqual(r["priority"],"OUTSIDE_WINDOW")
    def test_outcomes(self):
        self.assertEqual(a.normalize(raw(status="Purchased"),NOW,"closed")["outcome"],"PURCHASED")
        self.assertEqual(a.normalize(raw(status="Ended",a_reserve_status="No Reserve"),NOW,"closed")["outcome"],"ENDED_UNCONFIRMED")
        self.assertEqual(a.normalize(raw(status="Ended",a_reserve_status="Reserve Not Met"),NOW,"closed")["outcome"],"ENDED_RESERVE_NOT_MET")
    def test_page_and_pagination(self):
        pages=[page([raw(1)],1,2,2),page([raw(2)],2,2,2)]
        with patch.object(a.time,"sleep"):
            result=a.collect_pages("ending",lambda url: pages[int(url.split("?",1)[0].rsplit("/",1)[1])-1] if "/page/" in url else pages[0])
        self.assertEqual(len(result),2)
        with self.assertRaises(ValueError):
            a.collect_pages("ending",lambda url:page([raw()],sort="incorrect"))
        with self.assertRaises(ValueError):
            a.extract_page("<html>Cloudflare challenge</html>")
        with self.assertRaises(ValueError):
            a.collect_pages("closed",lambda url:page([raw(1),raw(1)],total=2))
    def test_history_and_report(self):
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp)
            for t,b in [(NOW,12),(NOW+timedelta(minutes=1),14)]:
                row=a.normalize(raw(a_bids_count=b),t,"ending")
                a.archived(p,"ending",[row],t)
            saved=a.read_csv(p/"auction_history.csv")
            self.assertEqual(len(saved),1)
            self.assertEqual(saved[0]["bids"],"14")
            self.assertEqual(saved[0]["first_seen_utc"],a.iso(NOW))
            self.assertEqual(len(list((p/"snapshots").rglob("*.csv"))),2)
            subject,plain,body=a.report(saved,"ending","2026-12-27")
            self.assertIn("1 high priority",subject)
            self.assertIn("Test.com",body)
    def test_distinct_relisting(self):
        rows=[a.normalize(raw(1),NOW,"ending"),a.normalize(raw(2),NOW,"ending")]
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp)
            a.archived(p,"ending",rows,NOW)
            self.assertEqual(len(a.read_csv(p/"auction_history.csv")),2)

class TestV2(unittest.TestCase):
    def test_closed_pages_over_50(self):
        first=[raw(i,status="Ended") for i in range(1,101)]
        second=[raw(i,status="Ended") for i in range(101,151)]
        pages=[page(first,1,2,150),page(second,2,2,150)]
        with patch.object(a.time,"sleep"):
            result=a.collect_pages("closed",lambda url: pages[1] if "/page/2" in url else pages[0])
        self.assertEqual(len(result),150)

    def test_closed_archive_survives_feed_eviction(self):
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp)
            now=datetime(2026,12,27,0,30,tzinfo=timezone.utc)
            end=int((now-timedelta(hours=4)).timestamp())
            rows=[a.normalize(raw(i,status="Purchased",a_end_date=end),now,"closed") for i in range(1,51)]
            a.archived(p,"closed",rows,now)
            later=now+timedelta(minutes=1)
            rows2=[a.normalize(raw(i,status="Purchased",a_end_date=end),later,"closed") for i in range(51,101)]
            a.archived(p,"closed",rows2,later)
            hist=a.read_csv(p/"closed_history.csv")
            self.assertEqual(len(hist),100)
            self.assertEqual(len(a.read_csv(p/"closed_latest.csv")),50)
            subject,_,body=a.report(hist,"closed","2026-12-27",visible_ids={r["auction_id"] for r in rows2})
            self.assertIn("100 purchased / 100 closed",subject)
            self.assertNotIn("CSV attached",body)

    def test_email_html_only_repeat_manual(self):
        from unittest.mock import MagicMock
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp)
            a.archived(p,"ending",[a.normalize(raw(),NOW,"ending")],NOW)
            config=dict(username="sender@example.com",recipient="recipient@example.com",host="smtp.example.com",port=465)
            with patch.object(a,"mail_config",return_value=(config,"sample")),patch.object(a.smtplib,"SMTP_SSL") as smtp:
                server=smtp.return_value.__enter__.return_value
                server.send_message.return_value={}
                a.deliver(p,"ending","2026-12-27",run_id="1001")
                a.deliver(p,"ending","2026-12-27",run_id="1001")
                a.deliver(p,"ending","2026-12-27",run_id="1002")
                self.assertEqual(server.send_message.call_count,2)
                message=server.send_message.call_args.args[0]
                self.assertEqual(message.get_content_type(),"text/html")
                self.assertEqual(list(message.iter_attachments()),[])
            self.assertEqual(len(a.read_csv(p/"mail_receipts.csv")),2)

if __name__=="__main__":
    unittest.main()
