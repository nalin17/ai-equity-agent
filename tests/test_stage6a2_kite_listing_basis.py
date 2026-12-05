"""Stage 6a-2 tests: Kite history only from the company's NSE listing date (kt-listing-1), a series read from one
whole history and never stitched from two adjustments (kt-basis-1), daily overlap days stored only when new, and a
company's answers stored together (ADR-014 amendment of 22-Nov-2026).

Found on the owner's first full run (22-Nov-2026): 95,984 candles in 201 companies dated before the company's NSE
listing date - DELHIVERY and MEDANTA (listed 2022) had days in 2016 - and MAZDOCK refused whole for a broken candle
dated 4-Dec-2017, three years before its listing. No network is used: a fake Kite answers.
"""
import sqlite3
import urllib.parse
from datetime import datetime, timedelta

import pytest

from core.config import PROJECT_ROOT
from core.database import connect, current_version, migrate, rollback
from core.status import load_acceptance_records
from ingestion import news_fetch
from ingestion.kite_prices import (BASIS_RULE, LISTING_RULE, MAX_DAYS, KiteResponseError, basis, first_day,
                                   listing_date, load_fetch, load_fetches, plan_requests, purge, series, start_run)
from knowledge.evidence import Domain
from knowledge.hub import gather
from test_stage07a_market_adapters import RELIANCE, TCS
from test_stage6a_kite_prices import (CURRENT, DECIDE, REPLAY, REQUEST, RUN_AT, WEEK, FakeKite, answer, candle,
                                      client, env, run, store)  # noqa: F401 - env is a fixture
from universe.entities import add_entity

TCS_LISTED = "2004-08-25"   # its DATE OF LISTING in the test equity list
AUG = ["2004-08-20", "2004-08-23", "2004-08-24", "2004-08-25", "2004-08-26", "2004-08-27"]   # three before it
UNLISTED = "INE009A01021"   # a valid ISIN the test equity list refuses (bad date): no NSE symbol, no listing date


def store_tcs(c, days_closes, retrieved, reason="backfill", first="2004-08-01", last="2004-08-31"):
    body = answer(*[candle(d, p) for d, p in days_closes])
    run_id = start_run(c, 3, [(TCS, "TCS", 2953217)], [], b"list")
    return load_fetch(c, run_id, TCS, "TCS", 2953217, first, last, body, retrieved, reason)


def asked_from(fake):
    return [dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["from"][:10]
            for url, *_ in fake.calls if "/historical/" in url]


# ---- kt-listing-1 --------------------------------------------------------------------------------------------

def test_kite_history_is_asked_from_the_nse_listing_date_at_the_earliest(env):
    assert LISTING_RULE == "kt-listing-1" and listing_date(env, TCS) == TCS_LISTED
    assert first_day(env, TCS, "2000-01-01") == TCS_LISTED and first_day(env, TCS, "2018-01-01") == "2018-01-01"
    plan = plan_requests(env, TCS, "2016-01-01", "2000-01-01")
    assert plan[0][0] == TCS_LISTED and plan[-1][1] == "2016-01-01" and {r for *_, r in plan} == {"backfill"}
    assert all((datetime.fromisoformat(t) - datetime.fromisoformat(f)).days < MAX_DAYS for f, t, _ in plan)
    store_tcs(env, [(d, 1000.0) for d in AUG[3:]], RUN_AT)   # days stored just after the listing
    assert plan_requests(env, TCS, "2004-09-10", "2000-01-01") == [(TCS_LISTED, "2004-09-10", "daily")]


def test_a_company_without_a_listing_date_is_never_asked_and_gets_nothing(env):
    add_entity(env, UNLISTED, "Unlisted Test Limited")
    with pytest.raises(KiteResponseError, match="no NSE listing date"):
        plan_requests(env, UNLISTED, "2024-03-15", "2015-01-01")
    run_id = start_run(env, 3, [], [], b"list")
    load_fetch(env, run_id, UNLISTED, "UNLISTED", 1, WEEK[0], WEEK[-1], answer(candle(WEEK[0], 100.0)), RUN_AT,
               "backfill")
    assert series(env, UNLISTED, DECIDE, CURRENT) == ({}, 0)


def test_a_broken_candle_before_the_listing_no_longer_refuses_the_company(env):
    # MAZDOCK (listed 12-Oct-2020) was refused whole on 22-Nov-2026 for a broken candle dated 4-Dec-2017
    fake = FakeKite({"2953217": {"2004-08-20": -1.0, **{d: 1000.0 for d in AUG[3:]}}})   # -1.0: low < 0, refused
    kite = client(fake)
    kite.login(REQUEST)
    report = news_fetch.fetch_kite(env, kite, "2000-01-01", symbols=["TCS"])
    assert (report["companies"], report["refused"], report["candles"]) == (1, [], 3)
    assert asked_from(fake)[0] == TCS_LISTED and min(asked_from(fake)) == TCS_LISTED
    assert [r[0] for r in env.execute("SELECT trade_date FROM kt_candles ORDER BY trade_date")] == AUG[3:]


def test_days_stored_before_the_listing_are_never_given(env):
    store_tcs(env, [(d, 1000.0) for d in AUG], RUN_AT)   # as stored before Stage 6a-2: three days before listing
    found, _ = series(env, TCS, DECIDE, CURRENT)
    assert sorted(found) == AUG[3:]
    assert series(env, TCS, DECIDE, CURRENT, start="2004-08-01", end="2004-08-24") == ({}, 0)
    assert series(env, TCS, DECIDE, REPLAY) == ({}, 3)   # replay counts only days from the listing on
    bundle = gather(env, DECIDE, CURRENT, TCS, start="2004-08-20", end="2004-08-27")
    given = sorted(e.observed for e in bundle.of(Domain.MARKET) if e.kind == "vendor_daily_price")
    assert given == AUG[3:]


# ---- kt-basis-1 ----------------------------------------------------------------------------------------------

def test_a_series_is_read_from_one_whole_history_never_stitched_from_two(env):
    assert BASIS_RULE == "kt-basis-1"
    store(env, [(d, 100.0) for d in WEEK[:4]], RUN_AT)                                          # whole history 1
    store(env, [(d, 100.0) for d in WEEK[3:]], RUN_AT + timedelta(hours=1), reason="daily")     # extends it
    store(env, [(d, 50.0) for d in WEEK[1:]], RUN_AT + timedelta(days=2), reason="readjusted")  # whole history 2
    newest, _ = series(env, RELIANCE, DECIDE, CURRENT)
    assert {d: c["close"] for d, c in newest.items()} == {d: 50.0 for d in WEEK[1:]}   # WEEK[0] only in history 1
    before, _ = series(env, RELIANCE, RUN_AT + timedelta(days=1), CURRENT)
    assert {d: c["close"] for d, c in before.items()} == {d: 100.0 for d in WEEK}   # as known on the day between
    # a day that only the older history has is not 'already stored': a later daily answer brings it in, new basis
    _, stored, _ = store(env, [(WEEK[0], 50.0), (WEEK[1], 50.0)], RUN_AT + timedelta(days=3), reason="daily")
    assert stored == 1
    assert {c["close"] for c in series(env, RELIANCE, DECIDE, CURRENT)[0].values()} == {50.0}


def test_the_whole_history_begins_at_the_first_fetch_of_its_run():
    fetches = [(1, 1, "backfill", "a"), (2, 1, "backfill", "b"), (3, 2, "daily", "c"),
               (4, 3, "readjusted", "d"), (5, 3, "readjusted", "e"), (6, 4, "daily", "f")]
    assert basis(fetches) == {4, 5, 6}
    assert basis(fetches[:3]) == {1, 2, 3}
    assert basis([(7, 5, "daily", "g")]) == set()


def test_daily_fetches_without_a_whole_history_give_nothing(env):
    store(env, [(d, 100.0) for d in WEEK], RUN_AT, reason="daily")
    assert series(env, RELIANCE, DECIDE, CURRENT) == ({}, 0)


# ---- daily overlap, storing together, catching up ------------------------------------------------------------

def test_a_daily_answer_stores_only_its_new_days_and_keeps_the_count_it_checked(env):
    store(env, [(d, 100.0) for d in WEEK[:3]], RUN_AT)
    fetch_id, stored, aside = store(env, [(d, 100.0) for d in WEEK], RUN_AT + timedelta(days=1), reason="daily")
    assert (stored, aside) == (2, 0)
    assert env.execute("SELECT candles, overlap_days FROM kt_fetches WHERE fetch_id = ?", [fetch_id]).fetchone() == (2, 3)
    assert env.execute("SELECT COUNT(*) FROM kt_candles").fetchone()[0] == 5
    assert sorted(series(env, RELIANCE, DECIDE, CURRENT)[0]) == WEEK
    with pytest.raises(KiteResponseError, match="fetched again whole"):   # a changed day is never stored as daily
        store(env, [(WEEK[-1], 50.0), ("2024-03-18", 50.0)], RUN_AT + timedelta(days=4), reason="daily",
              last="2024-03-18")
    assert env.execute("SELECT COUNT(*) FROM kt_fetches").fetchone()[0] == 2


def test_the_answers_of_one_company_are_stored_together_or_not_at_all(env):
    good = (WEEK[0], WEEK[1], answer(candle(WEEK[0], 100.0), candle(WEEK[1], 100.0)), RUN_AT, "backfill")
    bad = (WEEK[2], WEEK[4], answer(candle(WEEK[2], 100.0)), RUN_AT, "no-such-reason")   # the database refuses it
    with pytest.raises(sqlite3.IntegrityError):
        load_fetches(env, run(env), RELIANCE, "RELIANCE", 738561, [good, bad])
    assert [env.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("kt_fetches", "kt_candles")] == [0, 0]
    rest = (WEEK[2], WEEK[4], answer(candle(WEEK[2], 100.0)), RUN_AT, "backfill")
    assert [r[1:] for r in load_fetches(env, run(env), RELIANCE, "RELIANCE", 738561, [good, rest])] == [
        (2, 0, 0), (1, 0, 0)]


def test_a_long_pause_is_caught_up_in_chunks(env):
    store(env, [("2018-01-10", 100.0)], RUN_AT, first="2018-01-01", last="2018-01-31")
    plan = plan_requests(env, RELIANCE, "2024-03-15", "2015-01-01")
    assert plan[0][0] == "2017-12-31" and plan[-1][1] == "2024-03-15" and len(plan) == 2
    assert {r for *_, r in plan} == {"daily"}
    assert all((datetime.fromisoformat(t) - datetime.fromisoformat(f)).days < MAX_DAYS for f, t, _ in plan)


def test_a_readjusted_history_is_fetched_again_from_the_listing_date(env):
    closes = {"2953217": {d: 1000.0 for d in AUG[3:] + WEEK}}
    first = client(FakeKite(closes))
    first.login(REQUEST)
    news_fetch.fetch_kite(env, first, "2000-01-01", symbols=["TCS"])
    closes["2953217"] = {d: c / 2 for d, c in closes["2953217"].items()}   # Zerodha re-adjusts after a 1:2 split
    fake = FakeKite(closes)
    second = client(fake, now=RUN_AT + timedelta(days=1))
    second.login(REQUEST)
    report = news_fetch.fetch_kite(env, second, "2000-01-01", symbols=["TCS"])
    assert report["readjusted"] == ["TCS"] and asked_from(fake)[:2] == ["2024-03-05", TCS_LISTED]
    found, _ = series(env, TCS, RUN_AT + timedelta(days=2), CURRENT)
    assert len(found) == 8 and {c["close"] for c in found.values()} == {500.0}


# ---- schema, purge, record -----------------------------------------------------------------------------------

def test_schema_24_adds_the_overlap_count_and_rolls_back_cleanly():
    c = connect(":memory:")
    assert migrate(c) >= 24
    assert "overlap_days" in [r[1] for r in c.execute("PRAGMA table_info(kt_fetches)")]
    rollback(c, 23)
    assert current_version(c) == 23 and "overlap_days" not in [r[1] for r in c.execute("PRAGMA table_info(kt_fetches)")]
    assert migrate(c) >= 24


def test_purge_still_removes_everything_and_keeps_the_overlap_count(env):
    store(env, [(d, 100.0) for d in WEEK[:3]], RUN_AT)
    store(env, [(d, 100.0) for d in WEEK], RUN_AT + timedelta(days=1), reason="daily")
    version = current_version(env)
    assert purge(env) == 5 and current_version(env) == version
    assert [env.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("kt_runs", "kt_fetches", "kt_candles")] == [0, 0, 0]
    assert "overlap_days" in [r[1] for r in env.execute("PRAGMA table_info(kt_fetches)")]
    store(env, [(WEEK[0], 100.0)], RUN_AT)   # the tables are back, empty and append-only
    for sql in ("DELETE FROM kt_fetches", "UPDATE kt_fetches SET overlap_days = 1"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            env.execute(sql)


def test_the_acceptance_record_says_what_is_not_claimed():
    record = load_acceptance_records()["STAGE_06A2_acceptance.yaml"]
    assert all(v is False for v in record["negative_assertions"].values())
    assert all(v is False for v in record["not_claimed"].values())


def test_new_stage_6a2_files_are_plain_ascii():
    for path in ("src/ingestion/kite_prices.py", "src/ingestion/news_fetch.py", "tests/test_stage6a2_kite_listing_basis.py",
                 "stages/STAGE_06A2_acceptance.yaml", "migrations/0024_kite_overlap_days.up.sql",
                 "migrations/0024_kite_overlap_days.down.sql", "docs/decisions/ADR-014-kite-connect-daily-prices.md"):
        (PROJECT_ROOT / path).read_bytes().decode("ascii")
