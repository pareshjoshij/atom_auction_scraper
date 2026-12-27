"""Atom auction collector. Public listing data only; CSV archive and email reports."""
import argparse
import base64
import csv
import html
import json
import os
import re
import smtplib
import ssl
import sys
import tempfile
import time
from collections import Counter
from datetime import date, datetime, time as clock_time, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

BASE = "https://www.atom.com"
CLOSED = BASE + "/domain-auctions/recently-closed"
ENDING = BASE + "/domain-auction/sort/ad_ending_asc"
IST = ZoneInfo("Asia/Kolkata")
UTC = timezone.utc
# Source auction fields; omit account-specific watch/follow and participation labels.
SOURCE_FIELDS = """objectID id domain_name status domain_score tld_taken_count
domain_age_years selling_price a_ai_price a_bid_price a_bids_count a_status a_end_date
a_reserve_status a_auction_type public_auction domain_auction_id a_bidders
a_bids_recent a_last_bid_at auction_offer_price a_can_buy_now a_instant_delivery
a_last_chance a_source a_event a_type a_start_date a_reserve_price tld
domain_age categories listing_type ai_price domain_score_num tld_count
auction_id reserve_status wholesale_price discount_price
a_domain a_value_score appraisal_wholesale_multiple atom_reg base_name
bin_wholesale_multiple discount_on_cloud_broker domain_on_leasing
fast_transfer_eligible has_bundle_deal installments_count is_logo is_sp length
make_offer min_downpayment monthly_price monthly_rental_price parts_of_speech
power_word primary_category primary_classification sale_type tone triggers
type_of_name visual_image boosted_rank dictionary_ranking keyword_scores_v2
lower_base_name new_emotions ranking_priority showcase_ai_rank showcase_bot_rank
showcase_co_rank showcase_gg_rank showcase_io_rank showcase_now_rank
showcase_oneword_rank showcase_org_rank showcase_rank showcase_si_rank
showcase_xyz_rank""".split()
FRONT = """auction_id domain extension outcome auction_status reserve_status
bid_price_usd bids bidders recent_bids tlds_taken age_years atom_score ai_value_usd
retail_price_usd ends_at_utc ends_at_ist last_bid_at_utc last_bid_at_ist
hours_to_end priority priority_score priority_reasons auction_url
captured_at_utc captured_at_ist source first_seen_utc last_seen_utc""".split()
CSV_FIELDS = FRONT + ["source_" + k for k in SOURCE_FIELDS]
MAX_PAGES = int(os.getenv("ATOM_MAX_PAGES", "0"))  # 0 = all advertised pages
DELAY = float(os.getenv("ATOM_REQUEST_DELAY", "1.5"))
WINDOW_HOURS = float(os.getenv("ATOM_ENDING_HOURS", "24"))


def fetch(url):
    """No session replay, browser cookies, or challenge bypass."""
    for attempt in range(3):
        try:
            req = Request(url, headers={
                "User-Agent": "AtomAuctionResearch/1.0",
                "Accept": "text/html,application/json",
                **({"X-Requested-With": "XMLHttpRequest", "Referer": CLOSED if url.startswith(CLOSED) else BASE + "/domain-auction"} if "send_data=true" in url else {}),
            })
            with urlopen(req, timeout=45) as res:
                if urlsplit(res.geturl()).hostname not in ("www.atom.com", "atom.com"):
                    raise ValueError("Unexpected redirect outside Atom")
                return res.read().decode("utf-8", errors="strict")
        except HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise RuntimeError(f"Atom returned HTTP {exc.code}. Check permitted access.") from exc
            retry = exc.headers.get("Retry-After", "")
            if retry.isdigit():
                if int(retry) > 120:
                    raise RuntimeError("Atom requested a long retry delay; stop this run.") from exc
                wait = max(int(retry), 10 * (attempt + 1))
            else:
                wait = 15 * (attempt + 1)
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
            wait = 10 * (attempt + 1)
        print(f"Temporary network error; retrying in {wait}s", flush=True)
        time.sleep(wait)
    raise RuntimeError("Fetch failed")


def extract_page(body):
    """Read embedded public marketplace records; also support its JSON response."""
    if body.lstrip().startswith("{"):
        data = json.loads(body)
        if data.get("success") is False or data.get("redirect") or data.get("searchDegraded") is True:
            raise ValueError("Atom returned an error or redirect")
    else:
        mark = re.search(r"window\.MARKETPLACE_ES_DATA\s*=\s*\{", body)
        if not mark:
            raise ValueError("No marketplace data found (blocked, changed HTML, or incomplete page)")
        # Stop at the end of this script. Never execute JavaScript.
        script = body[mark.end():].split("</script>", 1)[0]
        data = {}
        for key in ("domains", "nbHits", "hitsPerPage", "page", "totalPages", "sortBy", "pageType"):
            m = re.search(r"(?m)^\s*" + key + r"\s*:\s*", script)
            if m:
                data[key] = json.JSONDecoder().raw_decode(script, m.end())[0]
    if not isinstance(data.get("domains"), list):
        raise ValueError("Missing auction records")
    for key in ("nbHits", "page", "totalPages"):
        if key not in data or not isinstance(data[key], int) or data[key] < 0:
            raise ValueError(f"Missing or invalid pagination metadata: {key}")
    if data["page"] < 1 or (data["nbHits"] and data["totalPages"] < 1):
        raise ValueError("Inconsistent pagination")
    if not data["domains"] and data["nbHits"]:
        raise ValueError("Empty auction list despite nonzero total")
    if data["nbHits"] == 0 and data["domains"]:
        raise ValueError("Records present despite zero total")
    return data


def number(x):
    try:
        n = float(x)
        return n if n >= 0 and n < float("inf") else None
    except (ValueError, TypeError):
        return None


def pick(row, *keys):
    for key in keys:
        if row.get(key) not in (None, ""):
            return row[key]
    return ""


def stamp(value):
    if value in (None, "", 0, "0"):
        return None
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            return datetime.fromtimestamp(float(value), UTC)
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t.astimezone(UTC) if t.tzinfo else None
    except (ValueError, OverflowError, OSError):
        return None


def iso(t, tz=UTC):
    return t.astimezone(tz).isoformat(timespec="seconds") if t else ""


def outcome(status, reserve, bids):
    s = status.casefold()
    if s == "purchased":
        return "PURCHASED"
    if s == "ended":
        if reserve.casefold() == "reserve not met":
            return "ENDED_RESERVE_NOT_MET"
        if bids == 0:
            return "ENDED_NO_BIDS"
        return "ENDED_UNCONFIRMED"
    if s == "upcoming":
        return "UPCOMING"
    if s == "active":
        return "ACTIVE"
    return "OTHER"


def priority(bids, reserve, tlds, age, atom_score, hours):
    b, t, a, score = (number(v) or 0 for v in (bids, tlds, age, atom_score))
    r = str(reserve).casefold()
    eligible = r in ("no reserve", "reserve met")
    points = (35 if b >= 10 else 22 if b >= 5 else 10 if b >= 1 else 0)
    points += 25 if r == "no reserve" else 20 if r == "reserve met" else 0
    points += 20 if t >= 50 else 15 if t >= 30 else 7 if t >= 10 else 0
    points += 15 if a >= 15 else 10 if a >= 10 else 5 if a >= 5 else 0
    points += 5 if score >= 8 else 0
    reasons = []
    if b >= 10: reasons.append("10+ bids")
    elif b >= 5: reasons.append("5+ bids")
    if eligible: reasons.append(reserve)
    if t >= 30: reasons.append(f"{t:g} TLDs")
    if a >= 10: reasons.append(f"{a:g} years old")
    if score >= 8: reasons.append(f"Atom score {score:g}")
    if hours is None or hours < 0 or hours > WINDOW_HOURS:
        tag = "OUTSIDE_WINDOW"
    elif b >= 10 and eligible and (t >= 30 or a >= 10):
        tag = "P1 HIGH PRIORITY"
    elif points >= 45 and eligible:
        tag = "P2 WATCH"
    else:
        tag = "P3 REVIEW"
    if r == "reserve not met": reasons.append("Reserve not met")
    if not r: reasons.append("Reserve unknown")
    return tag, points, "; ".join(reasons)


def scalar(x):
    if x is None: return ""
    if isinstance(x, bool): return "true" if x else "false"
    if isinstance(x, list): return "; ".join(str(v) for v in x if isinstance(v, (str, int, float)))
    if isinstance(x, dict): return "; ".join(f"{k}={scalar(v)}" for k,v in x.items())
    return str(x)


def normalize(raw, now, source):
    if not isinstance(raw, dict):
        raise ValueError("Invalid auction record")
    aid = str(pick(raw, "domain_auction_id", "auction_id"))
    domain = str(raw.get("domain_name", "")).strip()
    status = str(raw.get("a_status", "")).strip()
    if not aid.isdigit() or not re.fullmatch(r"[A-Za-z0-9.-]+\.[A-Za-z0-9-]+", domain) or not status:
        raise ValueError("Invalid or missing auction ID, domain name, or status")
    reserve = str(pick(raw, "a_reserve_status", "reserve_status"))
    end, last = stamp(raw.get("a_end_date")), stamp(raw.get("a_last_bid_at"))
    if status.casefold() == "active" and end is None:
        raise ValueError(f"Missing end time for active auction {domain}")
    hours = round((end - now).total_seconds()/3600, 3) if end else None
    bids = number(raw.get("a_bids_count"))
    tlds, age, score = pick(raw, "tld_taken_count", "tld_count"), raw.get("domain_age_years"), pick(raw, "domain_score", "domain_score_num")
    tag, points, reasons = priority(bids, reserve, tlds, age, score, hours)
    row = dict(auction_id=aid, domain=domain, extension="."+domain.rsplit(".",1)[1].lower(),
        outcome=outcome(status,reserve,bids), auction_status=status, reserve_status=reserve,
        bid_price_usd=raw.get("a_bid_price"), bids=raw.get("a_bids_count"),
        bidders=raw.get("a_bidders"), recent_bids=raw.get("a_bids_recent"),
        tlds_taken=tlds, age_years=age, atom_score=score,
        ai_value_usd=pick(raw,"a_ai_price","ai_price"), retail_price_usd=raw.get("selling_price"),
        ends_at_utc=iso(end), ends_at_ist=iso(end,IST), last_bid_at_utc=iso(last),
        last_bid_at_ist=iso(last,IST), hours_to_end=hours,
        priority=tag if status.casefold()=="active" else "", priority_score=points if status.casefold()=="active" else "",
        priority_reasons=reasons if status.casefold()=="active" else "", auction_url=BASE+"/domain-auctions/"+quote(domain,safe="."),
        captured_at_utc=iso(now), captured_at_ist=iso(now,IST), source=source,
        first_seen_utc=iso(now), last_seen_utc=iso(now))
    row.update({"source_"+k: raw[k] for k in SOURCE_FIELDS if k in raw})
    return {k: scalar(v) for k,v in row.items()}


class PaginationChanged(ValueError):
    """A changing live result set can require one new sweep."""


def _auction_identity(r):
    aid=str(pick(r,"domain_auction_id","auction_id"))
    domain=str(r.get("domain_name","")).strip().casefold()
    if not aid.isdigit() or not re.fullmatch(r"[A-Za-z0-9.-]+\.[A-Za-z0-9-]+",domain):
        raise ValueError("Invalid or missing auction identity")
    return aid,domain


def _merge_observation(rows, r):
    """Deduplicate by listing ID, accepting normal live bid/status changes."""
    aid,domain=_auction_identity(r)
    if aid in rows:
        if _auction_identity(rows[aid])[1]!=domain:
            raise ValueError(f"Conflicting domain identity for auction ID {aid}")
        # Later observations can have updated bids, reserve status, or other fields.
        rows[aid]={**rows[aid],**r}
        return True
    rows[aid]=r
    return False


def _collect_sweep(mode, getter):
    base = CLOSED if mode == "closed" else ENDING
    rows = {}
    first = None
    page = 1
    raw_count = duplicates = 0
    while True:
        if MAX_PAGES and page > MAX_PAGES:
            raise ValueError("Page limit exceeded; increase ATOM_MAX_PAGES after reviewing size")
        url = base + (f"/page/{page}" if page > 1 else "")
        if mode == "ending" or page > 1:
            url += "?send_data=true"
        data = extract_page(getter(url))
        n=len(data["domains"])
        print(f"Page {page}: {n} records; advertised {data['nbHits']} total", flush=True)
        if data["page"] != page:
            raise ValueError("Atom returned the wrong page; no archive update")
        if mode == "ending" and data.get("sortBy") != "ad_ending_asc":
            raise ValueError("Ending Soon sort not confirmed by Atom response")
        if first is None:
            first = data
        elif (data["nbHits"], data["totalPages"]) != (first["nbHits"], first["totalPages"]):
            raise PaginationChanged("Auction list count changed during pagination")
        per_page=data.get("hitsPerPage")
        if isinstance(per_page,int) and not isinstance(per_page,bool) and per_page>0:
            expected=max(0,min(per_page,data["nbHits"]-(page-1)*per_page))
            if n!=expected:
                raise PaginationChanged(f"Page {page} contains {n} rows; expected {expected}")
        raw_count+=n
        for r in data["domains"]:
            if not isinstance(r, dict):
                raise ValueError("Invalid auction record")
            if mode == "ending" and str(r.get("a_status", "")).casefold() != "active":
                raise ValueError("Ending Soon returned a non-active auction")
            if _merge_observation(rows,r):
                duplicates+=1
                print(f"Duplicate auction ID {_auction_identity(r)[0]} ignored (latest observation retained)", flush=True)
        if page >= data["totalPages"]:
            break
        page += 1
        time.sleep(DELAY)
    if raw_count != first["nbHits"]:
        raise PaginationChanged(f"Expected {first['nbHits']} raw rows; received {raw_count}")
    return rows,dict(advertised_count=first["nbHits"],raw_count=raw_count,
                     duplicate_rows=duplicates,pages=max(1,first["totalPages"]))


def collect_pages(mode, getter=fetch, coverage=None):
    """Retry a validated duplicate/moving snapshot once; never fabricate missing IDs."""
    good=[]
    retry_issue=""
    attempts=0
    for attempt in range(2):
        attempts+=1
        try:
            rows,meta=_collect_sweep(mode,getter)
        except PaginationChanged as exc:
            retry_issue=str(exc)
            print(f"WARNING: {exc}; {'retrying full pagination' if attempt==0 else 'retry exhausted'}.",flush=True)
            if attempt==0:
                time.sleep(DELAY)
                continue
            if not good:
                raise ValueError("No fully validated pagination sweep; archive unchanged") from exc
            break
        # Invalid content, wrong pages and conflicting identities are still fatal.
        good.append((rows,meta))
        if meta["duplicate_rows"]==0:
            break
        if attempt==0:
            print(f"Atom repeated {meta['duplicate_rows']} of {meta['raw_count']} rows. Retrying all pages once to recover missing IDs.",flush=True)
            time.sleep(DELAY)
    if not good:
        raise ValueError("No fully validated pagination sweep; archive unchanged")
    rows,meta=good[-1]
    expected=meta["advertised_count"]
    last_unique=len(rows)
    for old,_ in good[:-1]:
        for aid in set(old)&set(rows):
            if _auction_identity(old[aid])[1]!=_auction_identity(rows[aid])[1]:
                raise ValueError(f"Conflicting domain identity for auction ID {aid}")
    combined=False
    # If the latest sweep is still duplicate-affected and counts are stable,
    # combine distinct IDs observed across both validated sweeps. Newest wins.
    # If a clean sweep exists, use it as the current snapshot instead.
    if meta["duplicate_rows"] and len(good)>1 and good[0][1]["advertised_count"]==expected:
        old,_=good[0]
        merged=dict(old)
        for r in rows.values():
            _merge_observation(merged,r)
        if len(merged)>last_unique:
            rows=merged
            combined=True
    captured=len(rows)
    missing=max(0,expected-captured)
    duplicates_seen=sum(x[1]["duplicate_rows"] for x in good)
    if combined:
        status="COMBINED_SWEEPS"
        note=f"Captured {captured:,} distinct auction IDs across {len(good)} validated sweeps; Atom advertised {expected:,} on the latest sweep. {missing:,} fewer IDs than advertised. Live inventory can move; this combined list is not a single point-in-time snapshot."
    elif missing:
        status="DUPLICATE_SHORTFALL"
        note=f"Atom advertised {expected:,} auction rows; {captured:,} distinct auction IDs were available after deduplication. {missing:,} fewer IDs than advertised. Duplicate rows were not archived twice; unavailable records were not fabricated."
    elif duplicates_seen or retry_issue:
        status="RECOVERED"
        note=f"Recovered a full validated sweep: {captured:,} distinct IDs of {expected:,} advertised after retry."
    else:
        status="COMPLETE"
        note=f"Captured {captured:,} distinct IDs of {expected:,} advertised across all {meta['pages']} available pages."
    if retry_issue and missing:
        note+=" One pagination sweep could not be validated; only validated observations were retained."
    details=dict(meta,unique_count=captured,missing_count=missing,attempts=attempts,
                 validated_sweeps=len(good),duplicate_rows_seen=duplicates_seen,
                 coverage_status=status,coverage_note=note)
    if coverage is not None:
        coverage.update(details)
    print(("WARNING: " if status in ("DUPLICATE_SHORTFALL","COMBINED_SWEEPS") else "")+note,flush=True)
    return list(rows.values())


def read_csv(path):
    if not path.exists(): return []
    with path.open(newline="", encoding="utf-8-sig") as stream:
        return list(csv.DictReader(stream))


def write_csv(path, rows, fields=CSV_FIELDS):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Preserve all historical columns if the schema expands.
    fields = list(dict.fromkeys(list(fields)+[k for r in rows for k in r]))
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="", dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(path)


def snapshot_path(dest, mode, day):
    return dest / "reports" / f"{day}-{mode}.csv"


def archived(dest, mode, rows, now, coverage=None):
    master_path = dest / "auction_history.csv"
    master = {r["auction_id"]:r for r in read_csv(master_path)}
    if len(master) != len(read_csv(master_path)):
        raise ValueError("Duplicate IDs already in history; review manually")
    prior_file = dest / f"{mode}_latest.csv"
    previous = {r["auction_id"] for r in read_csv(prior_file)}
    current = {r["auction_id"] for r in rows}
    if mode == "closed" and previous and not previous.intersection(current):
        print("WARNING: consecutive closed snapshots do not overlap; earlier auctions may have been missed.", flush=True)
    if mode == "closed" and len(rows) >= 50:
        print("NOTE: source may limit recent results. Polling cannot guarantee complete coverage of simultaneous closes.", flush=True)
    for row in rows:
        old = master.get(row["auction_id"], {})
        row["first_seen_utc"] = old.get("first_seen_utc") or row["captured_at_utc"]
        # Reusing auction ID, not domain name, prevents merging relistings.
        master[row["auction_id"]] = {**old, **row}
    day = now.astimezone(IST).date().isoformat()
    if mode == "closed":
        closed_path = dest / "closed_history.csv"
        # Migrate previous v1 closed observations, if present, without losing evicted feed rows.
        saved = read_csv(closed_path)
        if not closed_path.exists():
            old_paths = sorted((dest/"snapshots").glob("*/closed-*.csv"))
            saved = [r for path in old_paths for r in read_csv(path)]
            saved.extend(r for r in master.values() if r.get("source")=="closed")
        closed = {}
        for r in sorted([*saved,*rows],key=lambda r:r.get("captured_at_utc","")):
            key=r["auction_id"]
            old=closed.get(key,{})
            # Archive latest observation, preserving fields absent from later records.
            closed[key]={**old,**r}
        write_csv(closed_path,sorted(closed.values(),key=lambda r:(r.get("ends_at_utc",""),r["auction_id"])))
        # Log every closed poll to show gaps/coverage in reports.
        polls_path=dest/"closed_polls.csv"
        polls=read_csv(polls_path)
        polls.append(dict(captured_at_utc=iso(now),captured_at_ist=iso(now,IST),visible_count=len(rows),
                          overlap_count=len(previous & current),previous_count=len(previous),
                          no_overlap="yes" if previous and not previous.intersection(current) else "no"))
        write_csv(polls_path,polls,["captured_at_utc","captured_at_ist","visible_count","overlap_count","previous_count","no_overlap"])
    if coverage:
        poll_path=dest/"collection_coverage.csv"
        coverage_rows=read_csv(poll_path)
        record=dict(coverage,mode=mode,day=day,captured_at_utc=iso(now),captured_at_ist=iso(now,IST))
        coverage_rows.append(record)
        write_csv(poll_path,coverage_rows,["mode","day","captured_at_utc","captured_at_ist","advertised_count","raw_count","unique_count","missing_count","duplicate_rows","duplicate_rows_seen","pages","attempts","validated_sweeps","coverage_status","coverage_note"])
    # A dated, UTC-timestamped observation file preserves changing bids and statuses.
    stamp_name = now.strftime("%Y%m%dT%H%M%S%fZ")
    write_csv(dest/"snapshots"/day/f"{mode}-{stamp_name}.csv", rows)
    write_csv(master_path, sorted(master.values(), key=lambda r: (r.get("domain","").lower(),r["auction_id"])))
    write_csv(prior_file, rows)
    write_csv(snapshot_path(dest,mode,day), rows)
    print(f"Archived {len(rows)} visible records; {len(master)} unique auction IDs total.", flush=True)


def sort_report(rows, mode):
    if mode == "ending":
        selected = [r for r in rows if r["outcome"]=="ACTIVE" and r["priority"]!="OUTSIDE_WINDOW"]
        return sorted(selected,key=lambda r:(r["priority"],-(number(r["priority_score"]) or 0),float(r["hours_to_end"]),r["domain"].lower()))
    order={"PURCHASED":0,"ENDED_RESERVE_NOT_MET":1,"ENDED_NO_BIDS":2,"ENDED_UNCONFIRMED":3,"UPCOMING":4}
    return sorted(rows,key=lambda r:(order.get(r["outcome"],5),-(number(r["bids"]) or 0),-(number(r["bid_price_usd"]) or 0),r["domain"].lower()))


def report(rows, mode, day, visible_ids=None, polls=None, archive_count=None, coverage=None):
    """HTML-only email. For closed mode, rows come from the cumulative closed archive."""
    report_date=date.fromisoformat(day)
    yesterday=(report_date-timedelta(days=1)).isoformat()
    visible_ids=set(visible_ids or ())
    polls=polls or []
    def esc(v):
        return html.escape(str(v if v not in ("",None) else "—"),quote=True)
    def price(r):
        value=number(r.get("bid_price_usd"))
        return f"${value:,.2f}" if value is not None else "—"
    def closed_day(r):
        end=stamp(r.get("ends_at_utc"))
        return end.astimezone(IST).date().isoformat() if end else ""
    terminal={"PURCHASED","ENDED_RESERVE_NOT_MET","ENDED_NO_BIDS","ENDED_UNCONFIRMED"}
    if mode=="closed":
        cycle_end=datetime.combine(report_date,clock_time(6),IST)
        cycle_start=cycle_end-timedelta(days=1)
        def in_cycle(r):
            end=stamp(r.get("ends_at_utc"))
            return end is not None and cycle_start<=end<cycle_end
        terminal_rows=[r for r in rows if r["outcome"] in terminal]
        ending_before=[r for r in terminal_rows if in_cycle(r)]
        used={r["auction_id"] for r in ending_before}
        # Include the whole previous calendar day and today's later closes as context.
        prior_early=[r for r in terminal_rows if closed_day(r)==yesterday and r["auction_id"] not in used]
        ending_today=[r for r in terminal_rows if closed_day(r)==day and r["auction_id"] not in used]
        used.update(r["auction_id"] for r in prior_early+ending_today)
        other=[r for r in rows if r["auction_id"] in visible_ids and r["auction_id"] not in used]
        selected=ending_before+prior_early+ending_today+other
        purchased=[r for r in ending_before if r["outcome"]=="PURCHASED"]
        amount=sum(number(r.get("bid_price_usd")) or 0 for r in purchased)
        counts=Counter(r["outcome"] for r in ending_before)
        yesterday_total=sum(closed_day(r)==yesterday for r in terminal_rows)
        subject=f"Atom | Daily auction results | {day} IST | {len(purchased)} purchased / {len(ending_before)} closed"
        kpis=[("24h closes",len(ending_before)),("Purchased",len(purchased)),("Purchased bid total",f"${amount:,.2f}"),("Other ended",len(ending_before)-len(purchased))]
        series=[("Previous auction cycle · "+yesterday+" 06:00 to "+day+" 06:00 IST",sort_report(ending_before,"closed")),
                ("Earlier yesterday · 00:00–06:00 IST",sort_report(prior_early,"closed")),
                ("Today · after morning cutoff",sort_report(ending_today,"closed")),
                ("Other listings visible in latest feed",sort_report(other,"closed"))]
        daily=ending_before
        cover=f"The main report covers the completed 06:00-to-06:00 IST auction cycle, including overnight closes. Earlier yesterday and today's later records are shown separately; yesterday's full calendar day had {yesterday_total} archived closes. Based on {len(rows):,} archived recently-closed auction IDs, not just one poll. Purchased is Atom’s stated status; bid totals are not independently verified settlement amounts."
        if polls:
            yesterday_polls=[r for r in polls if r.get("captured_at_ist","")[:10]==yesterday]
            warnings=sum(r.get("no_overlap")=="yes" for r in yesterday_polls)
            cover+=f" Recorded {len(yesterday_polls)} polls yesterday; {warnings} had no overlap with the previous snapshot."
        cover+=" Atom may cap the source feed; a large simultaneous closing batch can exceed its visible history. Missing outcomes are not inferred."
        detail=f"Reserve not met: {counts['ENDED_RESERVE_NOT_MET']} · No bids: {counts['ENDED_NO_BIDS']} · Ended, outcome unconfirmed: {counts['ENDED_UNCONFIRMED']}"
    else:
        selected=sort_report(rows,mode)
        priority_counts=Counter(r["priority"] for r in selected)
        high=priority_counts["P1 HIGH PRIORITY"]
        subject=f"Atom | Ending soon | {day} IST | {high} high priority / {len(selected)} ending"
        kpis=[("Ending in 24h" if WINDOW_HOURS==24 else f"Ending in {WINDOW_HOURS:g}h",len(selected)),("High priority",high),("Watch",priority_counts["P2 WATCH"]),("All active captured",len(rows))]
        series=[(tag,[r for r in selected if r["priority"]==tag]) for tag in ("P1 HIGH PRIORITY","P2 WATCH","P3 REVIEW")]
        daily=selected
        cover=f"Observed active auction records were archived. This email shows captured active listings ending in the next {WINDOW_HOURS:g} hours. P1 = at least 10 bids, No Reserve or Reserve Met, and at least 30 TLDs or 10 years old. Other scores are research heuristics, not verified valuations."
        detail=f"No reserve: {sum(r.get('reserve_status')=='No Reserve' for r in selected)} · Reserve met: {sum(r.get('reserve_status')=='Reserve Met' for r in selected)} · Reserve not met: {sum(r.get('reserve_status')=='Reserve Not Met' for r in selected)}"
    extensions=Counter(r.get("extension","") for r in daily if r.get("extension"))
    top_extensions=" · ".join(f"{k}: {v}" for k,v in extensions.most_common(8)) or "No records for this period"
    top_activity=sorted(daily,key=lambda r:-(number(r.get("bids")) or 0))[:5]
    activity=" · ".join(f"{r['domain']} ({r.get('bids') or '—'} bids)" for r in top_activity) or "No records"
    coverage=coverage or {}
    coverage_note=coverage.get("coverage_note","")
    coverage_status=coverage.get("coverage_status","")
    plain=[subject,detail,"Extensions: "+top_extensions,"Most bids: "+activity,cover]
    if coverage_note: plain.append("Collection coverage: "+coverage_note)
    colors={"PURCHASED":("#dcfce7","#166534"),"ENDED_RESERVE_NOT_MET":("#fee2e2","#991b1b"),
            "ENDED_NO_BIDS":("#f1f5f9","#475569"),"ENDED_UNCONFIRMED":("#fef3c7","#92400e"),"UPCOMING":("#e0e7ff","#3730a3"),
            "P1 HIGH PRIORITY":("#dcfce7","#166534"),"P2 WATCH":("#fef3c7","#92400e"),"P3 REVIEW":("#f1f5f9","#475569")}
    label={"PURCHASED":"Purchased","ENDED_RESERVE_NOT_MET":"Reserve not met","ENDED_NO_BIDS":"No bids","ENDED_UNCONFIRMED":"Ended · unconfirmed","UPCOMING":"Upcoming","P1 HIGH PRIORITY":"P1 · High","P2 WATCH":"P2 · Watch","P3 REVIEW":"P3 · Review"}
    parts=['<!doctype html><html lang="en"><body style="margin:0;background:#f0f3f8;color:#15243a;font-family:Arial,sans-serif"><table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td align="center" style="padding:18px 6px"><table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:940px;background:#fff;border:1px solid #dce3ee"><tr><td style="background:#132740;color:#fff;padding:25px"><p style="margin:0;color:#b7cee8;font-size:13px;letter-spacing:1px">ATOM AUCTION INTELLIGENCE</p><h1 style="font-size:26px;margin:12px 0 6px">'+("Daily auction results" if mode=="closed" else "Ending soon watchlist")+'</h1><p style="margin:0;color:#c5d7eb">'+esc(day)+' · India Standard Time</p></td></tr><tr><td style="padding:18px">']
    if coverage_note:
        risk=coverage_status in ("DUPLICATE_SHORTFALL","COMBINED_SWEEPS")
        bg,fg=("#fff3cd","#805500") if risk else ("#e7f5ed","#166534")
        parts.append('<div style="padding:12px;margin:0 0 12px;background:'+bg+';color:'+fg+';font-size:13px;line-height:1.5"><b>Collection coverage</b><br>'+esc(coverage_note)+'</div>')
    parts.append('<table role="presentation" width="100%" cellspacing="5" cellpadding="8"><tr>')
    for title,value in kpis:
        parts.append('<td valign="top" width="25%" style="background:#edf3fa;border-top:3px solid #3869a6"><span style="font-size:11px;color:#526981">'+esc(title)+'</span><div style="font-size:23px;font-weight:bold;margin-top:6px">'+esc(value)+'</div></td>')
    parts.append('</tr></table><div style="background:#f7f9fc;border:1px solid #e2e8f0;padding:13px;margin:14px 0"><strong>Daily analysis</strong><p style="font-size:13px;line-height:1.6;margin:7px 0">'+esc(detail)+'</p><p style="font-size:13px;line-height:1.6;margin:7px 0"><b>Extensions:</b> '+esc(top_extensions)+'</p><p style="font-size:13px;line-height:1.6;margin:7px 0"><b>Most activity:</b> '+esc(activity)+'</p></div>')
    for title,group in series:
        parts.append('<h2 style="font-size:17px;border-bottom:2px solid #dde5ef;padding-bottom:7px;margin-top:23px">'+esc(title)+' <span style="color:#61758f;font-size:13px">('+str(len(group))+')</span></h2>')
        plain.append(title+" ("+str(len(group))+")")
        if not group:
            parts.append('<p style="font-size:13px;color:#637083">No matching records.</p>')
            continue
        parts.append('<table width="100%" cellspacing="0" cellpadding="5" style="font-size:12px;line-height:1.35;border-collapse:collapse"><tr style="background:#e8eff8;text-align:left"><th>Domain / status</th><th>Bid / bids</th><th>Reserve</th><th>TLDs / age</th><th>Score / end IST</th></tr>')
        for r in group:
            status=r.get("priority") if mode=="ending" else r.get("outcome")
            bg,fg=colors.get(status,("#f1f5f9","#475569"))
            end=stamp(r.get("ends_at_utc"))
            end_label=end.astimezone(IST).strftime("%d %b %H:%M") if end else "—"
            safe_url=BASE+"/domain-auctions/"+quote(r["domain"],safe=".")
            decision=label.get(status,status or "Unknown")
            reason=r.get("priority_reasons","") if mode=="ending" else ""
            cells=[
                '<a style="font-weight:bold;color:#17457c;text-decoration:none" href="'+esc(safe_url)+'">'+esc(r["domain"])+'</a><br><span style="font-weight:bold;background:'+bg+';color:'+fg+'">'+esc(decision)+'</span>'+('<br><span style="color:#526981">'+esc(reason)+'</span>' if reason else ""),
                '<b>'+esc(price(r))+'</b><br>'+esc(r.get("bids"))+' bids',
                esc(r.get("reserve_status")),
                esc(r.get("tlds_taken"))+' TLDs<br>'+esc(r.get("age_years"))+' yr',
                esc(r.get("atom_score"))+'<br>'+esc(end_label),
            ]
            parts.append('<tr style="border-bottom:1px solid #dee6f0">'+''.join('<td valign="top">'+x+'</td>' for x in cells)+'</tr>')
            plain.append(f"{r['domain']} | {decision} | {price(r)} | {r.get('bids')} bids | {r.get('reserve_status')} | {r.get('tlds_taken')} TLDs | {r.get('age_years')} yr | {end_label}")
        parts.append('</table>')
    if archive_count is not None:
        cover+=f" Entire master archive: {archive_count:,} auction IDs. CSV files remain on the atom-history branch."
    parts.append('<p style="font-size:12px;color:#526981;line-height:1.6;margin-top:25px">'+esc(cover)+'</p></td></tr><tr><td style="padding:13px 18px;background:#edf3fa;color:#526981;font-size:11px">Atom Auction Intelligence · Automated research report</td></tr></table></td></tr></table></body></html>')
    return subject,"\n".join(plain),"".join(parts)


def mail_config(folder=None):
    """Use NotRenewing's smtp_config.json + SMTP_PASSWORD / .env convention.
    
    If no JSON file exists, retain the previous standalone environment-only
    configuration. Never read a password from the JSON file or print it.
    """
    folder = Path(folder) if folder is not None else Path(__file__).resolve().parent
    config_path = folder / "smtp_config.json"
    if config_path.is_file():
        try:
            saved = json.loads(config_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise RuntimeError("Cannot read smtp_config.json; check its JSON format.") from exc
        if not isinstance(saved, dict):
            raise ValueError("smtp_config.json must contain a JSON object.")
        config = {key: saved.get(key) for key in ("host", "port", "username", "recipient")}
        for key in ("host", "username", "recipient"):
            if not isinstance(config[key], str) or not config[key].strip():
                raise ValueError(f"Missing {key} in smtp_config.json.")
            config[key] = config[key].strip()
        config["recipient"] = os.getenv("ALERT_TO") or config["recipient"]
        try:
            config["port"] = int(config["port"])
        except (TypeError, ValueError):
            raise ValueError("Set port to 465 in smtp_config.json.") from None
        if config["port"] != 465:
            raise ValueError("Use port 465 for the NotRenewing SSL configuration.")
        settings_source = "smtp_config.json"
    else:
        username = os.getenv("SMTP_USERNAME", "").strip()
        recipient = (os.getenv("ALERT_TO") or os.getenv("SMTP_RECIPIENT") or "").strip()
        if not username or not recipient:
            raise RuntimeError(
                "Missing smtp_config.json. Copy the existing NotRenewing smtp_config.json "
                "beside atom_auctions.py (without any password), or set SMTP_USERNAME "
                "and SMTP_RECIPIENT for standalone configuration."
            )
        config = dict(username=username, recipient=recipient,
                      host=os.getenv("SMTP_HOST") or "smtp.gmail.com",
                      port=int(os.getenv("SMTP_PORT") or "465"))
        settings_source = "environment (standalone)"

    # Match the old script: a nonempty runtime variable takes precedence.
    password = os.getenv("SMTP_PASSWORD")
    password_source = "environment"
    if not password:
        password_source = ".env"
        env_path = folder / ".env"
        if env_path.is_file():
            for line in env_path.read_text(encoding="utf-8-sig").splitlines():
                key, separator, value = line.partition("=")
                if separator and key.strip() == "SMTP_PASSWORD":
                    password = value
                    break
    if not password or not password.strip() or password == "PUT_YOUR_HOSTINGER_MAILBOX_PASSWORD_HERE":
        raise RuntimeError(
            "Missing SMTP_PASSWORD. Set the existing mailbox password in the runner's "
            "SMTP_PASSWORD environment variable (GitHub Actions secret), or in a "
            "private local .env beside atom_auctions.py. Do not commit .env."
        )
    print(f"[CONFIG OK] SMTP settings loaded from {settings_source}.", flush=True)
    print(f"[CONFIG OK] Server: {config['host']}:{config['port']} (SSL)", flush=True)
    print(f"[CONFIG OK] Password loaded from {password_source}.", flush=True)
    return config, password


def deliver(dest, mode, day, preview=False, run_id=None):
    path=snapshot_path(dest,mode,day)
    if not path.exists(): raise ValueError(f"No collected snapshot for {day}, {mode}")
    rows=read_csv(path)
    matching=[r for r in read_csv(dest/"collection_coverage.csv") if r.get("mode")==mode and r.get("day")==day]
    coverage=matching[-1] if matching else {}
    if mode=="closed":
        history=read_csv(dest/"closed_history.csv")
        subject,plain,body=report(history or rows,mode,day,
            visible_ids={r["auction_id"] for r in rows},polls=read_csv(dest/"closed_polls.csv"),
            archive_count=len(read_csv(dest/"auction_history.csv")),coverage=coverage)
    else:
        subject,plain,body=report(rows,mode,day,archive_count=len(read_csv(dest/"auction_history.csv")),coverage=coverage)
    if preview:
        (dest/f"preview-{mode}.html").write_text(body,encoding="utf-8")
        print(plain)
        return
    receipt_path=dest/"mail_receipts.csv"
    receipts=read_csv(receipt_path)
    run_id=run_id or os.getenv("GITHUB_RUN_ID") or datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
    if any(r.get("run_id")==run_id and r["mode"]==mode for r in receipts):
        print(f"Already sent run {run_id} {mode}; skipping duplicate retry.")
        return
    config,password=mail_config()
    msg=EmailMessage()
    msg["From"],msg["To"],msg["Subject"]=config["username"],config["recipient"],subject
    msg["Date"]=format_datetime(datetime.now(IST))
    msg["Message-ID"]=make_msgid(idstring=f"atom-{mode}-{day}-{run_id}",domain=config["username"].split("@")[-1])
    msg.set_content(body,subtype="html")
    with smtplib.SMTP_SSL(config["host"],int(config["port"]),timeout=45,context=ssl.create_default_context()) as server:
        server.login(config["username"],password)
        refused=server.send_message(msg)
        if refused: raise RuntimeError("SMTP refused one or more recipients")
    receipts.append(dict(day=day,mode=mode,run_id=run_id,sent_at_utc=iso(datetime.now(UTC)),message_id=str(msg["Message-ID"])))
    write_csv(receipt_path,receipts,["day","mode","run_id","sent_at_utc","message_id"])
    print("SMTP accepted report.",flush=True)


def from_har(path):
    # Read ONLY the public HTML response. Never use cookies, headers or HAR session data.
    har=json.loads(path.read_text(encoding="utf-8"))
    for entry in har["log"]["entries"]:
        if entry["request"]["url"].split("?")[0].rstrip("/") == CLOSED and entry["response"]["status"]==200:
            content=entry["response"]["content"]
            value=content["text"]
            if content.get("encoding")=="base64": value=base64.b64decode(value).decode("utf-8")
            now=datetime.fromisoformat(entry["startedDateTime"].replace("Z","+00:00")).astimezone(UTC)
            return value,now
    raise ValueError("No recently-closed HTML response in HAR")


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=["collect","mail","preview"])
    p.add_argument("mode",choices=["closed","ending"])
    p.add_argument("--data",type=Path,default=Path(os.getenv("ATOM_DATA_DIR","atom_data")))
    p.add_argument("--day",default=datetime.now(IST).date().isoformat())
    p.add_argument("--run-id",help="Optional delivery receipt key; a new manual workflow run gets a new ID")
    p.add_argument("--har",type=Path,help="Offline closed-page test only; use separate data directory")
    args=p.parse_args()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}",args.day): p.error("Invalid day")
    if args.har and (args.action!="collect" or args.mode!="closed"):
        p.error("--har only supports offline closed collection")
    if args.action=="collect":
        coverage={}
        if args.har:
            body,now=from_har(args.har)
            raw=collect_pages("closed",lambda url: body,coverage=coverage)
        else:
            raw=collect_pages(args.mode,coverage=coverage)
            now=datetime.now(UTC)
        rows=[normalize(r,now,args.mode) for r in raw]
        if args.mode=="ending":
            rows.sort(key=lambda r: r["ends_at_utc"] or "9999")
        archived(args.data,args.mode,rows,now,coverage=coverage)
        print("Outcomes:",dict(Counter(r["outcome"] for r in rows)))
        print("Report day:",now.astimezone(IST).date().isoformat())
    else:
        deliver(args.data,args.mode,args.day,args.action=="preview",args.run_id)


if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}",file=sys.stderr)
        sys.exit(1)
