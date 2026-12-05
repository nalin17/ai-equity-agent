# ADR-014 - Daily NSE prices from Zerodha's Kite Connect (Stage 6a)

- decision_id: ADR-014
- date: 2026-11-22
- problem: 40B step 6a - price history is the true bottleneck: 6 trading days of NSE bhavcopies, downloaded by
  hand (NSE forbids automated collection, ADR-004). The liquidity band of Stage 12A refuses every company from
  20-Dec-2026 without newer prices, and features, targets and validation (steps 12-16) need years of them.
- options: (1) a broker data API - Zerodha Kite Connect (Rs 500 for 30 days, history included) or Dhan (Rs 499
  a month); (2) TrueData's Market Data API (authorised vendor, price on request, asked 22-Nov); (3) NSE's own
  licence (about Rs 1 lakh a year) or NSE research data (request drafted); (4) keep downloading by hand.
- decision: (1) Kite Connect, bought by the owner on 22-Nov-2026, built as follows:
  - New host api.kite.trade in news_fetch.ALLOWED_HOSTS; only POST /session/token, GET /instruments/NSE and GET
    /instruments/historical/<token>/day (query keys from, to, continuous, oi only) are asked for; at most 3
    historical requests a second (Kite's published limit); any refusal stops the run. A dropped connection (no
    answer at all - the owner's first full run was reset after about 2 minutes on 22-Nov-2026) is not a refusal:
    a download is asked again after 5, 20 and 60 seconds, then the run stops; the login is never repeated. Kite's
    server errors 500/502/503/504 (the second run met a 502 after 900 companies) are asked again the same way;
    every other status (400, 403, 429 ...) is a refusal and stops the run at once.
  - The owner's KITE_API_KEY and KITE_API_SECRET are read only in news_fetch.py. The owner logs in each day in
    their own browser (Kite's access token ends at 6 AM - a regulatory requirement; automating the login is not
    allowed) and pastes the redirect address; the request token, the access token and the login answer (it
    carries the owner's name and email) live in memory for one run only and are scrubbed from every message.
  - Kite's instrument list has no ISIN: an NSE EQ instrument reaches a company only through its NSE symbol in the
    registry on the day, or that symbol with -BE or -BZ (NSE's trade-for-trade series of the same shares: 206
    registry companies on 22-Nov-2026); others are recorded as unmapped; two Kite symbols for one company are
    both refused.
  - Two faults found in old SME-period history on the live run - a day candle stamped 10:00 instead of 00:00,
    and two candles for one day - are set aside candle by candle (kt_problems, schema 23; both candles of a
    doubled day, never chosen between) and the day stays missing; any other fault still refuses the whole answer.
    Each refused company is reported at once, not only at the end of a run.
  - Kite's day candles are adjusted by Zerodha for corporate actions and the whole history is re-adjusted after
    each split or bonus. They never enter trusted_prices (raw, as traded). Every answer is a vintage in kt_*;
    a daily fetch overlaps the last 10 stored days, and a changed day triggers a full re-fetch ('readjusted'), so
    a series is never stitched from two adjustments. An answer is used whole or not at all.
  - Availability (5B): known from our retrieval; under historical replay the vendor's values are
    AVAILABILITY_REVIEW (they were never public as such on the trade date) - withheld and counted.
  - The hub (hub-3) gives Kite candles as 'vendor_daily_price' for days NSE's own files lack, labelled as the
    vendor's adjusted series; missing trading days are judged over both. The liquidity band becomes rule
    se-liquidity-2: NSE's files first, then Kite's days (close x volume survives split adjustment).
- terms (kite.trade/terms, read 22-Nov-2026): personal use by the account holder; live data never displayed to the
  public; no virtual or mock trading apps; no redistribution; 4(b): unless expressly permitted by Zerodha, no
  databases or permanent copies of API content; 9(b): on ending the terms, delete stored content; charges are
  non-refundable. Zerodha's permission to store was asked by the owner on 22-Nov-2026 (kiteconnect@zerodha.com).
  OWNER'S DECISION 22-Nov-2026: store meanwhile ("proceed with the api and data storage for time being"). The
  assistant advised waiting and recorded the risk (termination of API access; Zerodha may audit, 5). Safeguard:
  purge-kite removes ALL Kite data at once (tables dropped and made again) if Zerodha refuses or the terms end;
  the reply is to be saved in data\handover\research\permissions\.
- consequences: automated daily prices for every listed NSE company that maps, back to 2015 by default (about
  6,000 requests, 35-40 minutes, once); about 2,100 requests a day after that. Survivorship: Kite has no delisted
  companies, so its history flatters any back-test - NSE research data or NSE's licence is still needed for that.
  Adjusted, not as traded: level-based features must use returns; raw prices stay NSE's bhavcopies.
- not decided here: intraday candles, indices (NIFTY, India VIX) and F&O open interest; TrueData (answers awaited).

## Amendment of 22-Nov-2026 - Stage 6a-2 (insertion only; the decision above is unchanged)

- problem: the owner's first full run showed (a) 95,984 candles in 201 companies dated BEFORE the company's NSE
  listing date - some cannot be that company at all (DELHIVERY and MEDANTA, listed in 2022, had days in 2016;
  ARIHANT has 2015-2022 and then nothing until its listing in April 2026), and MAZDOCK (listed 12-Oct-2020) was
  refused whole for a broken candle dated 4-Dec-2017; (b) a series picked each day's newest vintage over ALL
  fetches, so a day missing from a re-adjusted whole history would have been taken from the old adjustment;
  (c) each daily run stored the 10 overlapping days again (about 20,600 rows a day).
- decision:
  - kt-listing-1: Kite is asked from the company's NSE listing date at the earliest (the earliest start of its NSE
    symbol in the registry = NSE's EQUITY_L 'DATE OF LISTING'); days stored before it are never given. Fail closed:
    where that history really is the company's own (a new ISIN after a split, a move from NSE's SME platform -
    e.g. NESTLEIND, whose EQUITY_L date is 1-Aug-2023), it stays withheld until proven by a later rule.
  - kt-basis-1: a series is read from one whole history - the 'backfill' or 'readjusted' fetches of the newest
    such run known at the decision, and the daily fetches after them.
  - A daily answer stores only its new days; its overlapping days must equal the stored ones (else the whole
    history is fetched again, as before), and their number is kept (kt_fetches.overlap_days, schema 24).
  - A company's answers are stored in one transaction.
- not decided here: the candles of 2016-2018 stamped 09:15 etc. (still set aside; to be compared with NSE's own
  bhavcopies of a few dates, downloaded by hand, and Kite's answers for the same days shown by a print-only probe).
