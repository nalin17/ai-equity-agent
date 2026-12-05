"""Daily NSE equity candles from Zerodha's Kite Connect historical API (architecture 40B step 6a, 4C, 5B; ADR-014).

Input: answers of Kite Connect (api.kite.trade), fetched by the news fetcher - the only module allowed to use the
network - with the owner's own API key and a login the owner completes in a browser each day.

Rules, from Kite's documentation (read 22-Nov-2026) and its terms:
  - Kite's instrument list (a CSV, sometimes gzipped) has no ISIN. An NSE EQ instrument reaches a company only
    when its tradingsymbol is that company's NSE symbol in the registry on the day - or that symbol with the suffix
    -BE or -BZ, NSE's trade-for-trade series of the same shares (206 registry companies on 22-Nov-2026); any other
    suffix (-SM, -ST, -D1, -W1, bonds ...) is another instrument. Anything else is recorded as unmapped, never
    guessed. Two Kite symbols for one company are both refused.
  - Kite's daily candles are ADJUSTED by the vendor for corporate actions, and the whole history is re-adjusted
    after each new split or bonus. They are therefore never trusted_prices (raw, as traded): every answer is stored
    as its own vintage. A daily fetch overlaps the last stored days; if any overlapping day differs, the company's
    whole history is fetched again as a new vintage ('readjusted'), so a series is never stitched from two
    adjustments.
  - An answer is used whole or not at all: status success; every candle [timestamp, open, high, low, close,
    volume] with an India-time timestamp inside the asked range, dates never going back, positive finite prices
    with low <= open, close <= high, and a whole non-negative volume. Otherwise nothing is stored for that company
    in that run (4C: refuse, never repair). Two faults found in old SME-period history on the owner's first full
    run (22-Nov-2026) are set aside candle by candle instead (kt_problems), the rest of the answer being sound: a
    day candle stamped at another time than 00:00 (SVLL, OSWALSEEDS: 10:00), and two candles for one day
    (SONAMLTD, AHLADA) - both are set aside, never chosen between. The day stays missing.
  - Availability (5B): a vintage is known from our retrieval. The adjusted values were never published as such on
    the trade date, so under historical replay they are AVAILABILITY_REVIEW - withheld, never used.
  - The raw answers, the instrument list, the login answer (which carries the owner's name and email) and every
    token are never stored or logged; only the candles, the run's counts and sha256 digests are.
  - Kite's terms 4(b) restrict databases of API content unless Zerodha permits it. The owner chose on 22-Nov-2026
    to store while Zerodha's written answer is awaited; purge() removes every Kite row at once if it is refused.

Stage 6a-2 (ADR-014 amendment of 22-Nov-2026), from what the owner's first full run showed:
  - kt-listing-1: a company's Kite history begins at its NSE listing date in the registry (NSE's EQUITY_L 'DATE OF
    LISTING'). Kite is asked from that date only, and days stored before it are never given. Found: 95,984 candles in
    201 companies dated before their listing - DELHIVERY and MEDANTA (listed 2022) had days in 2016, ARIHANT has
    2015-2022 then nothing until its listing in 2026, MAZDOCK's answer began with a broken candle in 2017. A company
    whose history before a later listing date really is its own (a new ISIN, a move from NSE's SME platform) loses
    those days until that is proven - fail closed.
  - kt-basis-1: a series is read from ONE whole history - the newest 'backfill' or 'readjusted' fetch known at the
    decision and the daily fetches after it. Days that only an older history has are never mixed in, so a series is
    never stitched from two adjustments.
  - A daily fetch stores only the days not already in the newest whole history. Its overlapping days must equal what
    is stored (else the whole history is fetched again); how many were checked is kept (overlap_days).
  - The answers of one company are stored in one transaction: a whole history is never half-stored.
"""
import csv
import gzip
import hashlib
import io
import json
import math
import re
from datetime import timedelta, timezone

from core.database import MIGRATIONS_DIR, now_utc, run_in_transaction
from core.dates import strict_iso_date
from ingestion.market_adapters import AdapterError
from ingestion.source_registry import get_source
from provenance.availability import Availability, PitClaim, disposition, parse_timestamp
from universe.entities import EntityError, resolve

SOURCE_ID = "kite_connect"
INSTRUMENT_COLUMNS = ("instrument_token", "exchange_token", "tradingsymbol", "name", "last_price", "expiry", "strike",
                      "tick_size", "lot_size", "instrument_type", "segment", "exchange")
DAY_STAMP = re.compile(r"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})\+0530$")
SERIES_SUFFIXES = ("-BE", "-BZ")   # NSE trade-for-trade series: the same shares, the same ISIN
MAX_DAYS = 2000                 # days per request for day candles (Kite's limit for the day interval)
OVERLAP_DAYS = 10               # a daily fetch starts this many calendar days before the last stored day
PRICE_TOLERANCE = 0.005         # half a paisa: a larger difference on an overlapping day is a re-adjustment
BACKFILL_FROM = "2015-01-01"    # first fetch of a company starts here unless --from says otherwise
MIGRATIONS = ("0022_kite_prices", "0023_kite_problems", "0024_kite_overlap_days")   # purge() drops, remakes all
LISTING_RULE = "kt-listing-1"   # Kite history only from the company's NSE listing date
BASIS_RULE = "kt-basis-1"       # a series is read from one whole history (one adjustment), never stitched
BASIS_REASONS = ("backfill", "readjusted")   # the fetches that begin a whole history


class KiteResponseError(AdapterError):
    """A Kite answer cannot be used as a whole. Nothing is stored from it."""


# ---- the instrument list -----------------------------------------------------------------------------------

def read_instruments(body):
    """[(tradingsymbol, instrument_token)] of the NSE EQ instruments in Kite's instrument list (bytes)."""
    if body[:2] == b"\x1f\x8b":
        try:
            body = gzip.decompress(body)
        except (OSError, EOFError) as e:
            raise KiteResponseError(f"Kite's instrument list is not readable gzip: {e}") from None
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise KiteResponseError("Kite's instrument list is not UTF-8 text") from None
    rows = list(csv.reader(io.StringIO(text)))
    if not rows or tuple(c.strip() for c in rows[0]) != INSTRUMENT_COLUMNS:
        raise KiteResponseError(f"Kite's instrument list header changed: {rows[0][:12] if rows else 'empty'}")
    found, seen = [], set()
    for number, row in enumerate(rows[1:], 2):
        if not row:
            continue
        if len(row) != len(INSTRUMENT_COLUMNS):
            raise KiteResponseError(f"instrument list row {number} has {len(row)} fields")
        values = dict(zip(INSTRUMENT_COLUMNS, (c.strip() for c in row)))
        if (values["exchange"], values["segment"], values["instrument_type"]) != ("NSE", "NSE", "EQ"):
            continue
        if not values["instrument_token"].isdigit() or not values["tradingsymbol"]:
            raise KiteResponseError(f"instrument list row {number}: unreadable token or symbol")
        if values["tradingsymbol"] in seen:
            raise KiteResponseError(f"instrument list lists NSE {values['tradingsymbol']} twice")
        seen.add(values["tradingsymbol"])
        found.append((values["tradingsymbol"], int(values["instrument_token"])))
    if not found:
        raise KiteResponseError("Kite's instrument list has no NSE EQ instrument")
    return found


def map_instruments(conn, instruments, day):
    """([(isin, tradingsymbol, token)], [(tradingsymbol, reason)]): Kite symbols matched to registry companies by
    their NSE symbol on day (or that symbol with -BE or -BZ); two symbols for one company are both refused."""
    hits, unmapped = {}, []
    for symbol, token in instruments:
        base = next((symbol[:-len(s)] for s in SERIES_SUFFIXES if symbol.endswith(s)), symbol)
        try:
            isin = resolve(conn, base, day, alias_type="nse_symbol")
        except EntityError as e:
            unmapped.append((symbol, f"no registry company with this NSE symbol on {day} ({type(e).__name__})"))
            continue
        hits.setdefault(isin, []).append((symbol, token))
    mapped = []
    for isin, pairs in sorted(hits.items()):
        if len(pairs) > 1:
            unmapped += [(s, f"one of {len(pairs)} Kite symbols for {isin} - refused") for s, _ in pairs]
            continue
        mapped.append((isin, pairs[0][0], pairs[0][1]))
    return mapped, sorted(unmapped)


# ---- candles ----------------------------------------------------------------------------------------------

def _number(value, what):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise KiteResponseError(f"{what} {value!r} is not a finite number")
    return float(value)


def read_candles(body, from_date, to_date):
    """([(trade_date, open, high, low, close, volume)], [(trade_date, kind, detail)]) of one day-candle answer
    (bytes): the candles kept and the candles set aside - or KiteResponseError for the whole answer."""
    try:
        answer = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise KiteResponseError("Kite's answer is not JSON") from None
    if not isinstance(answer, dict) or answer.get("status") != "success" or not isinstance(answer.get("data"), dict):
        raise KiteResponseError(f"Kite's answer is not a success: {str(answer)[:120]}")
    candles = answer["data"].get("candles")
    if not isinstance(candles, list):
        raise KiteResponseError("Kite's answer has no candle list")
    out, aside, last, doubled = [], [], None, set()
    for number, candle in enumerate(candles, 1):
        if not isinstance(candle, list) or len(candle) not in (6, 7):
            raise KiteResponseError(f"candle {number} is not [time, open, high, low, close, volume]")
        match = DAY_STAMP.match(str(candle[0]))
        if not match:
            raise KiteResponseError(f"candle {number} time {str(candle[0])[:30]!r} is not an India-time timestamp")
        day = strict_iso_date(match[1]).isoformat()
        if not from_date <= day <= to_date:
            raise KiteResponseError(f"candle {number} is dated {day}, outside {from_date} to {to_date}")
        if last is not None and day < last:
            raise KiteResponseError(f"candle {number} ({day}) goes back before {last}")
        if day == last:   # two candles for one day: both set aside, never chosen between
            doubled.add(day)
            continue
        last = day
        o, h, low, c = (_number(v, f"candle {number}") for v in candle[1:5])
        volume = candle[5]
        if isinstance(volume, float) and volume.is_integer():
            volume = int(volume)
        if isinstance(volume, bool) or not isinstance(volume, int) or volume < 0:
            raise KiteResponseError(f"candle {number} volume {volume!r} is not a whole number >= 0")
        if min(o, h, low, c) <= 0 or not (low <= min(o, c) and h >= max(o, c)):
            raise KiteResponseError(f"candle {number} ({day}) breaks low <= open, close <= high")
        if match[2] != "00:00:00":
            aside.append((day, "time_not_midnight", f"candle {number} stamped {match[2]}, not 00:00 - not a day candle"
                                                    " as documented"))
            continue
        out.append((day, o, h, low, c, volume))
    aside += [(day, "duplicate_day", "two candles for one day - both set aside") for day in sorted(doubled)]
    return [c for c in out if c[0] not in doubled], aside


def _listed(conn, isin):
    day = conn.execute("SELECT MIN(a.valid_from) FROM entity_aliases a WHERE a.isin = ? AND a.alias_type = 'nse_symbol'",
                       [isin]).fetchone()[0]
    return strict_iso_date(day).isoformat() if day else None


def listing_date(conn, isin):
    """The company's NSE listing date (kt-listing-1): the earliest start of its NSE symbol in the registry, which is
    NSE's EQUITY_L 'DATE OF LISTING'. KiteResponseError when the registry has none - nothing is asked then."""
    day = _listed(conn, isin)
    if day is None:
        raise KiteResponseError(f"{isin} has no NSE listing date in the registry - nothing asked ({LISTING_RULE})")
    return day


def first_day(conn, isin, backfill_from=BACKFILL_FROM):
    """The first day of a whole history: backfill_from or the company's NSE listing date, whichever is later."""
    return max(strict_iso_date(backfill_from).isoformat(), listing_date(conn, isin))


def plan_requests(conn, isin, last_day, backfill_from=BACKFILL_FROM):
    """[(from, to, reason)] for one company up to last_day, in chunks of under MAX_DAYS: the whole history from
    first_day if nothing is stored ('backfill'), otherwise from OVERLAP_DAYS before the last stored day ('daily')."""
    first = first_day(conn, isin, backfill_from)
    stored = conn.execute("SELECT MAX(c.trade_date) FROM kt_candles c WHERE c.isin = ?", [isin]).fetchone()[0]
    if stored:
        start = max(strict_iso_date(stored) - timedelta(days=OVERLAP_DAYS), strict_iso_date(first))
        return chunks(start.isoformat(), last_day, "daily")
    return chunks(first, last_day, "backfill")


def chunks(first, last, reason):
    start, end, out = strict_iso_date(first), strict_iso_date(last), []
    while start <= end:
        stop = min(start + timedelta(days=MAX_DAYS - 1), end)
        out.append((start.isoformat(), stop.isoformat(), reason))
        start = stop + timedelta(days=1)
    return out


def _fetches(conn, isin):
    """[(fetch_id, run_id, reason, retrieved_at)] of one company, oldest first."""
    return conn.execute("SELECT f.fetch_id, f.run_id, f.reason, f.retrieved_at FROM kt_fetches f WHERE f.isin = ?"
                        " ORDER BY f.retrieved_at, f.fetch_id", [isin]).fetchall()


def basis(fetches):
    """The fetch ids of the newest whole history among fetches (oldest first) - kt-basis-1: the 'backfill' or
    'readjusted' fetches of the run of the last such fetch, and every fetch after them. Days that only older fetches
    have belong to an earlier adjustment and are never mixed in. Empty when no whole history is among them."""
    starts = [i for i, f in enumerate(fetches) if f[2] in BASIS_REASONS]
    if not starts:
        return set()
    run = fetches[starts[-1]][1]
    first = min(i for i in starts if fetches[i][1] == run)
    return {f[0] for f in fetches[first:]}


def newest_values(conn, isin, days):
    """{trade_date: (open, high, low, close, volume)} of days in the newest whole history stored (kt-basis-1), each
    from its newest vintage."""
    if not days:
        return {}
    use = basis(_fetches(conn, isin))
    marks = ", ".join("?" * len(days))
    rows = conn.execute(
        f"SELECT c.trade_date, c.open, c.high, c.low, c.close, c.volume, c.fetch_id FROM kt_candles c"
        f" JOIN kt_fetches f ON f.fetch_id = c.fetch_id WHERE c.isin = ? AND c.trade_date IN ({marks})"
        f" ORDER BY f.retrieved_at, c.fetch_id", [isin, *days]).fetchall()
    return {r[0]: r[1:6] for r in rows if r[6] in use}   # later vintages overwrite earlier ones in the dict


def _differs(old, new):
    """True when two (open, high, low, close, volume) differ beyond half a paisa, or by any volume."""
    return any(abs(a - b) > PRICE_TOLERANCE for a, b in zip(new[:4], old[:4])) or new[4] != old[4]


def readjusted(conn, isin, candles):
    """True when an overlapping day differs from the newest stored vintage - the vendor re-adjusted the series."""
    stored = newest_values(conn, isin, [c[0] for c in candles])
    return any(day in stored and _differs(stored[day], values) for day, *values in candles)


# ---- storing ----------------------------------------------------------------------------------------------

def start_run(conn, instruments_listed, mapped, unmapped, instruments_body):
    get_source(conn, SOURCE_ID)

    def work(c):
        run_id = c.execute("INSERT INTO kt_runs (started_at, instruments_listed, instruments_mapped, instruments_sha256,"
                           " recorded_at) VALUES (?, ?, ?, ?, ?)",
                           [now_utc(), instruments_listed, len(mapped), hashlib.sha256(instruments_body).hexdigest(),
                            now_utc()]).lastrowid
        c.executemany("INSERT INTO kt_unmapped VALUES (?, ?, ?)", [(run_id, s, r) for s, r in unmapped])
        return run_id

    return run_in_transaction(conn, work)


def load_fetches(conn, run_id, isin, symbol, token, answers):
    """Store the checked answers of one company - [(from, to, body, retrieved_at, reason)] - each as a vintage with
    the candles it set aside, all in ONE transaction: a whole history is never half-stored. A 'daily' answer stores
    only the days not already in the newest whole history; its overlapping days must equal what is stored (else
    KiteResponseError - the history must be fetched again whole) and their number is kept as overlap_days.
    Returns [(fetch_id, candles stored, set aside, overlap_days)]."""
    prepared = []
    for from_date, to_date, body, retrieved_at, reason in answers:
        candles, aside = read_candles(body, from_date, to_date)
        overlap = 0
        if reason == "daily":
            stored = newest_values(conn, isin, [c[0] for c in candles])
            if any(c[0] in stored and _differs(stored[c[0]], c[1:]) for c in candles):
                raise KiteResponseError(f"{symbol}: a stored day changed in a daily answer - the history must be"
                                        " fetched again whole")
            overlap = sum(c[0] in stored for c in candles)
            candles = [c for c in candles if c[0] not in stored]
        retrieved = parse_timestamp(retrieved_at).astimezone(timezone.utc).isoformat()   # UTC: sorts as text
        prepared.append((from_date, to_date, body, retrieved, reason, candles, aside, overlap))

    def work(c):
        out = []
        for from_date, to_date, body, retrieved, reason, candles, aside, overlap in prepared:
            fetch_id = c.execute(
                "INSERT INTO kt_fetches (run_id, isin, tradingsymbol, instrument_token, from_date, to_date,"
                " retrieved_at, candles, reason, sha256, recorded_at, overlap_days)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [run_id, isin, symbol, token, from_date, to_date, retrieved, len(candles), reason,
                 hashlib.sha256(body).hexdigest(), now_utc(), overlap]).lastrowid
            c.executemany("INSERT INTO kt_candles VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                          [(fetch_id, isin, *candle) for candle in candles])
            c.executemany("INSERT INTO kt_problems VALUES (?, ?, ?, ?)", [(fetch_id, *problem) for problem in aside])
            out.append((fetch_id, len(candles), len(aside), overlap))
        return out

    return run_in_transaction(conn, work)


def load_fetch(conn, run_id, isin, symbol, token, from_date, to_date, body, retrieved_at, reason):
    """Store one checked answer as a vintage (load_fetches). Returns (fetch_id, candles stored, set aside)."""
    return load_fetches(conn, run_id, isin, symbol, token, [(from_date, to_date, body, retrieved_at, reason)])[0][:3]


def purge(conn):
    """Remove ALL Kite data at once (Kite terms 9(b), or a refusal by Zerodha): every Kite table is dropped and made
    again, empty. The schema version is unchanged. Returns the number of candles removed."""
    read = lambda name: (MIGRATIONS_DIR / name).read_text(encoding="utf-8-sig")  # noqa: E731
    down = "\n".join(read(f"{m}.down.sql") for m in reversed(MIGRATIONS))
    up = "\n".join(read(f"{m}.up.sql") for m in MIGRATIONS)
    removed = conn.execute("SELECT COUNT(*) FROM kt_candles").fetchone()[0]
    conn.execute("BEGIN")
    try:
        conn.executescript(down + "\n" + up)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return removed


# ---- reading ----------------------------------------------------------------------------------------------

def series(conn, isin, decision_time, claim=PitClaim.CURRENT_DECISION, start=None, end=None):
    """({trade_date: candle dict}, withheld): the days from the company's NSE listing date (kt-listing-1) in the
    newest whole history known at decision_time (kt-basis-1), each from its newest vintage known then. Under
    historical replay nothing is given - the vendor's adjusted values were not public as such - and the count of
    days withheld is returned. A company without a listing date in the registry gets nothing."""
    listed, fetches = _listed(conn, isin), _fetches(conn, isin)
    if listed is None or not fetches:
        return {}, 0
    state = {f[0]: disposition(claim, decision_time, f[3], None) for f in fetches}
    use = basis([f for f in fetches if state[f[0]] == Availability.ELIGIBLE])
    rows = conn.execute(
        "SELECT c.trade_date, c.open, c.high, c.low, c.close, c.volume, f.fetch_id, f.retrieved_at FROM kt_candles c"
        " JOIN kt_fetches f ON f.fetch_id = c.fetch_id WHERE c.isin = ? AND c.trade_date >= ? AND c.trade_date <= ?"
        " ORDER BY f.retrieved_at, f.fetch_id", [isin, max(start or listed, listed), end or "9999-99-99"]).fetchall()
    found, withheld = {}, set()
    for day, o, h, low, c, volume, fetch_id, retrieved in rows:
        if fetch_id in use:
            found[day] = {"open": o, "high": h, "low": low, "close": c, "volume": volume, "fetch_id": fetch_id,
                          "retrieved_at": retrieved}
        elif state[fetch_id] == Availability.AVAILABILITY_REVIEW:
            withheld.add(day)
    return found, len(withheld - set(found))
