# Atom Auction Intelligence v2

Replace atom_auctions.py and .github/workflows/atom-auctions.yml in your existing repository (default branch). Do NOT delete the atom-history branch or its data directory. This update will migrate older closed snapshots into the cumulative closed_history.csv on the next successful closed run. NotRenewing is untouched.

## Schedule (IST)
- 06:00 AM: collect all recently-closed pages, archive, then send HTML-only morning analysis.
- 09:00 PM: collect all active Ending Soon pages, archive, then send HTML-only priority analysis.
- Hourly at :35 IST: collect recently closed quietly; update CSV history, no email. This is an extra collection schedule to reduce losses from the limited source window. It adds Actions usage (especially relevant for private repositories), and GitHub may delay or drop scheduled runs.
- Manual workflow: choose closed or ending. Every newly triggered manual workflow sends the selected fresh report after archive commit. A retry of the same GitHub run ID does not send another accepted report under normal circumstances. If SMTP accepts a message but receipt persistence fails, retry can duplicate it.

Morning main period: previous day 06:00 IST to report day 06:00 IST, so yesterday's auction session ending just after midnight is included. Additional sections cover yesterday 00:00–06:00, today's auctions ending after 06:00, and other currently visible feed listings, without duplicate IDs within the report. Older archived outcomes remain in history. Evening includes all active rows ending within 24 hours at capture, retaining every fetched listing in CSV.

## Important: No hardcoded 50-row limit
The first HAR's Recently Closed HTML returned 50 records with nbHits=50, totalPages=1. The count is set by Atom, not the script. Version 2 follows all advertised pages, with no default page cap. It accumulates observations from quiet polls and daily runs. It cannot force Atom to expose unadvertised records. In the second HAR, 400 active auctions on the first 4 pages all have the same closing timestamp, so even hourly polling can miss outcomes if Atom exposes only the most recent 50 after a large batch. Complete coverage requires an actual expanded closed-history endpoint or separately verifiable individual auction records. Do not infer a sale or an unsold result from disappearance from the active listing.

The actual second HAR verifies:
- live default page: nbHits 1996, hitsPerPage 100, totalPages 20.
- Ending Soon AJAX request: /domain-auction/sort/ad_ending_asc?send_data=true
- subsequent pages: /domain-auction/sort/ad_ending_asc/page/N?send_data=true
- 4 captured sorted pages: 400 unique active auction IDs, all ending at 00:30 IST on Dec 28.
- Direct HTML requests to several sorted pages returned HTTP 503 while the AJAX responses were 200.
- The remaining 16 pages and live execution by GitHub Actions are not in the HAR. The collector refuses incomplete or inconsistent pagination rather than silently storing partial data. It also validates that all sorted rows are Active.

No credentials, cookies, tokens, raw HAR, personalized watchlist or participation labels are used.

## CSV archive
- data/auction_history.csv: latest observation per auction ID, first and last seen timestamps.
- data/closed_history.csv: cumulative source-observed recently-closed rows; never shrinks merely because rows leave the source feed.
- data/closed_latest.csv, data/ending_latest.csv: latest complete snapshots.
- data/snapshots/YYYY-MM-DD/: timestamped observations, preserving exact changes.
- data/closed_polls.csv: poll time, visible count, overlap and possible gap indicators.
- data/reports/: daily snapshot CSVs for programmatic analysis (not attached to emails).
- data/mail_receipts.csv: report delivery receipt per GitHub run ID.

113 CSV columns include expanded active-record source attributes, domain age, TLDs, scores, reserve, bids and bidders, dates, categories, observed price and retail price, priority, IDs and links. Some fields are blank when unavailable. Internal JSON data is parsed to CSV; storage is CSV only.

## HTML email
No attachment. Includes KPI cards, auction outcomes, bid-price total for purchased records (not independent settlement confirmation), extension breakdown, most active names, reserve analysis, clickable all-domain list and priority tags. Very large emails may be clipped by some email clients; use the client’s view-full-message option. Source data and CSVs are on the branch.

P1: 10+ bids, No Reserve or Reserve Met, AND 30+ TLDs or 10+ years old. P2: eligible reserve and score >=45 but not P1. P3: other records. These are research heuristics.
Score: bids 10+ 35 / 5+ 22 / 1+ 10; No Reserve 25 / Reserve Met 20; TLD count 50+ 20 / 30+ 15 / 10+ 7; age 15+ 15 / 10+ 10 / 5+ 5; Atom score 8+ 5.

## Setup
Repository secrets SMTP_USERNAME, SMTP_PASSWORD and SMTP_RECIPIENT; optional variables SMTP_HOST and SMTP_PORT (default smtp.gmail.com:465 SSL). Reuse your existing valid credentials. The workflow has contents: write and uses a separate worktree for atom-history.
Commit and push both updated files. Actions → Atom Auctions → Run workflow → choose mode. For manual local tests:

    python3 -m py_compile atom_auctions.py
    python3 -m unittest -v
    python3 -u atom_auctions.py collect closed --data atom_data
    python3 atom_auctions.py preview closed --data atom_data
    python3 -u atom_auctions.py collect ending --data atom_data
    python3 atom_auctions.py preview ending --data atom_data

Offline closed HAR smoke test:

    python3 atom_auctions.py collect closed --har /path/to/www.atom.com.har --data test_data
    python3 atom_auctions.py preview closed --data test_data --day 2026-12-27

Eight unit tests cover syntax via compilation separately, pagination >50, archive retention across eviction, dedup, priority, outcome, unique relistings and HTML-only mail with a mocked SMTP server; two distinct manual run IDs send two messages. The actual first HAR closed response and actual four sorted active HAR pages were parsed. The active HTML preview and CSV example cover ONLY the 400 captured rows and are clearly labeled as partial examples, not a verified full live run. Active full pagination, live public access, SMTP delivery, and individual detail pages have not been live-tested.

Only authorized public auction requests are made, without CAPTCHA, session-cookie replay, or challenge bypass. Follow applicable Atom access rules. Individual auction detail HTML is still absent. If Atom offers more recently-closed records through pagination or a different supported history view, capture that interaction in a new sanitized HAR so the collector can be extended reliably.
