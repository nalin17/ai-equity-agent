"""Fetching news from GDELT's DOC 2.0 API (ADR-005), SEBI's RSS feed (ADR-006), macro series
from FRED's API (ADR-008), India's macro statistics from MoSPI's API (ADR-009), three central
banks' official feeds and FRED's release calendar (ADR-010), and GDELT's bulk GKG files (ADR-013).

GKG files (ADR-013): on data.gdeltproject.org only lastupdate.txt and /gdeltv2/<slot>.gkg.csv.zip are asked for,
over https (GDELT lists http addresses, which only redirect - redirects stay refused). A slot is asked for only
when at least 75 minutes old: Google's cache keeps a 404 for up to an hour for a file asked for before upload, so
a 404 means 'not yet', never 'no news'. Any other refusal stops the run. The file is checked against GDELT's md5
when lastupdate.txt lists it; it is never kept - only its India-relevant rows are stored (gdelt_gkg.load_gkg).

Kite Connect (ADR-014): on api.kite.trade only POST /session/token, GET /instruments/NSE and GET
/instruments/historical/<token>/day are asked for, at most 3 historical requests a second (Kite's limit). The
owner's API key and secret are read only here, from KITE_API_KEY and KITE_API_SECRET; the owner logs in in their
own browser and pastes the redirect address; the request token, the access token (valid until 6 AM) and the
login answer (with the owner's name and email) live only in memory for one run - never in a file, table, log line
or message. The access token travels only in the Authorization header, never in an address.

This is the ONLY module in the project allowed to open a network connection, and it contacts
only the hosts in ALLOWED_HOSTS - on SEBI's site only the one feed address, SEBI_FEED, on each
central bank's site only its feed address in CENTRAL_BANK_FEEDS, and on
FRED's and MoSPI's only the addresses in FRED_PATHS and MOSPI_PATHS. NSE data is never fetched: NSE's terms forbid it
(ADR-004). GDELT's terms allow any use, with citation, and GDELT asks callers to space their
requests. SEBI's feed asks readers to wait 60 minutes between reads; a read sooner is refused
before anything is sent, and the central banks' feeds are read no more often. FRED allows 120 requests a minute with the owner's own key. MoSPI
needs no key; its server only accepts the old TLS option 'legacy renegotiation', which is
switched on for that one host - certificates and host names are always checked, for every host.
The ECB's certificate chains to a public root (Sectigo Public Server Authentication Root E46, in
Mozilla's list of trusted roots) that Windows may not have loaded; that one root is added for that
one host, after its published fingerprint is checked (ADR-010).

The FRED key (4G rule 5) is read only here, from the environment variable FRED_API_KEY on the
owner's computer. It goes into the address of each FRED request and nowhere else: never into a
stored file or table, a log line or an error message. An answer that contains it is not stored.

Rules:
  - Requests are spaced at least MIN_INTERVAL seconds apart. When GDELT refuses (HTTP 429, or its
    'Please limit requests' notice with HTTP 200) the fetcher waits longer and tries again; after
    the last wait it gives up, nothing is stored, and it asks GDELT nothing more in that run - on
    02/03-Oct-2026 GDELT refused one computer for over an hour, and asking again only prolongs
    that. Redirects are never followed, so no other host can be reached.
  - Every response that is used is saved in data/fetched and kept as a raw file before it is
    read (gdelt_news.load_response).
  - GDELT returns at most 250 articles. A full response may be cut short, so it is not used: its
    window is split in two and both halves are fetched. A window too short to split is stored and
    recorded as incomplete (4E).
  - GDELT's DOC API searches only the last 3 months; an older window is refused.
  - Article links are never opened.
"""
import hashlib
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from data_quality.trust_chain import NoDataError
from ingestion.gdelt_gkg import MIN_AGE as GKG_MIN_AGE, SLOT as GKG_SLOT, GkgFileError, file_name_for, load_gkg
from ingestion.gdelt_gkg import read_lastupdate, slot_of
from ingestion.gdelt_news import MAX_ARTICLES, RATE_LIMIT_NOTICE, load_response, news_names, read_response
from ingestion.india_macro import API_PATHS as MOSPI_DATASET_PATHS, MAX_PAGES, MospiResponseError, load_mospi_pages
from ingestion.india_macro import page_params, read_page
from ingestion.kite_prices import KiteResponseError, load_fetches, map_instruments, plan_requests, read_candles
from ingestion.kite_prices import chunks, first_day, read_instruments, readjusted, start_run
from ingestion.macro_context import load_fred_answers, read_observations, read_series_meta, request_for, series_info
from ingestion.macro_events import calendar_request, load_feed as load_event_feed, load_release_dates
from ingestion.macro_events import read_feed as read_event_feed, read_release_dates
from ingestion.sebi_releases import load_feed, read_feed
from provenance.availability import parse_timestamp
from provenance.raw_store import ArtifactError

ALLOWED_HOSTS = frozenset({"api.gdeltproject.org", "www.sebi.gov.in", "api.stlouisfed.org", "api.mospi.gov.in",
                           "www.federalreserve.gov", "www.ecb.europa.eu", "www.boj.or.jp", "data.gdeltproject.org",
                           "api.kite.trade"})
KITE_HOST = "api.kite.trade"
KITE_API = "https://api.kite.trade"
KITE_SESSION = KITE_API + "/session/token"
KITE_INSTRUMENTS = KITE_API + "/instruments/NSE"
KITE_HISTORICAL = re.compile(r"^/instruments/historical/\d+/day$")
KITE_HISTORY_KEYS = ("from", "to", "continuous", "oi")
KITE_KEY_VARIABLE, KITE_SECRET_VARIABLE = "KITE_API_KEY", "KITE_API_SECRET"
KITE_CREDENTIAL = re.compile(r"^[A-Za-z0-9]{8,64}$")
KITE_INTERVAL = 0.35          # seconds between requests: Kite allows 3 historical requests a second
KITE_DAY_CLOSES = 18          # India-time hour after which today's day candle is final enough to keep
KITE_RETRY_WAITS = (5, 20, 60)   # seconds before asking a download again after the connection dropped
KITE_TRANSIENT = frozenset({500, 502, 503, 504})   # server errors asked again like a dropped connection (22-Nov: 502)
GKG_HOST = "data.gdeltproject.org"
GKG_BASE = "https://data.gdeltproject.org/gdeltv2/"
GKG_LASTUPDATE = GKG_BASE + "lastupdate.txt"     # with GKG files, the only addresses on this host (ADR-013)
GKG_PATH = re.compile(r"^/gdeltv2/\d{14}\.gkg\.csv\.zip$")
GKG_INTERVAL = 2.0                               # seconds between GKG requests (no published limit)
GKG_MAX_FILES = 96                               # files per run: one day, about 0.4 GB
GKG_FIRST = timedelta(hours=24)                  # the first run reads the last day
GKG_LOOKBACK = timedelta(days=7)                 # later runs fill unread slots of the last week by default
SEBI_FEED = "https://www.sebi.gov.in/sebirss.xml"   # the only address on SEBI's site ever asked for
CENTRAL_BANK_FEEDS = {   # the only address on each central bank's site ever asked for (ADR-010)
    "fed_monetary_feed": "https://www.federalreserve.gov/feeds/press_monetary.xml",
    "ecb_press_feed": "https://www.ecb.europa.eu/rss/press.html",
    "boj_whatsnew_feed": "https://www.boj.or.jp/en/rss/whatsnew.xml",
}
FEED_OF_HOST = {urllib.parse.urlsplit(url).hostname: url for url in CENTRAL_BANK_FEEDS.values()}
FEED_WAIT = timedelta(minutes=60)                # a central bank's feed is read at most once an hour
ECB_HOST = "www.ecb.europa.eu"
SECTIGO_E46_SHA256 = "C90F26F0FB1B4018B22227519B5CA2B53E2CA5B3BE5CF18EFE1BEF47380C5383"   # Mozilla's CA list
SECTIGO_E46_PEM = """-----BEGIN CERTIFICATE-----
MIICOjCCAcGgAwIBAgIQQvLM2htpN0RfFf51KBC49DAKBggqhkjOPQQDAzBfMQsw
CQYDVQQGEwJHQjEYMBYGA1UEChMPU2VjdGlnbyBMaW1pdGVkMTYwNAYDVQQDEy1T
ZWN0aWdvIFB1YmxpYyBTZXJ2ZXIgQXV0aGVudGljYXRpb24gUm9vdCBFNDYwHhcN
MjEwMzIyMDAwMDAwWhcNNDYwMzIxMjM1OTU5WjBfMQswCQYDVQQGEwJHQjEYMBYG
A1UEChMPU2VjdGlnbyBMaW1pdGVkMTYwNAYDVQQDEy1TZWN0aWdvIFB1YmxpYyBT
ZXJ2ZXIgQXV0aGVudGljYXRpb24gUm9vdCBFNDYwdjAQBgcqhkjOPQIBBgUrgQQA
IgNiAAR2+pmpbiDt+dd34wc7qNs9Xzjoq1WmVk/WSOrsfy2qw7LFeeyZYX8QeccC
WvkEN/U0NSt3zn8gj1KjAIns1aeibVvjS5KToID1AZTc8GgHHs3u/iVStSBDHBv+
6xnOQ6OjQjBAMB0GA1UdDgQWBBTRItpMWfFLXyY4qp3W7usNw/upYTAOBgNVHQ8B
Af8EBAMCAYYwDwYDVR0TAQH/BAUwAwEB/zAKBggqhkjOPQQDAwNnADBkAjAn7qRa
qCG76UeXlImldCBteU/IvZNeWBj7LRoAasm4PdCkT0RHlAFWovgzJQxC36oCMB3q
4S6ILuH5px0CMk7yn2xVdOOurvulGu7t0vzCAxHrRVxgED1cf5kDW21USAGKcw==
-----END CERTIFICATE-----
"""
FRED_API = "https://api.stlouisfed.org/fred/"
FRED_PATHS = frozenset({"/fred/series/observations", "/fred/series",   # the only addresses on FRED's site
                        "/fred/release/dates"})
FRED_KEY_VARIABLE = "FRED_API_KEY"
FRED_KEY_SHAPE = re.compile(r"^[a-z0-9]{32}$")   # FRED: a 32-character lower-case alphanumeric string
FRED_INTERVAL = 1.0                              # seconds between FRED requests (FRED allows 120 a minute)
MOSPI_HOST = "api.mospi.gov.in"
MOSPI_API = "https://api.mospi.gov.in"
MOSPI_PATHS = frozenset(MOSPI_DATASET_PATHS.values())   # the only addresses on MoSPI's site (ADR-009)
MOSPI_INTERVAL = 3.0                             # seconds between MoSPI requests (no published limit)
SEBI_WAIT = timedelta(minutes=60)                   # the feed's own time-to-live (ttl 60)
API = "https://api.gdeltproject.org/api/v2/doc/doc"
USER_AGENT = "ai-equity-agent/1.0 (personal research, non-commercial)"
MIN_INTERVAL = 20.0                    # seconds between requests (GDELT asks for at least 5; it refuses in waves)
REFUSAL_WAITS = (60, 180, 300)         # seconds to wait after each refusal before trying again
TIMEOUT = 60
SEARCH_WINDOW = timedelta(days=90)     # GDELT's DOC API searches the last 3 months
MIN_SPLIT = timedelta(hours=1)
FIRST_FETCH = timedelta(days=7)
OVERLAP = timedelta(days=1)


class FetchError(Exception):
    """GDELT could not be used for this request. Nothing was stored."""


class RateLimited(FetchError):
    """GDELT kept refusing; the fetcher asks nothing more in this run. Nothing was stored."""


class TooSoon(FetchError):
    """The feed was read less than its waiting time ago. Nothing was sent."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None   # a redirect becomes an error: no host outside ALLOWED_HOSTS is ever reached


def _shown(url):
    """An address as it may appear in a message: without its query, which may hold a key."""
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"[:80]


def _check_host(url):
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname
    if host not in ALLOWED_HOSTS or parts.scheme != "https":
        raise FetchError(f"{_shown(url)!r} is not an allowed host (ADR-005, ADR-006, ADR-008)")
    if host == "www.sebi.gov.in" and url != SEBI_FEED:
        raise FetchError(f"{_shown(url)!r} is not an allowed address: only SEBI's feed is read (ADR-006)")
    if host in FEED_OF_HOST and url != FEED_OF_HOST[host]:
        raise FetchError(f"{_shown(url)!r} is not an allowed address: only the central bank's feed is read (ADR-010)")
    if host == "api.stlouisfed.org" and (parts.path not in FRED_PATHS or parts.fragment or parts.netloc != host):
        raise FetchError(f"{_shown(url)!r} is not an allowed address: only FRED's series, observations and release"
                         " dates are read (ADR-008, ADR-010)")
    if host == MOSPI_HOST and (parts.path not in MOSPI_PATHS or parts.fragment or parts.netloc != host):
        raise FetchError(f"{_shown(url)!r} is not an allowed address: only MoSPI's CPI, IIP and national accounts"
                         " data are read (ADR-009)")
    if host == GKG_HOST and (parts.netloc != host or parts.query or parts.fragment
                             or (url != GKG_LASTUPDATE and not GKG_PATH.match(parts.path))):
        raise FetchError(f"{_shown(url)!r} is not an allowed address: only GDELT's lastupdate.txt and GKG files are"
                         " read (ADR-013)")
    if host == KITE_HOST:
        keys = [k for k, _ in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)]
        history = KITE_HISTORICAL.match(parts.path) and set(keys) <= set(KITE_HISTORY_KEYS) and len(keys) == len(set(keys))
        plain = url in (KITE_SESSION, KITE_INSTRUMENTS)
        if parts.netloc != host or parts.fragment or not (plain or history):
            raise FetchError(f"{_shown(url)!r} is not an allowed address: only Kite's session, NSE instrument list and"
                             " daily history are asked for (ADR-014)")


def ecb_root():
    """The one extra root used for the ECB only, after checking it against its published fingerprint."""
    if hashlib.sha256(ssl.PEM_cert_to_DER_cert(SECTIGO_E46_PEM)).hexdigest().upper() != SECTIGO_E46_SHA256:
        raise FetchError("The stored root certificate for the ECB does not match its published fingerprint - nothing"
                         " sent (ADR-010)")
    return SECTIGO_E46_PEM


def tls_context(host):
    """Certificates and host names are always checked. MoSPI's server accepts only legacy renegotiation, so
    that one option is switched on for that one host (ADR-009). The ECB's root is added for the ECB only
    (ADR-010)."""
    context = ssl.create_default_context()
    if host == MOSPI_HOST:
        context.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
    if host == ECB_HOST:
        context.load_verify_locations(cadata=ecb_root())
    return context


def http_get(url):
    """(HTTP status, body) of a GET."""
    return http_request(url)


def http_request(url, method="GET", headers=None, data=None):
    """(HTTP status, body). The only network call in the project."""
    _check_host(url)
    host = urllib.parse.urlsplit(url).hostname
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=tls_context(host)))
    request = urllib.request.Request(url, data=data, method=method, headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise FetchError(f"{urllib.parse.urlsplit(url).hostname} could not be reached: {e}") from None


def query_for(names):
    """GDELT search text for a company's news names: each name as an exact phrase."""
    quoted = [f'"{name}"' for name in sorted(names)]
    return quoted[0] if len(quoted) == 1 else "(" + " OR ".join(quoted) + ")"


def request_url(query, start, end):
    params = {"query": query, "mode": "artlist", "format": "json", "maxrecords": str(MAX_ARTICLES),
              "sort": "datedesc", "startdatetime": start.strftime("%Y%m%d%H%M%S"),
              "enddatetime": end.strftime("%Y%m%d%H%M%S")}
    url = API + "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    _check_host(url)
    return url


class Fetcher:
    """Makes GDELT requests no closer together than MIN_INTERVAL, waiting longer after refusals."""

    def __init__(self, get=http_get, sleep=time.sleep, clock=time.monotonic,
                 now=lambda: datetime.now(timezone.utc), on_wait=None):
        self.get, self.sleep, self.clock, self.now = get, sleep, clock, now
        self.on_wait = on_wait or (lambda seconds, reason: None)
        self.last = None
        self.requests = self.refusals = 0
        self.gave_up = False

    def fetch(self, url):
        """(body, retrieved_at) of one successful response, or FetchError."""
        if self.gave_up:
            raise RateLimited("GDELT kept refusing earlier in this run, so it was not asked again - nothing"
                              " stored; try again later")
        for wait in (0,) + REFUSAL_WAITS:
            if wait:
                self.on_wait(wait, "GDELT refused the last request (rate limit)")
                self.sleep(wait)
            if self.last is not None and self.clock() - self.last < MIN_INTERVAL:
                gap = MIN_INTERVAL - (self.clock() - self.last)
                self.on_wait(gap, "spacing requests as GDELT asks")
                self.sleep(gap)
            self.last = self.clock()
            self.requests += 1
            status, body = self.get(url)
            retrieved = self.now()
            if status == 429 or body.lstrip().startswith(RATE_LIMIT_NOTICE.encode()):
                self.refusals += 1
                continue
            if status != 200:
                raise FetchError(f"GDELT answered HTTP {status} - nothing stored")
            return body, retrieved
        self.gave_up = True
        raise RateLimited(f"GDELT refused {len(REFUSAL_WAITS) + 1} requests in a row (rate limit) - nothing"
                          " stored; try again later")


def default_window(conn, isin, now):
    """From a day before the end of the last stored window (or FIRST_FETCH back), to now."""
    last = conn.execute("SELECT MAX(window_end) FROM nw_responses WHERE isin = ?", [isin]).fetchone()[0]
    start = parse_timestamp(last) - OVERLAP if last else now - FIRST_FETCH
    return max(start, now - SEARCH_WINDOW + timedelta(hours=1)), now


def fetch_company(conn, fetcher, isin, symbol, start, end, out_dir, raw_dir=None):
    """Fetch and store one company's news for [start, end]. Returns a list of reports, one per window."""
    names = [name for isin_, name, _, valid_to in news_names(conn) if isin_ == isin and valid_to is None]
    if not names:
        raise FetchError(f"{symbol} has no news names - add it to config/news_names.yaml")
    now = fetcher.now()
    if start < now - SEARCH_WINDOW:
        raise FetchError("GDELT searches only the last 3 months - choose a later start")
    if not start < end <= now:
        raise FetchError("The window must end after it starts, and not in the future")
    start, end = start.replace(microsecond=0), end.replace(microsecond=0)
    reports = []
    _fetch_window(conn, fetcher, isin, symbol, query_for(names), start, end, Path(out_dir), raw_dir, reports)
    return reports


def _fetch_window(conn, fetcher, isin, symbol, query, start, end, out_dir, raw_dir, reports):
    body, retrieved = fetcher.fetch(request_url(query, start, end))
    window = f"{start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC"
    try:
        articles = read_response(body)
    except NoDataError:
        reports.append({"window": window, "articles": 0, "note": "no articles in this window - nothing stored"})
        return
    if len(articles) >= MAX_ARTICLES and end - start >= 2 * MIN_SPLIT:
        middle = start + (end - start) / 2
        middle = middle.replace(microsecond=0)
        _fetch_window(conn, fetcher, isin, symbol, query, start, middle, out_dir, raw_dir, reports)
        _fetch_window(conn, fetcher, isin, symbol, query, middle, end, out_dir, raw_dir, reports)
        return
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"gdelt_{symbol}_{start:%Y%m%d%H%M%S}_{end:%Y%m%d%H%M%S}.json"
    if path.exists() and path.read_bytes() != body:
        path = path.with_name(f"{path.stem}__{hashlib.sha256(body).hexdigest()[:8]}.json")
    path.write_bytes(body)
    try:
        report = load_response(conn, path, isin, query, start, end, retrieved, raw_dir=raw_dir)
    except ArtifactError:
        report = {"articles": len(articles), "note": "identical to a response already stored - nothing new"}
    reports.append({"window": window, **{k: v for k, v in report.items() if k != "problems"},
                    "problems": report.get("problems", [])})


def fetch_sebi(conn, out_dir, get=http_get, now=lambda: datetime.now(timezone.utc), raw_dir=None):
    """Read SEBI's feed once and store its releases (ADR-006). Returns the load report."""
    last = conn.execute("SELECT MAX(a.retrieved_at) FROM sb_reads r JOIN raw_artifacts a"
                        " ON a.artifact_id = r.artifact_id").fetchone()[0]
    if last and now() - parse_timestamp(last) < SEBI_WAIT:
        raise FetchError(f"SEBI's feed was last read at {last[:16]} UTC and asks readers to wait"
                         f" {SEBI_WAIT.seconds // 60} minutes between reads - try again later; nothing sent")
    status, body = get(SEBI_FEED)
    retrieved = now()
    if status != 200:
        raise FetchError(f"SEBI answered HTTP {status} - nothing stored")
    items = read_feed(body)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"sebi_{retrieved:%Y%m%d%H%M%S}.xml"
    path.write_bytes(body)
    try:
        return load_feed(conn, path, retrieved, raw_dir=raw_dir)
    except ArtifactError:
        return {"items": len(items), "note": "identical to a read already stored - nothing new", "problems": []}


# ---- FRED (ADR-008) ------------------------------------------------------------------------

def fred_key(environ=None):
    """The owner's FRED key from the environment, or FetchError. The key itself is never shown."""
    key = (os.environ if environ is None else environ).get(FRED_KEY_VARIABLE, "").strip()
    if not FRED_KEY_SHAPE.match(key):
        raise FetchError(f"{FRED_KEY_VARIABLE} is not set, or is not 32 lower-case letters and digits - set it on"
                         " this computer as described in docs/decisions/ADR-008; nothing was sent")
    return key


def fred_url(path, params, key):
    url = FRED_API + path + "?" + urllib.parse.urlencode({**params, "file_type": "json", "api_key": key})
    _check_host(url)
    return url


def _fred_message(body):
    """FRED's own message from an error answer, if it gave one."""
    try:
        return str(json.loads(body.decode("utf-8")).get("error_message"))[:200]
    except (UnicodeDecodeError, ValueError, AttributeError):
        return "no readable message"


class FredClient:
    """Asks FRED with the owner's key, no closer together than FRED_INTERVAL. The key appears only in
    request addresses: every message leaving here is scrubbed of it."""

    def __init__(self, key, get=http_get, sleep=time.sleep, clock=time.monotonic,
                 now=lambda: datetime.now(timezone.utc)):
        self.key, self.get, self.sleep, self.clock, self.now = key, get, sleep, clock, now
        self.last = None
        self.requests = 0
        self.gave_up = False

    def _scrub(self, text):
        return str(text).replace(self.key, "<key>")

    def fetch(self, path, params):
        """(body, retrieved_at) of one answer with HTTP 200, or FetchError."""
        if self.gave_up:
            raise RateLimited("FRED asked to slow down earlier in this run, so it was not asked again - nothing"
                              " stored; try again later")
        if self.last is not None and self.clock() - self.last < FRED_INTERVAL:
            self.sleep(FRED_INTERVAL - (self.clock() - self.last))
        self.last = self.clock()
        self.requests += 1
        try:
            status, body = self.get(fred_url(path, params, self.key))
        except Exception as e:  # every failure leaves here without the key
            raise FetchError(self._scrub(f"FRED could not be asked: {e}")) from None
        retrieved = self.now()
        if self.key.encode() in body:
            raise FetchError("FRED's answer contained the key - it was not stored")
        if status == 429:
            self.gave_up = True
            raise RateLimited("FRED asked to slow down (HTTP 429) - nothing stored, and FRED is not asked again in"
                              " this run; try again later")
        if status != 200:
            raise FetchError(self._scrub(f"FRED answered HTTP {status}: {_fred_message(body)} - nothing stored"))
        return body, retrieved


def _free_path(path, body):
    if path.exists() and path.read_bytes() != body:
        return path.with_name(f"{path.stem}__{hashlib.sha256(body).hexdigest()[:8]}{path.suffix}")
    return path


def fetch_macro_series(conn, client, series_id, out_dir, raw_dir=None, full=False):
    """Fetch one registered series from FRED and store what is new (ADR-008). Returns the load report.
    The observations are asked for first and the series description right after, so FRED's stated
    last update of the series covers every value in the answer. Nothing is written until both
    answers have been checked."""
    asked, describe = request_for(conn, series_id, client.now().date(), full=full)
    obs_body, obs_at = client.fetch("series/observations", asked)
    rows = read_observations(obs_body, asked)
    meta_body, meta_at = client.fetch("series", describe)
    read_series_meta(meta_body, series_info(conn, series_id), meta_at)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = f"fred_{series_id}_{obs_at:%Y%m%d%H%M%S}"
    obs_path = _free_path(out_dir / f"{stamp}_observations.json", obs_body)
    meta_path = _free_path(out_dir / f"{stamp}_series.json", meta_body)
    obs_path.write_bytes(obs_body)
    meta_path.write_bytes(meta_body)
    try:
        return load_fred_answers(conn, series_id, obs_path, obs_at, meta_path, meta_at, asked, raw_dir=raw_dir)
    except ArtifactError:
        return {"rows": len(rows), "note": "identical to an answer already stored - nothing new", "problems": []}


# ---- MoSPI (ADR-009) -----------------------------------------------------------------------

def mospi_url(dataset, params):
    url = MOSPI_API + MOSPI_DATASET_PATHS[dataset] + "?" + urllib.parse.urlencode(params)
    _check_host(url)
    return url


class MospiClient:
    """Asks MoSPI's API, no closer together than MOSPI_INTERVAL; stops asking after HTTP 429."""

    def __init__(self, get=http_get, sleep=time.sleep, clock=time.monotonic,
                 now=lambda: datetime.now(timezone.utc)):
        self.get, self.sleep, self.clock, self.now = get, sleep, clock, now
        self.last = None
        self.requests = 0
        self.gave_up = False

    def fetch(self, dataset, params):
        """(body, retrieved_at) of one answer with HTTP 200, or FetchError."""
        if self.gave_up:
            raise RateLimited("MoSPI asked to slow down earlier in this run, so it was not asked again - nothing"
                              " stored; try again later")
        if self.last is not None and self.clock() - self.last < MOSPI_INTERVAL:
            self.sleep(MOSPI_INTERVAL - (self.clock() - self.last))
        self.last = self.clock()
        self.requests += 1
        status, body = self.get(mospi_url(dataset, params))
        retrieved = self.now()
        if status == 429:
            self.gave_up = True
            raise RateLimited("MoSPI asked to slow down (HTTP 429) - nothing stored, and MoSPI is not asked again in"
                              " this run; try again later")
        if status != 200:
            raise FetchError(f"MoSPI answered HTTP {status} - nothing stored")
        return body, retrieved


def fetch_india_request(conn, client, dataset, request, out_dir, raw_dir=None):
    """Fetch every page of one MoSPI request and store what is new (ADR-009). Returns the load report.
    Every page is checked before anything is written."""
    bodies = []
    while True:
        page = len(bodies) + 1
        body, retrieved = client.fetch(dataset, page_params(request, page))
        _, meta = read_page(body, page)
        if meta["totalPages"] > MAX_PAGES:
            raise MospiResponseError(f"MoSPI states {meta['totalPages']} pages, more than the {MAX_PAGES} allowed - refused")
        bodies.append((body, retrieved))
        if page >= meta["totalPages"]:
            break
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()[:8]
    pages = []
    for number, (body, retrieved) in enumerate(bodies, 1):
        path = _free_path(out_dir / f"mospi_{dataset}_{key}_{bodies[0][1]:%Y%m%d%H%M%S}_p{number}.json", body)
        path.write_bytes(body)
        pages.append((path, retrieved))
    try:
        return load_mospi_pages(conn, dataset, request, pages, raw_dir=raw_dir)
    except ArtifactError:
        return {"pages": len(pages), "note": "identical to answers already stored - nothing new", "problems": []}


# ---- central banks' feeds and FRED's release calendar (ADR-010) ------------------------------------

def fetch_central_bank(conn, source_id, out_dir, get=http_get, now=lambda: datetime.now(timezone.utc), raw_dir=None):
    """Read one central bank's official feed once and store its items (ADR-010). Returns the load report.
    The feed is checked before anything is written."""
    if source_id not in CENTRAL_BANK_FEEDS:
        raise FetchError(f"{source_id!r} is not a declared central-bank feed (ADR-010)")
    last = conn.execute("SELECT MAX(a.retrieved_at) FROM me_reads r JOIN raw_artifacts a ON a.artifact_id = r.artifact_id"
                        " WHERE r.source_id = ?", [source_id]).fetchone()[0]
    if last and now() - parse_timestamp(last) < FEED_WAIT:
        raise TooSoon(f"{source_id} was last read at {last[:16]} UTC; it is read at most once every"
                      f" {FEED_WAIT.seconds // 60} minutes - nothing sent")
    status, body = get(CENTRAL_BANK_FEEDS[source_id])
    retrieved = now()
    if status != 200:
        raise FetchError(f"{source_id} answered HTTP {status} - nothing stored")
    items = read_event_feed(body)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = _free_path(out_dir / f"{source_id}_{retrieved:%Y%m%d%H%M%S}.xml", body)
    path.write_bytes(body)
    try:
        return load_event_feed(conn, source_id, path, retrieved, raw_dir=raw_dir)
    except ArtifactError:
        return {"items": len(items), "note": "identical to a read already stored - nothing new", "problems": []}


def fetch_release_calendar(conn, client, release_id, out_dir, raw_dir=None):
    """Read FRED's calendar for one declared release with the owner's key and store it (ADR-010). Returns
    the load report. The answer is checked before anything is written."""
    body, retrieved = client.fetch("release/dates", calendar_request(release_id))
    dates = read_release_dates(body, release_id)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = _free_path(out_dir / f"fredcal_{release_id}_{retrieved:%Y%m%d%H%M%S}.json", body)
    path.write_bytes(body)
    try:
        return load_release_dates(conn, release_id, path, retrieved, raw_dir=raw_dir)
    except ArtifactError:
        return {"dates_listed": len(dates), "note": "identical to an answer already stored - nothing new",
                "problems": []}


# ---- GDELT's GKG files (ADR-013) ---------------------------------------------------------------------

class GkgClient:
    """Asks data.gdeltproject.org no closer together than GKG_INTERVAL. HTTP 200 and 404 (not yet published) are
    answers; any other status stops the run - nothing more is asked."""

    def __init__(self, get=http_get, sleep=time.sleep, clock=time.monotonic,
                 now=lambda: datetime.now(timezone.utc)):
        self.get, self.sleep, self.clock, self.now = get, sleep, clock, now
        self.last = None
        self.requests = 0
        self.gave_up = False

    def fetch(self, url):
        """(status, body, retrieved_at) with status 200 or 404, or FetchError."""
        if self.gave_up:
            raise RateLimited("GDELT refused earlier in this run, so it was not asked again - try again later")
        if self.last is not None and self.clock() - self.last < GKG_INTERVAL:
            self.sleep(GKG_INTERVAL - (self.clock() - self.last))
        self.last = self.clock()
        self.requests += 1
        status, body = self.get(url)
        retrieved = self.now()
        if status not in (200, 404):
            self.gave_up = True
            raise (RateLimited if status == 429 else FetchError)(
                f"GDELT answered HTTP {status} for {_shown(url)} - stopped; nothing more asked in this run")
        return status, body, retrieved


def _slot_floor(moment):
    moment = moment.astimezone(timezone.utc).replace(second=0, microsecond=0)
    return moment.replace(minute=moment.minute - moment.minute % 15)


def gkg_slots(conn, now, start=None, newest=None):
    """The 15-minute slots to ask for, oldest first: those not read yet from start to the newest slot at least
    75 minutes old (and not after the newest GDELT lists). Without start: the last day on the first run, later
    from the first slot read, but no further back than a week."""
    latest = _slot_floor(now - GKG_MIN_AGE)
    if newest is not None:
        latest = min(latest, newest)
    if start is None:
        first = conn.execute("SELECT MIN(slot_at) FROM gk_files").fetchone()[0]
        start = now - GKG_FIRST if first is None else max(parse_timestamp(first), now - GKG_LOOKBACK)
    slot = _slot_floor(start)
    if slot < start.astimezone(timezone.utc):
        slot += GKG_SLOT
    stored = {r[0] for r in conn.execute("SELECT slot_at FROM gk_files WHERE slot_at >= ?", [slot.isoformat()])}
    due = []
    while slot <= latest:
        if slot.isoformat() not in stored:
            due.append(slot)
        slot += GKG_SLOT
    return due


def fetch_gkg(conn, client, start=None, max_files=GKG_MAX_FILES):
    """Read GDELT's lastupdate.txt, then the GKG files of the slots due (oldest first, at most max_files), storing
    each file's India-relevant rows (ADR-013). A refused file stores nothing and the run goes on; a refusal by
    GDELT stops the run. Returns a report."""
    status, body, _ = client.fetch(GKG_LASTUPDATE)
    if status != 200:
        raise FetchError(f"GDELT's lastupdate.txt answered HTTP {status} - nothing asked further")
    listed = read_lastupdate(body)
    newest = max(slot_of(name) for name in listed)
    due = gkg_slots(conn, client.now(), start, newest)
    report = {"due": len(due), "asked": 0, "read": 0, "kept": 0, "already_read": 0, "not_yet": [], "refused": [],
              "megabytes": 0.0, "left": max(0, len(due) - max_files), "problems": []}
    for slot in due[:max_files]:
        name = file_name_for(slot)
        status, body, retrieved = client.fetch(GKG_BASE + name)
        report["asked"] += 1
        if status == 404:
            report["not_yet"].append(name)
            continue
        report["megabytes"] += len(body) / 1e6
        try:
            result = load_gkg(conn, name, body, retrieved, md5_listed=listed[name][1] if name in listed else None)
        except GkgFileError as e:
            report["refused"].append(f"{name}: {e}")
            continue
        if "note" in result:
            report["already_read"] += 1
            continue
        report["read"] += 1
        report["kept"] += result["kept"]
        report["problems"] += result["problems"]
    report["megabytes"] = round(report["megabytes"], 1)
    return report


# ---- Zerodha Kite Connect (ADR-014) -------------------------------------------------------------------------

def kite_credentials(environ=None):
    """(api_key, api_secret) from the owner's environment, or FetchError. Neither is ever shown."""
    env = os.environ if environ is None else environ
    key, secret = env.get(KITE_KEY_VARIABLE, "").strip(), env.get(KITE_SECRET_VARIABLE, "").strip()
    if not KITE_CREDENTIAL.match(key) or not KITE_CREDENTIAL.match(secret):
        raise FetchError(f"{KITE_KEY_VARIABLE} and {KITE_SECRET_VARIABLE} must both be set on this computer (letters and"
                         " digits) - see docs/decisions/ADR-014; nothing was sent")
    return key, secret


def kite_request_token(pasted):
    """The request_token from what the owner pasted: the whole redirect address, or the token alone."""
    text = (pasted or "").strip()
    if "?" in text:
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(text).query))
        if query.get("status") not in (None, "success"):
            raise FetchError("the login did not succeed (the address says status is not success) - log in again")
        text = query.get("request_token", "")
    if not KITE_CREDENTIAL.match(text):
        raise FetchError("no request_token found - paste the whole address the browser shows after logging in")
    return text


class KiteClient:
    """Kite Connect with the owner's key, spaced KITE_INTERVAL apart. The secret, the request token and the access
    token appear only in the checksum, the form body and the Authorization header; every message leaving here is
    scrubbed of them. Any refusal stops the run - nothing more is asked. A dropped connection (no answer at all) is
    not a refusal: a download is asked again after KITE_RETRY_WAITS, then the run stops; the login is never repeated
    (its request token works once). Found on 22-Nov-2026: the owner's connection was reset after about 2 minutes."""

    def __init__(self, api_key, api_secret, request=http_request, sleep=time.sleep, clock=time.monotonic,
                 now=lambda: datetime.now(timezone.utc), on_wait=None):
        self.key, self._secret, self._token = api_key, api_secret, None
        self.request, self.sleep, self.clock, self.now = request, sleep, clock, now
        self.on_wait = on_wait or (lambda seconds, reason: None)
        self.last = None
        self.requests = self.retries = 0
        self.gave_up = False
        self._hidden = [api_secret]

    def _scrub(self, text):
        text = str(text)
        for secret in self._hidden:
            if secret:
                text = text.replace(secret, "<hidden>")
        return text

    def _send(self, url, method="GET", data=None):
        if self.gave_up:
            raise RateLimited("Kite refused earlier in this run, so it was not asked again - run fetch-kite later")
        headers = {"X-Kite-Version": "3"}
        if self._token:
            headers["Authorization"] = f"token {self.key}:{self._token}"
        waits = (0,) + (KITE_RETRY_WAITS if method == "GET" else ())
        why = "the connection to Kite dropped"
        for attempt, wait in enumerate(waits):
            if wait:
                self.on_wait(wait, why)
                self.sleep(wait)
            if self.last is not None and self.clock() - self.last < KITE_INTERVAL:
                self.sleep(KITE_INTERVAL - (self.clock() - self.last))
            self.last = self.clock()
            self.requests += 1
            try:
                status, body = self.request(url, method=method, headers=headers, data=data)
            except Exception as e:  # every failure leaves here without a secret
                if attempt == len(waits) - 1:
                    self.gave_up = True
                    raise FetchError(self._scrub(f"Kite could not be asked ({attempt + 1} tries): {e}")) from None
                self.retries += 1
                why = "the connection to Kite dropped"
                continue
            if status in KITE_TRANSIENT and attempt < len(waits) - 1:   # Kite's gateway, not a refusal
                self.retries += 1
                why = f"Kite's server answered HTTP {status} (a temporary error)"
                continue
            break
        retrieved = self.now()
        if status != 200:
            self.gave_up = True
            if status == 403:
                raise FetchError("Kite says the login is no longer valid (it ends at 6 AM) - run fetch-kite again and log"
                                 " in; nothing more was asked")
            raise (RateLimited if status == 429 else FetchError)(
                self._scrub(f"Kite answered HTTP {status}: {_kite_message(body)} - stopped; nothing more asked in this"
                            " run"))
        return body, retrieved

    def login(self, request_token):
        """Exchange the request token for an access token, kept in memory only. Returns nothing about the owner."""
        self._hidden.append(request_token)
        checksum = hashlib.sha256((self.key + request_token + self._secret).encode()).hexdigest()
        form = urllib.parse.urlencode({"api_key": self.key, "request_token": request_token, "checksum": checksum})
        body, _ = self._send(KITE_SESSION, "POST", form.encode())
        try:
            token = json.loads(body.decode("utf-8"))["data"]["access_token"]
        except (UnicodeDecodeError, ValueError, KeyError, TypeError):
            raise FetchError("Kite's login answer had no access token - log in again") from None
        if not isinstance(token, str) or not KITE_CREDENTIAL.match(token):
            raise FetchError("Kite's login answer had no usable access token - log in again")
        self._token = token
        self._hidden.append(token)

    def fetch(self, url):
        if not self._token:
            raise FetchError("not logged in to Kite")
        return self._send(url)


def _kite_message(body):
    try:
        return str(json.loads(body.decode("utf-8")).get("message"))[:160]
    except (UnicodeDecodeError, ValueError, AttributeError):
        return "no readable message"


def kite_history_url(token, from_date, to_date):
    query = urllib.parse.urlencode({"from": f"{from_date} 00:00:00", "to": f"{to_date} 23:59:59", "continuous": "0",
                                    "oi": "0"})
    url = f"{KITE_API}/instruments/historical/{int(token)}/day?{query}"
    _check_host(url)
    return url


def kite_last_day(now):
    """The last trading day whose candle may be kept: today only after KITE_DAY_CLOSES India time."""
    india = now.astimezone(timezone(timedelta(hours=5, minutes=30)))
    return (india.date() if india.hour >= KITE_DAY_CLOSES else india.date() - timedelta(days=1)).isoformat()


def fetch_kite(conn, client, backfill_from, symbols=None, max_companies=None, on_progress=None, on_refused=None):
    """Read Kite's NSE instrument list, match it to the registry, then fetch the day candles each matched company
    needs, storing each checked answer as a vintage (ADR-014). History is asked from the company's NSE listing date
    at the earliest (kt-listing-1). A company's answers are stored together in one transaction, a daily answer only
    with its new days. A refused answer stores nothing for that company and the run goes on - on_refused hears of it
    at once; a refusal by Kite stops the run (what was stored stays). Returns a report."""
    body, _ = client.fetch(KITE_INSTRUMENTS)
    instruments = read_instruments(body)
    last_day = kite_last_day(client.now())
    mapped, unmapped = map_instruments(conn, instruments, last_day)
    run_id = start_run(conn, len(instruments), mapped, unmapped, body)
    chosen = [m for m in mapped if m[1] in set(symbols)] if symbols else mapped
    todo = chosen if max_companies is None else chosen[:max_companies]
    report = {"run_id": run_id, "listed": len(instruments), "mapped": len(mapped), "unmapped": len(unmapped),
              "chosen": len(chosen), "companies": 0, "requests": 0, "candles": 0, "set_aside": 0, "overlap": 0,
              "readjusted": [], "refused": [], "last_day": last_day, "left": len(chosen) - len(todo)}
    for number, (isin, symbol, token) in enumerate(todo, 1):
        try:
            answers, first = [], first_day(conn, isin, backfill_from)
            for from_date, to_date, reason in plan_requests(conn, isin, last_day, backfill_from):
                answer, retrieved = client.fetch(kite_history_url(token, from_date, to_date))
                report["requests"] += 1
                candles, _ = read_candles(answer, from_date, to_date)
                if reason == "daily" and readjusted(conn, isin, candles):
                    report["readjusted"].append(symbol)
                    answers = []
                    for f, t, r in chunks(first, last_day, "readjusted"):
                        full, at = client.fetch(kite_history_url(token, f, t))
                        report["requests"] += 1
                        read_candles(full, f, t)
                        answers.append((f, t, full, at, r))
                    break
                answers.append((from_date, to_date, answer, retrieved, reason))
            for _, n, aside, overlap in load_fetches(conn, run_id, isin, symbol, token, answers):   # all checked first
                report["candles"] += n
                report["set_aside"] += aside
                report["overlap"] += overlap
            report["companies"] += 1
        except KiteResponseError as e:
            report["refused"].append(f"{symbol}: {e}")
            if on_refused:
                on_refused(f"{symbol}: {e}")
        if on_progress and number % 100 == 0:
            on_progress(number, len(todo))
    return report
