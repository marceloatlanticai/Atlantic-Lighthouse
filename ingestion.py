"""
ingestion.py — The Lighthouse · Generalized Signal Ingestion
=============================================================
Topic-agnostic ingestion engine. Works for any client or brief.
Saves signals to Supabase (via db.py) and to data/signals.jsonl as backup.

Sources (all free or already paid):
  • Reddit        — direct JSON API, no auth needed
  • RSS           — curated cultural / trend / trade feeds
  • GDELT         — free global event database
  • Google Trends — pytrends, no auth, shows search velocity over time
  • Hacker News   — free Algolia API, no auth
  • Exa.ai        — semantic web search (needs EXA_API_KEY)
  • YouTube       — trending videos (needs YOUTUBE_API_KEY)

Usage:
  # From CLI:
  python ingestion.py --topic "comfort food UK cost of living" --client "Heinz" --limit 60

  # From Python / Streamlit:
  from ingestion import run_ingestion
  results = run_ingestion(topic="...", client_tag="...", limit=60, callback=print)
"""

from __future__ import annotations

import hashlib
import html as _html
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Callable, Optional


# ── Signal schema (matches signals.jsonl / Supabase signals table) ────────────

@dataclass
class Signal:
    id: str
    title: str
    content: str
    source: str
    url: str
    timestamp: str
    category: Optional[str] = None
    client_tag: Optional[str] = None
    raw_meta: dict = None

    def __post_init__(self):
        if self.raw_meta is None:
            self.raw_meta = {}


def _make_id(url: str, timestamp: str) -> str:
    return hashlib.sha256(f"{url}{timestamp}".encode()).hexdigest()[:16]


def _clean_title(raw: str, fallback: str = "", max_len: int = 120) -> str:
    if raw and raw.strip() and raw.strip().lower() not in {"none", "null", "(no title)"}:
        return raw.strip()[:max_len]
    for line in fallback.splitlines():
        line = line.strip()
        if len(line) > 15:
            return line[:max_len]
    return "(no title)"


def _strip_html(text: str) -> str:
    # UNESCAPE AFTER STRIPPING, NOT BEFORE.
    # Removing the tags leaves the entities behind, and Reddit's Atom feed is
    # full of `&#32;` — so cards reached a client reading
    # "…disappearing. & ; submitted by & ; /u/adambomb_atx & ; to & ; r/HEB".
    # Every one of those "& ;" was a space the feed had encoded twice.
    #
    # Order matters: unescaping first would turn an encoded `&lt;b&gt;` into a
    # real tag and the stripper would then eat the words around it.
    return _html.unescape(re.sub(r"<[^>]+>", " ", text or "")).strip()


# Reddit's RSS appends the same navigation furniture to every post body:
# "submitted by /u/name to r/sub [link] [comments]". It is not what the person
# wrote, it repeats metadata the card already shows in its own fields, and at
# 60-odd characters it can be most of a short post.
_REDDIT_RSS_TAIL = re.compile(
    r"\s*submitted\s+by\s*/?u/\S+.*?$", re.I | re.S)


def _reddit_rss_body(raw: str) -> str:
    """Body text of a Reddit RSS entry, without the feed's own furniture."""
    return _REDDIT_RSS_TAIL.sub("", _strip_html(raw)).strip()


# ══════════════════════════════════════════════════════════════════════════════
# SOURCES
# ══════════════════════════════════════════════════════════════════════════════

# ── Reddit (free, no auth) ────────────────────────────────────────────────────

# Universal cultural / strategy subreddits — always relevant
_DEFAULT_SUBREDDITS = [
    "advertising", "marketing", "socialmedia", "Futurology",
    "culture", "technology", "femalefashionadvice", "malefashionadvice",
    "AskUK", "AskReddit", "GenZ", "Millennials", "mentalhealth",
    "fitness", "food", "Cooking", "sustainability", "climate",
]


# ── Article text: free first, Firecrawl only for the stubborn ones ───────────
# The Trade Current is written from HEADLINES. GDELT returns titles and no body
# (its own API gives nothing else), and an RSS item is usually a two-line teaser.
# So the model has been asked to read the industry's agenda through a keyhole.
#
# Most trade sites are ordinary server-rendered HTML — a plain GET reads them
# fine, and costs nothing. Firecrawl is kept for the ones that need a real
# browser, at 1 credit a page. Same shape as the Reddit cascade: try free,
# pay only where free fails.

_STRIP_BLOCKS = re.compile(
    r"(?is)<(script|style|noscript|svg|nav|header|footer|aside|form|figure)\b.*?</\1\s*>")
_TAG = re.compile(r"(?s)<[^>]+>")
_WS = re.compile(r"[ \t\x0b\f\r]+")


def _html_to_text(html: str) -> str:
    """Readable text from an article page, without a parser dependency.

    Paragraph-first: <p> blocks are where article prose lives, and taking only
    those skips menus, cookie banners and share widgets without having to
    identify them. Falls back to the whole document when a page uses divs for
    paragraphs, which some CMSs still do.
    """
    if not html:
        return ""
    body = html
    m = re.search(r"(?is)<body\b[^>]*>(.*)</body\s*>", body)
    if m:
        body = m.group(1)
    body = _STRIP_BLOCKS.sub(" ", body)

    paras = re.findall(r"(?is)<p\b[^>]*>(.*?)</p\s*>", body)
    chunks = []
    for para in paras:
        txt = _unescape(_WS.sub(" ", _TAG.sub(" ", para))).strip()
        # Short fragments are captions, bylines, cookie text and share prompts.
        if len(txt) >= 60:
            chunks.append(txt)
    text = "\n\n".join(chunks)

    if len(text) < 200:                       # divs-as-paragraphs, or a stub
        text = _unescape(_WS.sub(" ", _TAG.sub(" ", body)))
        text = "\n".join(l.strip() for l in text.splitlines() if len(l.strip()) >= 60)
    return text.strip()


def _unescape(s: str) -> str:
    import html as _h
    return _h.unescape(s or "")


def fetch_article_text(url: str, fc_key: str = "", min_chars: int = 400,
                       timeout: int = 8) -> tuple:
    """Body text of one article. Returns (text, how).

    Free path first: a plain GET with browser-shaped headers. Most trade titles
    are server-rendered and answer it. Firecrawl only runs when that comes back
    thin — a paywall, a JavaScript shell, or a 403 — and costs 1 credit.

    `how` is one of "http", "firecrawl" or "" and is reported in the diagnostic,
    so the credit burn is visible rather than inferred from the invoice.
    """
    if not url:
        return "", ""
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/124.0 Safari/537.36"),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "html" in ctype or not ctype:
                raw = resp.read(1_500_000)          # cap: some pages are enormous
                enc = resp.headers.get_content_charset() or "utf-8"
                text = _html_to_text(raw.decode(enc, "replace"))
                if len(text) >= min_chars:
                    return text, "http"
    except Exception:
        pass                                        # fall through to the paid path

    if not fc_key:
        return "", ""
    try:
        from firecrawl import Firecrawl
        fc = Firecrawl(api_key=fc_key)
        scrape = getattr(getattr(fc, "v2", None), "scrape", None) or getattr(fc, "scrape", None)
        if scrape is None:
            return "", ""
        # only_main_content strips nav and footers on Firecrawl's side.
        # max_age lets them serve a cached copy — their docs put repeat requests
        # at up to 5x faster, and a trade article does not change hour to hour.
        doc = scrape(url, formats=["markdown"], only_main_content=True,
                     max_age=86_400_000, timeout=20_000)
        md = getattr(doc, "markdown", None) or (doc.get("markdown") if isinstance(doc, dict) else "")
        md = (md or "").strip()
        return (md, "firecrawl") if len(md) >= 120 else ("", "")
    except Exception:
        return "", ""


# ── Reddit authentication (optional, free) ───────────────────────────────────
# The public .json endpoints are what Reddit throttles and soft-blocks from
# datacenter IPs. The authenticated API is free, has a published quota of 100
# requests per minute, and does not do the silent-empty-response thing.
#
# Set REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET (reddit.com/prefs/apps → create
# an app → type "script") and this path is used automatically. Without them the
# public endpoints are still tried, so nothing breaks if they are absent.
_REDDIT_TOKEN: dict = {"value": "", "expires": 0.0}
_REDDIT_TOKEN_LOCK = threading.Lock()


def _reddit_token() -> str:
    """A cached app-only OAuth token, or "" when no credentials are configured."""
    cid = os.environ.get("REDDIT_CLIENT_ID", "")
    sec = os.environ.get("REDDIT_CLIENT_SECRET", "")
    if not (cid and sec):
        return ""
    with _REDDIT_TOKEN_LOCK:
        if _REDDIT_TOKEN["value"] and time.time() < _REDDIT_TOKEN["expires"]:
            return _REDDIT_TOKEN["value"]
        import base64
        basic = base64.b64encode(f"{cid}:{sec}".encode()).decode()
        req = urllib.request.Request(
            "https://www.reddit.com/api/v1/access_token",
            data=urllib.parse.urlencode({"grant_type": "client_credentials"}).encode(),
            headers={"Authorization": f"Basic {basic}",
                     "User-Agent": "Lighthouse-Countercurrent/2.0"},
            method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        tok = data.get("access_token", "")
        # Renew a minute early rather than discover expiry mid-scan.
        _REDDIT_TOKEN["value"] = tok
        _REDDIT_TOKEN["expires"] = time.time() + max(60, data.get("expires_in", 3600) - 60)
        return tok


# The caller widens a thin search into up to four progressively broader
# queries. Each one that comes back empty would fire its own billed Apify run —
# four paid actor runs for a single scan, and four more minutes. One attempt per
# scan window is enough to learn whether the fallback works right now.
_REDDIT_APIFY_TRIED = [0.0]
_REDDIT_APIFY_LAST_ERR = [""]     # why the one attempt failed, kept for the retries
_REDDIT_APIFY_COOLDOWN = 300      # seconds

# ONE RUN PER SCAN, SHARED — NOT ONE RUN PER SERVER.
# The single timestamp above made the fallback process-wide: the scan's two
# Reddit lanes (the widening and the question's searches) raced for it, the
# loser reported "already tried", and a second person scanning another brand
# within five minutes got no Reddit at all. Now a run belongs to the set of
# searches it was asked for: every caller with the same set waits for that one
# run and gets its posts; a different scan starts its own.
_REDDIT_APIFY_RUNS: dict = {}
_REDDIT_APIFY_LOCK = threading.Lock()
_REDDIT_APIFY_QUERIES = 4         # searches per run: each one is a page Reddit must answer
# WHICH ACTOR. Apify's own Reddit scraper searches without a login: residential
# proxies and retries built in, compute and proxy included in the price (about
# US$2.50 per 1,000 posts plus a small start fee). The trudax actors used before
# now need a logged-in Reddit cookie for any search — trudax/reddit-scraper is
# deprecated and "succeeded" with nothing, its Lite version FAILED (24 Nov).
# REDDIT_APIFY_ACTOR swaps it; a trudax actor also reads REDDIT_SESSION_TOKEN.
_REDDIT_APIFY_ACTOR = "apify/reddit-scraper"


def _reddit_actor_input(actor_id: str, queries: list, t: str, cap: int) -> dict:
    """The run input, in the shape each actor family reads."""
    if actor_id.startswith("trudax/"):
        inp = {"searches": queries,
               "searchPosts": True, "searchComments": False, "searchCommunities": False,
               "searchUsers": False, "searchMedia": False,
               "sort": "relevance", "time": t,
               "maxItems": cap, "maxPostCount": 10,
               "maxComments": 0, "skipComments": True, "skipUserPosts": True, "skipCommunity": True,
               "includeNSFW": False,
               "proxy": {"useApifyProxy": True, "apifyProxyGroups": ["RESIDENTIAL"]}}
        tok = os.environ.get("REDDIT_SESSION_TOKEN", "").strip()
        if tok:
            inp["sessionToken"] = tok
        return inp
    # apify/reddit-scraper, and any actor that reads its input. The cap is
    # split across the searches; 40 a search at most (it was 10, which held a
    # 50-post cap at 40 — 1 Dec).
    per = max(5, min(40, -(-cap // max(1, len(queries)))))
    return {"scrapeMode": "posts", "searchQueries": queries, "searchSort": "relevance",
            "searchTimeFilter": t, "maxSearchResultsPerQuery": per, "includeNsfw": False}


def _reddit_t(months) -> str:
    """Reddit's own time filter for the scan's window. It only knows hour, day,
    week, month, year and all, so anything past a month is "year" — the scan
    drops what is older than its window afterwards. "month" for 0 (no window),
    as before."""
    try:
        m = int(months or 0)
    except (TypeError, ValueError):
        m = 0
    return "month" if m <= 1 else "year"


def _reddit_apify_once(key, run_fn, wait_secs: float) -> list:
    """Run `run_fn` once for `key` within the cooldown; callers with the same
    key wait for it and share the posts (as copies: the question's lane tags
    its own). A failure is shared too, so the retries say why."""
    import copy as _copy
    now = time.monotonic()
    with _REDDIT_APIFY_LOCK:
        for k_ in [k_ for k_, r_ in _REDDIT_APIFY_RUNS.items()
                   if now - r_["t"] > _REDDIT_APIFY_COOLDOWN]:
            _REDDIT_APIFY_RUNS.pop(k_, None)
        rec = _REDDIT_APIFY_RUNS.get(key)
        mine = rec is None
        if mine:
            rec = {"t": now, "done": threading.Event(), "res": [], "err": ""}
            _REDDIT_APIFY_RUNS[key] = rec
    if mine:
        try:
            rec["res"] = list(run_fn() or [])
        except Exception as exc:
            rec["err"] = str(exc) or type(exc).__name__
            _REDDIT_APIFY_LAST_ERR[0] = f"Apify fallback failed: {rec['err']}"
        finally:
            rec["done"].set()
    elif not rec["done"].wait(timeout=wait_secs):
        raise RuntimeError("the Apify Reddit run for this scan is still going")
    if rec["err"]:
        raise RuntimeError(rec["err"])
    return [_copy.copy(s_) for s_ in rec["res"]]


def _scrape_reddit_rss(topic: str, subs: list, client_tag: Optional[str],
                       callback: Optional[Callable], window_months: int = 0) -> list:
    """Reddit through its RSS endpoints — free, no key, no actor rental.

    Reddit blocks `search.json` from datacenter IPs with a hard 403, but it
    also publishes the same searches as Atom at `search.rss`, and that path is
    policed far less aggressively: feeds are meant to be read by machines.

    Worth trying before paying. What it costs us is the metadata — RSS carries
    title, link and body but no score or comment count, so these posts arrive
    without engagement figures and sort below the ones that have them. A post
    with no number beats no post at all.
    """
    import xml.etree.ElementTree as _ET
    NS = {"a": "http://www.w3.org/2005/Atom"}
    headers = {
        "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/124.0 Safari/537.36"),
        "Accept": "application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.5",
        "Accept-Language": "en-US,en;q=0.9",
    }
    q = urllib.parse.quote(topic)
    t = _reddit_t(window_months)
    targets = [f"https://www.reddit.com/search.rss?q={q}&sort=relevance&t={t}"]
    for sub in list(subs)[:10]:
        targets.append(f"https://www.reddit.com/r/{sub}/search.rss?q={q}"
                       f"&restrict_sr=1&sort=hot&t={t}")

    def _one(url: str):
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=8) as resp:
            return _ET.fromstring(resp.read())

    out, seen, errors = [], set(), []
    from concurrent.futures import ThreadPoolExecutor, as_completed
    with ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
        futs = {pool.submit(_one, u): u for u in targets}
        for fut in as_completed(futs, timeout=25):
            try:
                root = fut.result()
            except Exception as exc:
                errors.append(str(exc))
                continue
            for ent in root.findall("a:entry", NS):
                link_el = ent.find("a:link", NS)
                url = (link_el.get("href") if link_el is not None else "") or ""
                if not url or url in seen:
                    continue
                seen.add(url)
                title = (ent.findtext("a:title", "", NS) or "").strip()
                body = _reddit_rss_body(ent.findtext("a:content", "", NS) or "")
                ts = (ent.findtext("a:updated", "", NS)
                      or datetime.now(tz=timezone.utc).isoformat())
                content = f"{title}\n\n{body}".strip()
                if not content:
                    continue
                # "/r/Cooking/" out of the category element, when present
                cat = ent.find("a:category", NS)
                sub_name = (cat.get("label", "") if cat is not None else "").strip("/")
                out.append(Signal(
                    id=_make_id(url, ts),
                    title=_clean_title(title, content),
                    content=content[:4000], source="reddit", url=url,
                    timestamp=str(ts), client_tag=client_tag,
                    raw_meta={"subreddit": sub_name.replace("r/", ""), "via": "rss"},
                ))
    if callback:
        callback(f"[Reddit] RSS \u2713 {len(out)} signals"
                 + (f" ({len(errors)} feeds failed)" if errors else ""))
    if not out and errors:
        raise RuntimeError(f"RSS also refused \u2014 {errors[0]}")
    return out


def _scrape_reddit_apify(topic: str, subs: list, max_items: int,
                         client_tag: Optional[str], callback: Optional[Callable],
                         window_months: int = 0, also: Optional[list] = None,
                         own_subs: bool = False) -> list:
    """Reddit through Apify's proxy pool — the route that survives the block.

    WHAT IT SEARCHES, AND WHY IT CAME BACK EMPTY (HoneyBook, 24 Nov). It used to
    be one Reddit-wide search sorted "hot" over the last MONTH, plus the same
    search inside the first three default subreddits — r/advertising,
    r/marketing, r/socialmedia, which suit almost no brief. Fixed that, and the
    run still "SUCCEEDED with 0 posts": trudax/reddit-scraper is DEPRECATED on
    Apify, and its maintained Lite version FAILED — both now need a logged-in
    Reddit cookie for any search. Now: Apify's own apify/reddit-scraper, which
    searches logged out (posts mode) — up to four of the scan's searches
    (`also`, the question's first), Reddit-wide, by RELEVANCE, over the scan's
    window. REDDIT_APIFY_ACTOR in the secrets swaps the actor without a code
    change (_reddit_actor_input knows both input shapes).

    One run per scan, shared by every Reddit call of that scan
    (_reddit_apify_once). Billing is per post, so the post count stays capped.
    `subs` / `own_subs` are kept for the callers but not used here: the
    Reddit-wide search already reaches every subreddit.
    """
    token = os.environ.get("APIFY_API_TOKEN", "")
    if not token:
        raise RuntimeError("no APIFY_API_TOKEN, so no fallback available")
    queries = list(dict.fromkeys(str(q_).strip() for q_ in list(also or []) + [topic]
                                 if q_ and str(q_).strip()))[:_REDDIT_APIFY_QUERIES]
    t = _reddit_t(window_months)
    actor_id = (os.environ.get("REDDIT_APIFY_ACTOR") or _REDDIT_APIFY_ACTOR).strip()
    key = (tuple(sorted(queries)), t, actor_id)

    def _run() -> list:
        _REDDIT_APIFY_TRIED[0] = time.monotonic()
        from apify_client import ApifyClient
        ac = ApifyClient(token)
        if callback:
            callback(f"[Reddit] Apify ({actor_id}): {len(queries)} searches, by relevance, past {t}")
        # Billed per post, and a run cut short by timeout_secs can come back
        # EMPTY. About thirty posts used to be the cap; 50 now (1 Dec, Pat:
        # "bolster the sources"), and APIFY_REDDIT_POSTS in the secrets moves it.
        try:
            cap = max(10, min(150, int(os.environ.get("APIFY_REDDIT_POSTS", "") or 50)))
        except ValueError:
            cap = 50
        run = _apify_call(ac.actor(actor_id), cap=_REDDIT_RUN_CAP,
                          run_input=_reddit_actor_input(actor_id, queries, t, cap))
        _get = (lambda k_: run.get(k_)) if isinstance(run, dict) else (lambda k_: getattr(run, k_, None))
        status = str(_get("status") or "")
        status_msg = str(_get("statusMessage") or _get("status_message") or "")[:160]
        ds = _run_dataset_id(run)
        if not ds:
            raise RuntimeError(f"Apify returned no dataset id for the Reddit run ({actor_id}"
                               + (f", run {status}" if status else "") + ")")
        out, seen, reasons = [], set(), []
        for item in ac.dataset(ds).iterate_items():
            if item.get("reasonCode"):        # "a search with no hits" and the like
                reasons.append(f"{item.get('reasonCode')}: {str(item.get('reasonDescription') or '')[:90]}")
                continue
            if str(item.get("dataType") or "post").lower() != "post":
                continue                      # comments, communities, users: not asked for
            url = item.get("url") or item.get("link") or ""
            if not url or url in seen:
                continue
            seen.add(url)
            ts_raw = item.get("createdAt") or item.get("created_utc") or ""
            try:
                ts = (datetime.fromtimestamp(ts_raw, tz=timezone.utc).isoformat()
                      if isinstance(ts_raw, (int, float))
                      else str(ts_raw) or datetime.now(tz=timezone.utc).isoformat())
            except Exception:
                ts = datetime.now(tz=timezone.utc).isoformat()
            title = item.get("title") or item.get("heading") or ""
            body = item.get("body") or item.get("text") or item.get("selftext") or ""
            if str(body).strip() in ("[deleted]", "[removed]"):
                body = ""
            content = f"{title}\n\n{body}".strip()
            if not content:
                continue
            sub = (item.get("subreddit") or item.get("parsedCommunityName")
                   or str(item.get("communityName") or "").replace("r/", "") or item.get("community", ""))
            out.append(Signal(
                id=_make_id(url, ts),
                title=_clean_title(title, content),
                content=content[:4000], source="reddit", url=url,
                timestamp=ts, client_tag=client_tag,
                raw_meta={
                    "subreddit": sub,
                    "score": item.get("score") or item.get("upVotes")
                             or item.get("upvotes", 0),
                    "num_comments": item.get("commentCount") or item.get("numberOfComments")
                                    or item.get("num_comments", 0),
                    "author": (item.get("authorName") or item.get("author")
                               or item.get("username", "")),
                    "via": "apify",
                },
            ))
        if not out:
            # Say which: a run that failed or hit its ceiling, or Reddit having nothing.
            why = status_msg or (reasons[0] if reasons else "")
            raise RuntimeError(f"the Apify Reddit run ({actor_id}) ended {status or 'without a status'} "
                               f"with 0 posts for {len(queries)} searches (past {t}, by relevance)"
                               + (f" — {why}" if why else ""))
        if callback:
            callback(f"[Reddit] Apify \u2713 {len(out)} signals")
        return out

    return _reddit_apify_once(key, _run, wait_secs=_REDDIT_RUN_CAP + 30)


def scrape_reddit(
    topic: str,
    subreddits: Optional[list[str]] = None,
    max_items: int = 30,
    client_tag: Optional[str] = None,
    callback: Optional[Callable] = None,
    window_months: int = 0,
    also: Optional[list] = None,
) -> list[Signal]:
    """Search Reddit for topic across relevant subreddits. No API key needed.

    THE SUBREDDITS ARE QUERIED IN PARALLEL. In sequence, nine subreddits at a
    12-second timeout could hold the whole scan for 108 seconds — and when the
    caller widened the query and ran this three times, a single scan spent five
    and a half minutes waiting on Reddit alone. The work is pure network
    waiting, so it parallelises perfectly: nine at once costs one timeout.

    A subreddit that fails is skipped. If EVERY one fails the error is raised,
    because "Reddit returned nothing" and "Reddit refused to talk to us" are
    completely different problems and used to look identical in the tally.
    Reddit blocks datacenter IPs on the public JSON endpoints, so a server that
    worked from a laptop can go silent once deployed — that has to be visible.
    """
    subs = subreddits or _DEFAULT_SUBREDDITS
    # Reddit 403s unfamiliar clients. A browser-shaped header is what the RSS
    # probes already needed for the same reason.
    headers = {
        "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/124.0 Safari/537.36"),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    # ALL OF THEM, not the first eight. The slice was written when these ran in
    # sequence and nine requests were already slow. The list, though, is ordered
    # by the agency's own interests — advertising, marketing, social media,
    # fashion — and r/food and r/Cooking sit at positions 15 and 16. So a search
    # for "Food Soup" politely asked r/femalefashionadvice and r/advertising,
    # got nothing, and reported "0" as though Reddit had no soup on it.
    # Now that the requests run in parallel, the whole list costs one timeout.
    search_targets = list(dict.fromkeys(list(subs) + ["all"]))
    if callback:
        callback(f"[Reddit] Searching {len(search_targets)} subreddits for '{topic[:40]}'…")

    q = urllib.parse.quote(topic)

    token = ""
    try:
        token = _reddit_token()
    except Exception as exc:
        if callback:
            callback(f"[Reddit] auth failed, falling back to public API: {exc}")
    if token:
        headers = {"Authorization": f"bearer {token}",
                   "User-Agent": "Lighthouse-Countercurrent/2.0"}
    host = "oauth.reddit.com" if token else "www.reddit.com"
    leaf = "search" if token else "search.json"

    def _one(sub: str):
        url = (f"https://{host}/r/{sub}/{leaf}?q={q}&sort=hot"
               f"&limit={max_items}&restrict_sr={'1' if sub != 'all' else '0'}"
               f"&t={_reddit_t(window_months)}")
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=8) as resp:
            return json.loads(resp.read())

    signals: list[Signal] = []
    seen: set[str] = set()
    errors: list[str] = []

    from concurrent.futures import ThreadPoolExecutor, as_completed
    with ThreadPoolExecutor(max_workers=len(search_targets)) as pool:
        futs = {pool.submit(_one, sub): sub for sub in search_targets}
        for fut in as_completed(futs, timeout=30):
            sub = futs[fut]
            try:
                data = fut.result()
            except Exception as exc:
                errors.append(f"r/{sub}: {exc}")
                if callback:
                    callback(f"[Reddit] r/{sub}: {exc}")
                continue
            for post in data.get("data", {}).get("children", []):
                p = post.get("data", {})
                purl = f"https://reddit.com{p.get('permalink', '')}"
                if purl in seen or not p.get("title"):
                    continue
                seen.add(purl)
                ts = datetime.fromtimestamp(
                    p.get("created_utc", datetime.now().timestamp()), tz=timezone.utc
                ).isoformat()
                body = p.get("selftext") or ""
                content = f"{p.get('title', '')}\n\n{body}".strip()[:4000]
                signals.append(Signal(
                    id=_make_id(purl, ts),
                    title=_clean_title(p.get("title", ""), content),
                    content=content, source="reddit",
                    url=purl, timestamp=ts, client_tag=client_tag,
                    raw_meta={
                        "subreddit": p.get("subreddit"),
                        "score": p.get("score", 0),
                        "num_comments": p.get("num_comments", 0),
                    },
                ))

    # SOFT BLOCKING.
    # Reddit does not always answer a refused client with 403. From datacenter
    # IPs it commonly returns 200 OK with an empty children list — a polite lie
    # that is indistinguishable from "no results" unless you notice that ALL of
    # nineteen subreddits, r/all included, came back empty at once. That does
    # not happen for a real query. Saying so is the difference between the team
    # thinking Reddit has nothing on soup and knowing they need credentials.
    # PLAN B: APIFY.
    # This is how Reddit worked in the earlier version of the Lighthouse, and
    # the note in that file said exactly why — "contorna os bloqueios 403".
    # The trudax actor runs through Apify's proxy pool, so Reddit sees a
    # residential address instead of a datacenter one and answers normally.
    #
    # It is deliberately the FALLBACK, not the default: it bills per post
    # (~US$0.002-0.005) while the public endpoints are free. When Reddit is
    # willing to talk to us we pay nothing; when it goes quiet we pay a few
    # cents rather than losing the source. Creating a script app at
    # reddit.com/prefs/apps is no longer possible for everyone, so the OAuth
    # path above cannot be relied on.
    #
    # ORDER MATTERS AND I GOT IT WRONG THE FIRST TIME. This used to sit below a
    # `raise` for "every subreddit failed", so the one situation the fallback
    # exists for — Reddit refusing every request — was the one situation where
    # it never ran. Production said "every subreddit failed — r/socialmedia:
    # HTTP Error 403: Blocked" and stopped there. It is a hard 403 after all,
    # not the soft empty response I guessed at earlier.
    # RUNG 2: RSS. Free, so it goes before anything that bills.
    if not signals:
        try:
            signals = _scrape_reddit_rss(topic, subs, client_tag, callback, window_months)
        except Exception as exc:
            errors.append(f"rss: {exc}")

    if not signals:
        if errors and len(errors) >= len(search_targets):
            why = f"every subreddit failed \u2014 {errors[0]}"
        elif errors:
            why = errors[0]
        else:
            why = "all subreddits answered 200 OK with zero results"
        if callback:
            callback(f"[Reddit] public API gave nothing ({why}) \u2014 trying Apify")
        try:
            signals = _scrape_reddit_apify(topic, subs, max_items, client_tag, callback,
                                           window_months=window_months, also=also,
                                           own_subs=subreddits is not None)
        except Exception as exc:
            raise RuntimeError(f"public Reddit failed ({why}); Apify fallback "
                               f"also failed: {exc}")
        if not signals:
            raise RuntimeError(
                f"public Reddit returned nothing ({why}) and the Apify actor "
                f"returned nothing either \u2014 check APIFY_API_TOKEN and credit")
    if callback:
        callback(f"[Reddit] \u2713 {len(signals)} signals"
                 + (f" ({len(errors)} subreddits failed)" if errors else ""))
    return signals


# ── RSS (free, no auth) ───────────────────────────────────────────────────────

# Curated list of cultural intelligence, trends, trade, and strategy feeds
_DEFAULT_RSS_FEEDS: list[tuple[str, str]] = [
    # Culture & trends
    ("https://feeds.feedburner.com/fastcompany/headlines", "Fast Company"),
    ("https://rss.nytimes.com/services/xml/rss/nyt/Arts.xml", "NYT Arts"),
    ("https://rss.nytimes.com/services/xml/rss/nyt/FashionandStyle.xml", "NYT Style"),
    ("https://www.theguardian.com/culture/rss", "Guardian Culture"),
    ("https://www.theguardian.com/society/rss", "Guardian Society"),
    ("https://feeds.wired.com/wired/index", "Wired"),
    ("https://feeds.feedburner.com/TechCrunch", "TechCrunch"),
    ("https://www.vox.com/rss/index.xml", "Vox"),
    ("https://www.theatlantic.com/feed/all/", "The Atlantic"),
    # Marketing & advertising
    ("https://www.marketingweek.com/feed/", "Marketing Week"),
    ("https://adage.com/rss.xml", "Ad Age"),
    ("https://www.campaignlive.co.uk/rss", "Campaign"),
    ("https://www.thedrum.com/rss.xml", "The Drum"),
    # UK-specific (useful for British clients)
    ("https://feeds.bbci.co.uk/news/uk/rss.xml", "BBC UK News"),
    ("https://www.theguardian.com/uk/rss", "Guardian UK"),
    # Wellbeing & lifestyle
    ("https://www.mindbodygreen.com/rss.xml", "MindBodyGreen"),
    ("https://www.psychologytoday.com/us/node/feed/all", "Psychology Today"),
]


def scrape_rss(
    feeds: Optional[list[tuple[str, str]]] = None,
    max_items_per_feed: int = 6,
    client_tag: Optional[str] = None,
    callback: Optional[Callable] = None,
    timeout: int = 10,
) -> list[Signal]:
    """Read RSS / Atom feeds. Uses a curated set of cultural / trade sources."""
    feed_list = feeds or _DEFAULT_RSS_FEEDS
    signals: list[Signal] = []

    if callback:
        callback(f"[RSS] Reading {len(feed_list)} feeds…")

    for feed_url, feed_name in feed_list:
        try:
            # Browser-shaped headers. Trade publishers sit behind Cloudflare and
            # similar, and an unrecognised User-Agent gets a 403 before the feed
            # is ever served — which looked, from our side, exactly like "this
            # outlet published nothing". The Accept header matters too: some
            # servers return HTML to clients that do not ask for a feed type.
            req = urllib.request.Request(feed_url, headers={
                "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                               "AppleWebKit/537.36 (KHTML, like Gecko) "
                               "Chrome/124.0 Safari/537.36"),
                "Accept": ("application/rss+xml, application/atom+xml, "
                           "application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5"),
                "Accept-Language": "en-US,en;q=0.9",
            })
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            root = ET.fromstring(raw)
            ns = {"atom": "http://www.w3.org/2005/Atom"}
            is_atom = root.tag == "{http://www.w3.org/2005/Atom}feed"

            if is_atom:
                # The masthead and byline, same as the RSS branch below reads.
                # Without them an Atom newsletter reached the brief carrying the
                # name derived from its subdomain — "Beyondbabylon" where the
                # publication calls itself something else — and with no author
                # at all, which invites the model to infer one.
                _chan = (root.findtext("atom:title", "", ns) or "").strip()
                for entry in root.findall("atom:entry", ns)[:max_items_per_feed]:
                    title = entry.findtext("atom:title", "", ns).strip()
                    _au = entry.find("atom:author/atom:name", ns)
                    author = (_au.text or "").strip() if _au is not None else ""
                    link = entry.find("atom:link", ns)
                    url = link.get("href", "") if link is not None else ""
                    summary = entry.findtext("atom:summary", "", ns)
                    content_el = entry.find("atom:content", ns)
                    content = _strip_html(content_el.text if content_el is not None else summary)[:4000]
                    ts = entry.findtext("atom:updated", "", ns) or datetime.now(tz=timezone.utc).isoformat()
                    signals.append(Signal(
                        id=_make_id(url, ts), title=_clean_title(title, content),
                        content=content, source="rss", url=url, timestamp=ts,
                        client_tag=client_tag,
                        raw_meta={"feed_name": feed_name, "author": author,
                                  "channel": _chan},
                    ))
            else:
                channel = root.find("channel") or root
                # The publication's own name for itself. Needed because a feed
                # discovered by search has no name attached — only a URL — and
                # deriving one from the subdomain produces "Joinjules" and
                # "Beabettertraveler" where the masthead says "Join Jules".
                _chan = (channel.findtext("title") or "").strip()
                for item in channel.findall("item")[:max_items_per_feed]:
                    title = (item.findtext("title") or "").strip()
                    url = item.findtext("link") or item.findtext("guid") or ""
                    desc = item.findtext("description") or ""
                    # PREFER content:encoded — IT IS THE WHOLE ARTICLE.
                    # On Substack, <description> is the SUBTITLE and nothing
                    # else: "beating Kraft at their own game", 33 characters.
                    # The essay itself sits in content:encoded. Reading only
                    # description gave the model a teaser and then cost a
                    # Firecrawl credit to re-fetch a body the feed had already
                    # handed us for free. Many trade feeds do the same.
                    #
                    # Guarded by a length comparison rather than taken blindly:
                    # a few feeds put a truncated stub in content:encoded and
                    # the real summary in description, and this keeps whichever
                    # actually carries the text.
                    # WHO ACTUALLY WROTE IT, from the feed.
                    # The newsletter section prints a named human being as the
                    # author of an argument, and that name was coming out of the
                    # model's memory — so a brief could credit a real person
                    # with something they never wrote. dc:creator is the feed's
                    # own answer, and it cannot be invented.
                    author = (item.findtext(
                        "{http://purl.org/dc/elements/1.1/}creator") or "").strip()
                    enc = item.findtext(
                        "{http://purl.org/rss/1.0/modules/content/}encoded") or ""
                    body = _strip_html(enc)
                    alt = _strip_html(desc)
                    content = (body if len(body) > len(alt) else alt)[:4000]
                    ts_raw = item.findtext("pubDate") or ""
                    try:
                        from email.utils import parsedate_to_datetime
                        ts = parsedate_to_datetime(ts_raw).isoformat()
                    except Exception:
                        ts = datetime.now(tz=timezone.utc).isoformat()
                    signals.append(Signal(
                        id=_make_id(url, ts), title=_clean_title(title, content),
                        content=content, source="rss", url=url, timestamp=ts,
                        client_tag=client_tag,
                        raw_meta={"feed_name": feed_name, "author": author,
                                  "channel": _chan},
                    ))
        except Exception as exc:
            if callback:
                callback(f"[RSS] '{feed_name}': {exc}")

    if callback:
        callback(f"[RSS] ✓ {len(signals)} signals")
    return signals


# ── GDELT (free, no auth) ─────────────────────────────────────────────────────

# GDELT rate-limits hard and says so in plain text, not JSON. The Lighthouse
# hits it from two directions at once — the main scan (up to four widened
# queries) and the trade section (one query per outlet, eight in parallel) —
# which is a dozen requests in a couple of seconds. That is a refusal, and the
# refusal used to look like "no news found".
#
# One global gate, one request at a time, spaced out. The trade workers keep
# probing RSS in parallel while they wait their turn here.
# APIFY TIME CAPS — RAISED AFTER THEY BROKE COLLECTION.
# I first set these to 90/100 seconds to stop a slow actor holding the scan
# hostage. The next run came back twitter 0 · instagram 0 · tiktok 0: all three
# actors at once, which is one cause, not three. `timeout_secs` makes Apify
# ABORT the run, and that clock includes the time a run spends QUEUING for a
# free machine — on free credits that queue can eat the whole allowance before
# the scraper starts, so the actor was killed with an empty dataset.
#
# The caps stay, because an uncapped `.call()` really can block forever, but
# generous enough to be a safety net rather than a guillotine. The scan-time
# problem they were meant to solve had a different cause anyway: the Instagram
# hashtag-discovery experiment, since reverted.
_APIFY_RUN_CAP = 300      # seconds the actor may run, queue included

# ONE CEILING FOR EVERY ACTOR WAS THE WRONG SHAPE, AND A PAID PLAN EXPOSED IT.
# 300s was sized for TikTok and Instagram, which carry the brief: they are worth
# waiting on, and on free credits the queue alone could eat half of it.
#
# Reddit is different in two ways. It is a FALLBACK — the third rung after the
# public API and RSS — and the scan has eight other sources. Five minutes for
# one recovered source is a bad trade at any price.
#
# It only became visible once Apify was upgraded. While the account was on free
# credits the trudax actor refused instantly ("you must rent a paid Actor"), so
# Reddit failed in milliseconds and nobody noticed the ceiling behind it. Paying
# for the plan turned a fast failure into a slow success and the scan went past
# five minutes. The fix the money bought needed a ceiling the money revealed.
_REDDIT_RUN_CAP = 110


def _apify_call(actor, cap: Optional[int] = None, **kwargs):
    """`.call()` with a run ceiling where the installed client supports one.

    Production reported `ActorClient.call() got an unexpected keyword argument
    'timeout_secs'` on all three actors at once — the deployed apify-client is
    older than the one I tested against. Pinning a version would fix it for one
    environment and break another, so the ceiling is applied only if the client
    accepts it. This is the whole reason to introspect rather than assume.

    `cap` overrides the default for actors that do not deserve the full budget.
    """
    try:
        return actor.call(timeout_secs=(cap or _APIFY_RUN_CAP), **kwargs)
    except TypeError as exc:
        if "timeout_secs" not in str(exc):
            raise
        return actor.call(**kwargs)

# `wait_secs` IS REMOVED ON PURPOSE. It does not cancel anything — it makes
# .call() give up waiting and return None while the run carries on and still
# bills. The console then shows "Actor succeeded with 19 results" and the app
# reports zero, which is exactly the contradiction we were staring at. Only
# timeout_secs is a real ceiling, because Apify enforces it on its own side.

_GDELT_LOCK = threading.Lock()
# GDELT asks for one request every five seconds, from the whole server — and
# throttles anyone faster for a while afterwards, with a plain-text "Please
# limit requests". Six seconds between ANY two calls from this process (scans
# and the session room's race alike) keeps us on the right side of it.
_GDELT_MIN_GAP = float(os.environ.get("LH_GDELT_MIN_GAP", "6") or 6)
_GDELT_LAST = [0.0]


def _gdelt_gate():
    with _GDELT_LOCK:
        wait = _GDELT_MIN_GAP - (time.monotonic() - _GDELT_LAST[0])
        if wait > 0:
            time.sleep(wait)
        _GDELT_LAST[0] = time.monotonic()


def scrape_gdelt(
    topic: str,
    n: int = 20,
    client_tag: Optional[str] = None,
    callback: Optional[Callable] = None,
    source_country: str = "",
    domains: Optional[list] = None,
    timespan: str = "2weeks",
) -> list[Signal]:
    """Query GDELT Doc 2.0 API for news articles related to the topic.

    Two optional filters, both native GDELT query operators:

      source_country  "US", "GB", "BR"… → ` sourcecountry:US`. Narrows the brief
                      to one market instead of the whole world.
      domains         ["bevnet.com", …] → ` (domainis:a OR domainis:b)`. This is
                      how the trade-press section is collected: the model
                      proposes the outlets, GDELT decides whether they actually
                      published anything, so an invented outlet returns nothing
                      and disappears on its own.

    `domainis` is the exact-match form — `domain:` would also match subdomains
    and lookalikes, which is wrong when the point is "articles from THIS outlet".
    """
    if callback:
        _who = f" @{','.join(domains[:3])}" if domains else ""
        _wh = f" [{source_country}]" if source_country else ""
        callback(f"[GDELT] Querying '{topic[:40]}'{_wh}{_who}…")
    signals: list[Signal] = []
    try:
        # Operators go INSIDE the query string, space-separated, then the whole
        # thing is percent-encoded once.
        query = topic
        if domains:
            query += " (" + " OR ".join(f"domainis:{d.strip()}" for d in domains if d.strip()) + ")"
        if source_country:
            query += f" sourcecountry:{source_country}"
        q = urllib.parse.quote(query)
        url = (
            f"https://api.gdeltproject.org/api/v2/doc/doc"
            f"?query={q}&mode=artlist&maxrecords={n}&format=json&timespan={timespan}"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "Lighthouse/2.0"})
        _gdelt_gate()
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
        # GDELT does NOT answer with JSON when it is unhappy. A rate limit, a
        # malformed operator or too many requests all come back as plain text or
        # an HTML page, json.loads raises, and the except below used to turn that
        # into a quiet empty list. Every scan reported "gdelt 0" and no one could
        # tell an empty result from a refusal.
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            msg = raw.decode("utf-8", "replace").strip()[:180]
            raise RuntimeError(f"GDELT did not return JSON: {msg or '(empty body)'}")
        for art in data.get("articles", []):
            aurl = art.get("url", "")
            ts = art.get("seendate", datetime.now(tz=timezone.utc).isoformat())
            # GDELT date format: 20240115T120000Z → ISO
            try:
                ts = datetime.strptime(ts, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).isoformat()
            except Exception:
                pass
            title = art.get("title", "")
            signals.append(Signal(
                id=_make_id(aurl, ts),
                title=_clean_title(title),
                content=title,  # GDELT only returns titles, no body
                source="gdelt", url=aurl, timestamp=ts,
                client_tag=client_tag,
                raw_meta={"domain": art.get("domain"), "language": art.get("language")},
            ))
    except Exception as exc:
        if callback:
            callback(f"[GDELT] Error: {exc}")
        raise                      # let the caller's tally record it, not hide it
    if callback:
        callback(f"[GDELT] \u2713 {len(signals)} signals")
    return signals


# ── News attention over time (the session room's race chart) ────────────────
# The same free GDELT DOC API, asked a different question: not "which
# articles" but "how many, day by day". TimelineVolRaw counts the articles
# that matched each day; TIMELINESMOOTH turns that into a moving average so a
# jagged news week becomes a line a room can read. Three months back at most.

def _gdelt_json(url: str, timeout: int = 20, retries: int = 1, backoff=None):
    """GET a GDELT DOC API URL and parse the JSON.

    GDELT answers its refusals — a rate limit, a malformed query, a phrase too
    short — as plain text, sometimes with a 429. Those raise with GDELT's own
    words, so the caller can tell "nothing matched" ({} / []) from "GDELT said
    no". A rate limit, and a request that ran out of time, are tried again
    after the waits in `backoff` (default: once, after six seconds); a refused
    query is not — asking again would get the same answer."""
    waits = list(backoff) if backoff else [6] * retries
    for attempt in range(len(waits) + 1):
        more = attempt < len(waits)
        req = urllib.request.Request(url, headers={"User-Agent": "Lighthouse/2.0"})
        _gdelt_gate()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", "replace").strip()[:180]
            except Exception:
                body = ""
            if exc.code in (429, 502, 503, 504) and more:
                time.sleep(waits[attempt])
                continue
            raise RuntimeError(f"GDELT answered {exc.code}: {body or exc.reason}")
        except (TimeoutError, OSError) as exc:          # socket.timeout and URLError are OSErrors
            if more:
                time.sleep(waits[attempt])
                continue
            timed = isinstance(exc, TimeoutError) or "timed out" in str(exc).lower()
            raise RuntimeError(f"GDELT did not answer in time ({timeout}s)" if timed else
                               f"GDELT could not be reached: {str(getattr(exc, 'reason', exc))[:120]}")
        text = raw.decode("utf-8", "replace").strip()
        if not text:
            return {}
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            if "limit requests" in text.lower() and more:
                time.sleep(waits[attempt])
                continue
            raise RuntimeError(f"GDELT did not return JSON: {text[:180]}")
    return {}


def gdelt_timeline(query: str, source_country: str = "", timespan: str = "3m",
                   smooth: int = 7, timeout: int = 75, backoff=(20, 45)) -> list:
    """How much news a query drew, day by day: [("YYYY-MM-DD", articles), ...],
    oldest first. With `smooth` > 1 each day is GDELT's moving average over
    that many days (at most 30). [] when nothing matched."""
    q = (query or "").strip()
    if not q:
        return []
    if source_country:
        q += f" sourcecountry:{source_country}"
    url = ("https://api.gdeltproject.org/api/v2/doc/doc?query=" + urllib.parse.quote(q)
           + f"&mode=timelinevolraw&format=json&timespan={timespan}")
    if smooth and int(smooth) > 1:
        url += f"&timelinesmooth={min(30, int(smooth))}"
    # Three months of daily counts is a heavy question for GDELT: half a
    # minute to answer is normal now, and a refusal means "come back later".
    data = _gdelt_json(url, timeout=timeout, backoff=backoff) or {}
    if data and "timeline" not in data and "query_details" not in data:
        # An answer in a shape we do not know must not pass for "no news":
        # that would draw silence where there is a misunderstanding.
        raise RuntimeError(f"GDELT answered without a timeline (keys: {', '.join(list(data)[:5])})")
    out: dict = {}
    for series in (data.get("timeline") or [])[:1]:          # VolRaw has one series
        for pt in series.get("data") or []:
            d = re.sub(r"\D", "", str(pt.get("date", "")))[:8]
            if len(d) != 8:
                continue
            try:
                v = float(pt.get("value") or 0)
            except (TypeError, ValueError):
                v = 0.0
            iso = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
            out[iso] = out.get(iso, 0.0) + max(0.0, v)
    return sorted(out.items())


def gdelt_top_article(query: str, start_day: str, end_day: str = "",
                      source_country: str = "", timeout: int = 45, backoff=(20,)) -> Optional[dict]:
    """The most relevant article for a query between two days (YYYY-MM-DD) —
    what drove a spike. None when GDELT has nothing with a title and a link."""
    a = re.sub(r"\D", "", start_day or "")[:8]
    b = re.sub(r"\D", "", end_day or start_day or "")[:8]
    q = (query or "").strip()
    if len(a) != 8 or len(b) != 8 or not q:
        return None
    if source_country:
        q += f" sourcecountry:{source_country}"
    url = ("https://api.gdeltproject.org/api/v2/doc/doc?query=" + urllib.parse.quote(q)
           + "&mode=artlist&maxrecords=8&format=json&sort=hybridrel"
           + f"&startdatetime={a}000000&enddatetime={b}235959")
    data = _gdelt_json(url, timeout=timeout, backoff=backoff) or {}
    for art in data.get("articles") or []:
        title = _clean_title(art.get("title", ""))
        if title and title != "(no title)" and art.get("url"):
            seen = re.sub(r"\D", "", str(art.get("seendate", "")))[:8]
            return {"title": title[:160], "url": art["url"], "domain": art.get("domain", "") or "",
                    "day": f"{seen[:4]}-{seen[4:6]}-{seen[6:8]}" if len(seen) == 8 else ""}
    return None


# ── TikTok (Apify actor — needs APIFY_API_TOKEN) ─────────────────────────────

def _fetch_tiktok_comments(video_url: str, api_token: str, max_comments: int = 10) -> str:
    """
    Fetch top comments for a TikTok video URL via Apify.
    Returns a formatted string to append to the signal content.
    Actor: apify/tiktok-comment-scraper
    """
    try:
        from apify_client import ApifyClient
        client = ApifyClient(api_token)
        run = client.actor("apify/tiktok-comment-scraper").call(
            run_input={"postURLs": [video_url], "commentsPerPost": max_comments},
        )

        comments = []
        for c in client.dataset(_run_dataset_id(run) or "").iterate_items():
            text = c.get("text") or c.get("commentText") or ""
            likes = c.get("diggCount") or c.get("likeCount") or 0
            if text:
                comments.append(f"  ↳ {text[:200]} ({likes:,} likes)")
        if comments:
            return "\n\nTop comments:\n" + "\n".join(comments[:max_comments])
    except Exception:
        pass
    return ""


def scrape_tiktok(
    topic: str,
    api_token: str,
    n: int = 20,
    fetch_comments: bool = True,
    client_tag: Optional[str] = None,
    callback: Optional[Callable] = None,
) -> list[Signal]:
    """
    Search TikTok for videos related to the topic via Apify.
    Actor: clockworks/free-tiktok-scraper (no auth required on actor side).
    If fetch_comments=True, enriches each signal with ~10 top comments
    (Buzzabout-style: comments as context for AI classification).
    Requires: APIFY_API_TOKEN secret.
    """
    if not api_token:
        return []
    if callback:
        callback(f"[TikTok] Searching '{topic[:40]}' via Apify…")
    signals: list[Signal] = []
    try:
        from apify_client import ApifyClient
        client = ApifyClient(api_token)
        run_input = {
            "searchQueries": [topic],
            "resultsPerPage": n,            # REQUIRED for keyword search — without it the actor returns ~1 result
            "maxItems": n,
            "shouldDownloadVideos": False,
            "shouldDownloadCovers": True,   # download to Apify storage → stable URL, bypasses TikTok CDN hotlink block
        }
        run = _apify_call(client.actor("clockworks/free-tiktok-scraper"),
                          run_input=run_input)
        # _run_dataset_id, not run.default_dataset_id: the client's own type hint
        # is `dict | None`, and attribute access on either blows up with an
        # AttributeError that the except below turns into a silent zero.
        _ds = _run_dataset_id(run)
        if not _ds:
            raise RuntimeError("Apify returned no dataset id for the TikTok run "
                               f"(call returned {type(run).__name__})")
        videos = list(client.dataset(_ds).iterate_items())
        for idx, item in enumerate(videos):
            vid_url = item.get("webVideoUrl") or item.get("authorMeta", {}).get("url", "")
            ts = item.get("createTimeISO") or datetime.now(tz=timezone.utc).isoformat()
            desc = item.get("text") or ""
            author = item.get("authorMeta", {}).get("name", "")
            plays = item.get("playCount") or 0
            likes = item.get("diggCount") or 0
            content = f"{desc}\n\nAuthor: @{author} | Views: {plays:,} | Likes: {likes:,}"

            # Enrich with comments (Buzzabout-style context enrichment)
            if fetch_comments and vid_url:
                if callback:
                    callback(f"[TikTok] Fetching comments for video {idx + 1}/{len(videos)}…")
                content += _fetch_tiktok_comments(vid_url, api_token, max_comments=10)

            signals.append(Signal(
                id=_make_id(vid_url, str(ts)),
                title=_clean_title(desc[:100], content),
                content=content.strip()[:4000],
                source="tiktok",
                url=vid_url,
                timestamp=str(ts),
                client_tag=client_tag,
                raw_meta={
                    "author": author,
                    "plays": plays,
                    "likes": likes,
                    "hashtags": item.get("hashtags", []),
                    "comments_enriched": fetch_comments,
                    "thumbnail": (
                        # When shouldDownloadCovers=True, Apify stores the image
                        # and returns a stable URL — check common field names
                        item.get("coverUrl")                               # top-level (downloaded)
                        or item.get("imageUrl")                            # alternative top-level
                        or item.get("videoMeta", {}).get("coverUrl")       # nested
                        or item.get("videoMeta", {}).get("originalCoverUrl")
                        or item.get("staticCoverUrl")
                        or item.get("originCoverUrl")
                        or item.get("covers", {}).get("default")
                        or item.get("covers", {}).get("origin")
                        or ""
                    ),
                },
            ))
    except Exception as exc:
        if callback:
            callback(f"[TikTok] Error: {exc}")
        raise            # the caller's tally reports it; silence looked like "no results"
    if callback:
        callback(f"[TikTok] ✓ {len(signals)} signals")
    return signals


# ── Instagram (Apify actor — needs APIFY_API_TOKEN) ───────────────────────────

def scrape_instagram(
    topic: str,
    api_token: str,
    n: int = 20,
    client_tag: Optional[str] = None,
    callback: Optional[Callable] = None,
    tags: Optional[list] = None,
) -> list[Signal]:
    """
    Search Instagram hashtags/posts related to the topic via Apify.
    Tries apify/instagram-hashtag-scraper with individual words AND full topic.
    `tags` (30 Nov): hashtags chosen upstream (the app asks the fast model for
    the tags people really post under) — used as given, instead of guessing
    them from the words of `topic`.
    Requires: APIFY_API_TOKEN secret.
    """
    if not api_token:
        return []
    if callback:
        callback(f"[Instagram] Searching '{topic[:40]}' via Apify…")
    signals: list[Signal] = []

    def _parse_ig_items(items):
        result = []
        for item in items:
            post_url = item.get("url") or item.get("shortCode", "")
            if post_url and not post_url.startswith("http"):
                post_url = f"https://www.instagram.com/p/{post_url}/"
            ts = item.get("timestamp") or datetime.now(tz=timezone.utc).isoformat()
            caption = (item.get("caption") or item.get("text") or "").strip()
            owner = item.get("ownerUsername") or item.get("username") or ""
            likes = item.get("likesCount") or item.get("likeCount") or 0
            comments = item.get("commentsCount") or item.get("commentCount") or 0
            if not caption and not post_url:
                continue
            content = f"{caption}\n\n@{owner} | Likes: {likes:,} | Comments: {comments:,}".strip()
            result.append(Signal(
                id=_make_id(post_url, str(ts)),
                title=_clean_title(caption[:100], content),
                content=content[:4000],
                source="instagram",
                url=post_url,
                timestamp=str(ts),
                client_tag=client_tag,
                raw_meta={
                    "owner": owner,
                    "likes": likes,
                    "comments": comments,
                    "hashtags": item.get("hashtags", []),
                    # Instagram CDN URLs are signed and expire within hours, but
                    # for FRESH scrapes they're still valid and load fine when
                    # routed through the wsrv.nl proxy (_tr_proxy_thumb). The UI
                    # falls back to the Instagram-branded gradient if the image
                    # fails, so returning the URL is the best of both worlds.
                    "thumbnail": (
                        item.get("displayUrl")
                        or item.get("thumbnailUrl")
                        or item.get("previewUrl")
                        or item.get("imageUrl")
                        or ""
                    ),
                },
            ))
        return result

    try:
        from apify_client import ApifyClient
        client = ApifyClient(api_token)

        # HASHTAGS, NOT A SENTENCE.
        # This used to glue the whole search phrase into one tag —
        # "Sparkling water Mineral with gas" became #sparklingwatermineralwithgas,
        # a hashtag nobody has ever posted under. That is why Instagram returned
        # one post while X returned sixteen: X does a text search, Instagram
        # needs a tag that real people actually use.
        #
        # So we try a few plausible tags instead: the two-word compound (the one
        # that usually exists — #sparklingwater), then a three-word compound, then
        # the longest single words. Dead tags cost nothing; they just return
        # nothing and the next one is tried.
        # THE COMPOUND IS BUILT FROM THE WRONG END.
        # This took words[0] + words[1], so "Mineral Sparkling Water" asked for
        # #mineralsparkling — a tag that barely exists — and never once asked
        # for #sparklingwater, which is THE tag for the category. The remaining
        # slots then went to the longest single words, which handed us
        # #sparkling: glitter, jewellery, makeup, personalities. A scan came
        # back with Evil Eye keyrings and a German company's staff announcement.
        #
        # A search reads category → product, so the product noun is at the END.
        # Adjacent pairs, last pair first, is the fix: #sparklingwater before
        # #mineralsparkling. Compounds also beat single words, because a
        # two-word tag is unambiguous where "sparkling" and "mineral" are not.
        # The apostrophe goes before the split (30 Nov): "women's sports" read as
        # women · s · sports and asked for #womensports, while the tag people use
        # is #womenssports.
        words = [w for w in re.findall(r"[a-z0-9]+", topic.lower().replace("’", "'").replace("'", ""))
                 if len(w) >= 3]
        # Only the two ENDS, never the middle. The search is category + product
        # glued together, and a pair straddling that seam is nonsense:
        # "Soft drinks Zero sugar cola" produced #drinkszero, which describes
        # nothing. The last pair is the product, the first pair is the category,
        # and everything between them crosses the join.
        pairs = []
        if len(words) >= 2:
            pairs.append(words[-2] + words[-1])       # product
            pairs.append(words[0] + words[1])         # category
        singles = sorted([w for w in words if len(w) >= 4], key=len, reverse=True)
        # The last word is the head noun — the most specific single word there
        # is — so it leads the singles regardless of length.
        if words and words[-1] in singles:
            singles.remove(words[-1])
            singles.insert(0, words[-1])
        guessed = list(dict.fromkeys(pairs + singles))[:3]
        if not guessed and words:
            guessed = [words[0]]
        # Tags handed in win. Letters, digits and underscores only (any
        # alphabet: #futebolfeminino), no "#", at most four.
        given = [re.sub(r"[^\w]", "", str(t).lower().lstrip("#")) for t in (tags or [])]
        given = list(dict.fromkeys(t for t in given if 3 <= len(t) <= 40))[:4]
        tags = given or guessed

        # COST CONTROL: the actor bills per result and resultsLimit applies PER
        # URL, so the budget is split across the tags rather than multiplied by
        # them. Three tags at 4 each ≈ 12 billed posts, about US$0.03.
        _per = max(2, -(-n // max(1, len(tags))) + 1)
        direct_urls = [f"https://www.instagram.com/explore/tags/{t}/" for t in tags]

        # I TRIED `search` + `searchType: "hashtag"` HERE AND IT MADE THINGS
        # WORSE — reverted. The idea was to let Instagram choose the tags
        # instead of us guessing them. In practice the actor went off doing
        # hashtag discovery, the run went from under a minute to several, and it
        # came back with ONE post instead of five. The scan went from 1m50 to
        # 4m30 and the section lost four cards.
        #
        # Worth recording why the original idea does not work either way:
        # Instagram has no public caption search, so there is no way to find a
        # post that mentions the phrase without tagging it. Guessed tags are the
        # only lever we have here; the honest improvement is to guess better.
        run_input = {
            "directUrls": direct_urls,
            "resultsType": "posts",
            "resultsLimit": _per,
            "addParentData": False,
        }
        run = _apify_call(client.actor("apify/instagram-scraper"),
                          run_input=run_input)
        # _run_dataset_id handles both the dict and the object the client returns
        # depending on version. Reading .default_dataset_id directly threw an
        # AttributeError on the dict form — swallowed by the except below, so it
        # looked exactly like "Instagram had nothing".
        _ds = _run_dataset_id(run)
        if not _ds:
            raise RuntimeError("Apify returned no dataset id for the Instagram run")
        items = list(client.dataset(_ds).iterate_items())
        signals = _parse_ig_items(items)
        # Which tag each post came from — so a future scan can be debugged
        # without guessing.
        for _sg in signals:
            _sg.raw_meta.setdefault("tags_tried", tags)
        # Dedupe: the same post can sit under two of the tags we asked for.
        _seen, _uniq = set(), []
        for _sg in signals:
            if _sg.url in _seen:
                continue
            _seen.add(_sg.url)
            _uniq.append(_sg)
        signals = _uniq[:n]
        if callback:
            callback(f"[Instagram] tags: {', '.join('#' + t for t in tags)}")

    except Exception as exc:
        if callback:
            callback(f"[Instagram] Error: {exc}")
        raise            # the caller's tally reports it; silence looked like "no results"
    if callback:
        callback(f"[Instagram] ✓ {len(signals)} signals")
    return signals


# ── Pinterest pins (Apify actor — OFF unless PINTEREST_SCRAPE = "1") ──────────
# Pinterest's terms forbid scraping without permission. The app therefore only
# calls this when a person has switched it on in the secrets, and never for a
# brief about Pinterest itself — that one reads Pinterest's own Trends API
# (pinterest.py). The actor is a community one and can be swapped without a
# code change: PINTEREST_APIFY_ACTOR names it, PINTEREST_APIFY_INPUT (JSON, with
# "{q}" and "{n}" in it) shapes its input if it differs from the default.

def _pin_get(item: dict, *paths):
    """The first non-empty value among dotted paths ("pinner.username")."""
    for p in paths:
        v = item
        for part in p.split("."):
            v = v.get(part) if isinstance(v, dict) else None
            if v is None:
                break
        if v not in (None, "", [], {}):
            return v
    return None


def _pin_int(v) -> int:
    try:
        return max(0, int(float(str(v).replace(",", ""))))
    except (TypeError, ValueError):
        return 0


def parse_pinterest_items(items: list, client_tag: Optional[str] = None) -> list["Signal"]:
    """Pins from any of the common Pinterest actors, as Signals.

    Field names differ from actor to actor, so each is looked for under the
    names the popular ones use. Promoted pins are adverts and are dropped. A pin
    whose date was not sent stays UNDATED rather than being stamped "now" — the
    window cannot vouch for it, and the brief says so."""
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        if it.get("result_type") not in (None, "pin"):
            continue
        if _pin_get(it, "isPromoted", "is_promoted", "promoted"):
            continue
        pid = str(_pin_get(it, "pinId", "pin_id", "id") or "")
        url = str(_pin_get(it, "url", "pinUrl", "pin_url") or "")
        if not url.startswith("http") and pid.isdigit():
            url = f"https://www.pinterest.com/pin/{pid}/"
        if "pinterest." not in url:
            continue
        title = re.sub(r"\s+", " ", str(_pin_get(it, "title", "gridTitle", "grid_title",
                                                 "seo_title") or "")).strip()
        desc = re.sub(r"\s+", " ", str(_pin_get(it, "description", "descriptionText",
                                                "closeup_description", "seo_description") or "")).strip()
        if not (title or desc):
            continue                    # an image with no words says nothing a brief can quote
        saves = _pin_int(_pin_get(it, "saveCount", "save_count", "saves", "repinCount", "repin_count",
                                  "aggregated_pin_data.aggregated_stats.saves"))
        comments = _pin_int(_pin_get(it, "commentCount", "comment_count", "comments"))
        link = str(_pin_get(it, "link", "outboundLink", "outbound_link") or "")
        domain = str(_pin_get(it, "domain") or "") or (
            urllib.parse.urlparse(link).netloc.replace("www.", "") if link.startswith("http") else "")
        who = str(_pin_get(it, "pinnerUsername", "pinner_username", "creator_username",
                           "pinner.username", "username") or "")
        board = str(_pin_get(it, "boardName", "board_name", "board.name") or "")
        ts = str(_pin_get(it, "createdAt", "created_at", "created", "date") or "")
        bits = [f"Saved {saves:,} times" if saves else "", f"from {domain}" if domain else "",
                f"on the board “{board}”" if board else ""]
        tail = " · ".join(b for b in bits if b)
        content = (f"{title}\n{desc}" if title and desc and desc != title else (desc or title))
        out.append(Signal(
            id=_make_id(url, ts), title=_clean_title(title or desc[:100], desc),
            content=(content + (f"\n\n{tail}" if tail else ""))[:4000], source="pinterest", url=url,
            timestamp=ts, client_tag=client_tag,
            raw_meta={"saves": saves, "comments": comments, "owner": who, "board": board,
                      "domain": domain, "link": link[:500],
                      "thumbnail": str(_pin_get(it, "imageUrl", "image_url", "image",
                                                "images.orig.url") or "")[:500]}))
    return out


def scrape_pinterest(
    topic: str,
    api_token: str,
    n: int = 12,
    client_tag: Optional[str] = None,
    callback: Optional[Callable] = None,
) -> list[Signal]:
    """Search Pinterest pins for a phrase through an Apify actor."""
    if not api_token:
        return []
    actor = (os.environ.get("PINTEREST_APIFY_ACTOR") or "crawloop/pinterest-scraper").strip()
    tmpl = (os.environ.get("PINTEREST_APIFY_INPUT") or "").strip()
    if tmpl:
        run_input = json.loads(tmpl.replace('"{n}"', str(int(n))).replace("{n}", str(int(n)))
                               .replace("{q}", json.dumps(topic)[1:-1]))
    else:
        run_input = {"searchQueries": [topic], "maxItems": int(n)}
    if callback:
        callback(f"[Pinterest] Searching '{topic[:40]}' via Apify ({actor})…")
    from apify_client import ApifyClient
    client = ApifyClient(api_token)
    run = _apify_call(client.actor(actor), run_input=run_input)
    _ds = _run_dataset_id(run)
    if not _ds:
        raise RuntimeError("Apify returned no dataset id for the Pinterest run")
    items = list(client.dataset(_ds).iterate_items())
    signals = parse_pinterest_items(items, client_tag)[:n]
    if callback:
        callback(f"[Pinterest] ✓ {len(signals)} pins")
    return signals


# ── X / Twitter (Apify actor — needs APIFY_API_TOKEN) ────────────────────────

def _run_dataset_id(run) -> Optional[str]:
    """Extract the default dataset id from an Apify actor run result.
    apify-client returns a dict in some versions and a typed object in others —
    support both so version upgrades never silently break retrieval.
    """
    if run is None:
        return None
    if isinstance(run, dict):
        return run.get("defaultDatasetId") or run.get("default_dataset_id")
    return (getattr(run, "default_dataset_id", None)
            or getattr(run, "defaultDatasetId", None))


def _x_pick(item: dict, *paths: str):
    """The first non-empty value among dotted paths ("user_info.screen_name")."""
    for p in paths:
        cur = item
        for k in p.split("."):
            cur = cur.get(k) if isinstance(cur, dict) else None
            if cur is None:
                break
        if cur not in (None, "", [], {}):
            return cur
    return None


def _x_int(v) -> int:
    """Counts arrive as 1234, "1234", "1,234" or "12.3K" depending on the actor."""
    if isinstance(v, bool) or v is None:
        return 0
    if isinstance(v, (int, float)):
        return int(v)
    s = str(v).strip().replace(",", "").upper()
    mult = 1
    if s.endswith("K"):
        mult, s = 1_000, s[:-1]
    elif s.endswith("M"):
        mult, s = 1_000_000, s[:-1]
    try:
        return int(float(s) * mult)
    except ValueError:
        return 0


def _parse_twitter_items(items: list, client_tag: Optional[str] = None) -> list["Signal"]:
    """Parse tweet items from any Apify Twitter actor into Signal objects.
    Handles field names from both danek/twitter-scraper and apidojo/tweet-scraper.

    30 Nov: the X cards had come in with no @ at all, no likes, and an address
    built from the bare id (x.com/i/web/status/…) — the danek actor's items
    now carry the name, the counts and the id under other keys (screen_name at
    the top or in user_info, favorites, tweet_id). Every known spelling is
    read, the handle falls back to the address, and the first item's keys ride
    along (raw_meta "x_keys") so the diagnostic shows what the actor sent.
    """
    signals: list[Signal] = []
    for n_item, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        # ── Text ── (covers every actor's field names)
        text = str(_x_pick(item, "text", "rawContent", "full_text", "fullText", "content",
                           "body", "tweet_text", "post_text", "legacy.full_text",
                           "tweet.full_text", "tweet.text") or "")
        # ── Author ──
        author_raw = item.get("author") or item.get("user")
        handle = _x_pick(item, "author.userName", "author.username", "author.screen_name",
                         "author.login", "user.screen_name", "user.username", "user.userName",
                         "user_info.screen_name", "user_info.username", "author_info.screen_name",
                         "screen_name", "username", "userName", "user_name",
                         "core.user_results.result.legacy.screen_name")
        if not handle and isinstance(author_raw, str):
            handle = author_raw
        handle = str(handle or "").lstrip("@").strip()
        # ── URL ──
        tweet_url = str(_x_pick(item, "url", "twitterUrl", "tweetUrl", "tweet_url",
                                "permanentUrl", "link", "post_url") or "")
        _tid = str(_x_pick(item, "id", "tweet_id", "id_str", "rest_id", "post_id") or "")
        if not tweet_url and _tid:
            # With the handle when we have it: the address people would share,
            # and the one the As posted embed links to.
            _h = re.sub(r"[^A-Za-z0-9_]", "", handle)
            tweet_url = (f"https://x.com/{_h}/status/{_tid}" if _h
                         else f"https://x.com/i/web/status/{_tid}")
        if not handle:
            _m = re.search(r"(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/status/", tweet_url)
            if _m and _m.group(1).lower() not in ("i", "web"):
                handle = _m.group(1)
        # ── Timestamp ──
        ts = (
            _x_pick(item, "date", "createdAt", "created_at", "timestamp", "legacy.created_at")
            or datetime.now(tz=timezone.utc).isoformat()
        )
        # ── Engagement ──
        likes = _x_int(_x_pick(item, "likes", "likeCount", "favorite_count", "favorites",
                               "favoriteCount", "legacy.favorite_count"))
        retweets = _x_int(_x_pick(item, "reposts", "retweetCount", "retweet_count", "retweets",
                                  "legacy.retweet_count"))
        replies = _x_int(_x_pick(item, "replies", "replyCount", "reply_count",
                                 "legacy.reply_count"))
        # Skip items with no content AND no URL
        if not text and not tweet_url:
            continue
        if not text:
            text = f"[Tweet] {tweet_url}"
        content = (
            f"{text}\n\n"
            f"@{handle} · Likes: {likes:,} · Retweets: {retweets:,} · Replies: {replies:,}"
        ).strip()
        meta = {"handle": handle, "likes": likes, "retweets": retweets, "replies": replies}
        if n_item == 0:
            meta["x_keys"] = sorted(str(k) for k in item.keys())[:24]
        signals.append(Signal(
            id=_make_id(tweet_url or text[:40], str(ts)),
            title=_clean_title(text[:100], content),
            content=content[:4000],
            source="twitter",
            url=tweet_url,
            timestamp=str(ts),
            client_tag=client_tag,
            raw_meta=meta,
        ))
    return signals


def scrape_twitter(
    topic: str,
    api_token: str,
    n: int = 20,
    client_tag: Optional[str] = None,
    callback: Optional[Callable] = None,
) -> list[Signal]:
    """
    Search X/Twitter for posts via Apify.
    Primary:  danek/twitter-scraper  (fast, no credentials needed)
    Fallback: apidojo/tweet-scraper  (if primary returns 0 items)
    Requires: APIFY_API_TOKEN secret.
    """
    if not api_token:
        return []
    if callback:
        callback(f"[X/Twitter] Searching '{topic[:40]}' via Apify…")
    signals: list[Signal] = []
    try:
        from apify_client import ApifyClient
        ac = ApifyClient(api_token)

        # ── Primary: danek/twitter-scraper ────────────────────────────────
        # Verified input schema (build 1.4.28): the search field is "query"
        # (a string), the sort is "search_type", and "max_posts" is required.
        # (searchTerms / search / maxItems are silently ignored by this actor.)
        _primary_msg = ""
        try:
            run = _apify_call(ac.actor("danek/twitter-scraper"), run_input={
                "query": topic,
                "search_type": "Top",   # Top | Latest | Media | People | Lists
                "max_posts": n,
            })
            _ds_id = _run_dataset_id(run)
            if not _ds_id:
                raise RuntimeError(f"No dataset id in run result (type={type(run).__name__})")
            items_list = list(ac.dataset(_ds_id).iterate_items())
            if callback:
                callback(f"[X/Twitter] danek actor → {len(items_list)} raw items")
            if items_list and callback:
                callback(f"[X/Twitter] Sample keys: {list(items_list[0].keys())[:12]}")
            signals = _parse_twitter_items(items_list, client_tag)
        except Exception as _primary_err:
            # Kept as text: Python deletes an `except … as` name when the block
            # ends, so the message below used to raise NameError instead of
            # reporting both actors' errors.
            _primary_msg = str(_primary_err)
            if callback:
                callback(f"[X/Twitter] Primary actor error: {_primary_err}")
            items_list = []

        # ── Fallback: apidojo/tweet-scraper ───────────────────────────────
        if not signals:
            if callback:
                callback("[X/Twitter] Trying apidojo/tweet-scraper as fallback…")
            try:
                run2 = _apify_call(ac.actor("apidojo/tweet-scraper"), run_input={
                    "searchTerms": [topic],
                    "maxItems": n,          # correct param (not maxTweets)
                    "sort": "Top",          # correct param (not queryType)
                })
                _ds_id2 = _run_dataset_id(run2)
                if not _ds_id2:
                    raise RuntimeError("No dataset id in fallback run result")
                items2 = list(ac.dataset(_ds_id2).iterate_items())
                if callback:
                    callback(f"[X/Twitter] apidojo actor → {len(items2)} raw items")
                signals = _parse_twitter_items(items2, client_tag)
            except Exception as _fallback_err:
                if callback:
                    callback(f"[X/Twitter] Fallback actor error: {_fallback_err}")
                # Both actors are gone. Swallowing here is why X reported a
                # clean "0" in the very run where the other two showed "✕" for
                # the same underlying cause — it hid the shared error.
                raise RuntimeError(
                    f"both X actors failed \u2014 danek: {_primary_msg or 'no posts'} \u00b7 "
                    f"apidojo: {_fallback_err}")

    except Exception as exc:
        if callback:
            callback(f"[X/Twitter] Error: {exc}")
        raise            # the caller's tally reports it; silence looked like "no results"
    if callback:
        callback(f"[X/Twitter] \u2713 {len(signals)} signals")
    return signals


# ── Exa.ai (needs EXA_API_KEY) ────────────────────────────────────────────────

def scrape_exa(
    topic: str,
    api_key: str,
    n: int = 15,
    client_tag: Optional[str] = None,
    callback: Optional[Callable] = None,
) -> list[Signal]:
    """Exa semantic search — finds high-quality web articles by meaning."""
    if not api_key:
        return []
    if callback:
        callback(f"[Exa] Searching '{topic[:40]}'…")
    signals: list[Signal] = []
    try:
        from exa_py import Exa
        exa = Exa(api_key)
        results = exa.search_and_contents(
            topic,
            num_results=n,
            text=True,
            highlights=True,
            use_autoprompt=True,
        )
        for r in results.results:
            url = r.url or ""
            ts = getattr(r, "published_date", None) or datetime.now(tz=timezone.utc).isoformat()
            title = getattr(r, "title", "") or ""
            text = getattr(r, "text", "") or ""
            highlights = getattr(r, "highlights", []) or []
            content = (text or " ".join(highlights))[:4000]
            signals.append(Signal(
                id=_make_id(url, str(ts)),
                title=_clean_title(title, content),
                content=content, source="exa",
                url=url, timestamp=str(ts), client_tag=client_tag,
                raw_meta={"score": getattr(r, "score", None)},
            ))
    except Exception as exc:
        if callback:
            callback(f"[Exa] Error: {exc}")
    if callback:
        callback(f"[Exa] ✓ {len(signals)} signals")
    return signals


# ── Google Trends (free, no auth — needs pytrends) ───────────────────────────

def scrape_google_trends(
    topic: str,
    geo: str = "",          # "" = worldwide; "GB" = UK; "US" = USA
    timeframe: str = "now 7-d",
    client_tag: Optional[str] = None,
    callback: Optional[Callable] = None,
) -> list[Signal]:
    """
    Pull Google Trends data for a topic.
    Returns two signal types:
      • One signal per trending search (real-time trending now)
      • One aggregate signal with keyword velocity over the past week
    Requires: pip install pytrends
    """
    if callback:
        callback(f"[Google Trends] Querying '{topic[:40]}' (geo={geo or 'WW'})…")
    signals: list[Signal] = []

    try:
        from pytrends.request import TrendReq
    except ImportError:
        if callback:
            callback("[Google Trends] pytrends not installed — skipping")
        return []

    try:
        # ── 1. Trending searches right now (by country) ──
        pt = TrendReq(hl="en-US", tz=0, retries=2, backoff_factor=0.5, timeout=(10, 25))
        country_map = {"GB": "united_kingdom", "US": "united_states",
                       "BR": "brazil", "": "united_states"}
        country_key = country_map.get(geo, "united_states")

        try:
            trending_df = pt.trending_searches(pn=country_key)
            now_ts = datetime.now(tz=timezone.utc).isoformat()
            for term in trending_df[0].tolist()[:20]:
                term = str(term).strip()
                if not term:
                    continue
                fake_url = f"https://trends.google.com/trends/explore?q={urllib.parse.quote(term)}&geo={geo}"
                signals.append(Signal(
                    id=_make_id(fake_url, now_ts),
                    title=f"Trending: {term}",
                    content=f"'{term}' is trending on Google Search right now ({geo or 'worldwide'}).",
                    source="google_trends",
                    url=fake_url,
                    timestamp=now_ts,
                    client_tag=client_tag,
                    raw_meta={"type": "trending_now", "term": term, "geo": geo},
                ))
        except Exception as exc:
            if callback:
                callback(f"[Google Trends] trending_searches error: {exc}")

        # ── 2. Interest over time for the topic keywords ──
        try:
            # Extract up to 5 keywords from topic string
            keywords = [w for w in topic.replace(",", " ").split() if len(w) > 3][:5]
            if not keywords:
                keywords = [topic[:40]]

            pt.build_payload(keywords[:5], timeframe=timeframe, geo=geo)
            iot = pt.interest_over_time()

            if not iot.empty:
                # Build a velocity signal: peak vs average
                for kw in keywords[:5]:
                    if kw not in iot.columns:
                        continue
                    series = iot[kw]
                    avg = float(series.mean())
                    peak = float(series.max())
                    recent = float(series.iloc[-1]) if len(series) else avg
                    velocity = round(recent / avg, 2) if avg > 0 else 1.0

                    trend_desc = "stable"
                    if velocity >= 1.5:
                        trend_desc = "rising fast 🔺"
                    elif velocity >= 1.2:
                        trend_desc = "rising 📈"
                    elif velocity <= 0.7:
                        trend_desc = "declining 📉"

                    ts = datetime.now(tz=timezone.utc).isoformat()
                    url = f"https://trends.google.com/trends/explore?q={urllib.parse.quote(kw)}&geo={geo}&date={timeframe}"
                    signals.append(Signal(
                        id=_make_id(url, ts),
                        title=f"Search velocity: '{kw}' — {trend_desc}",
                        content=(
                            f"Google Search interest for '{kw}' over the past 7 days: "
                            f"avg={avg:.0f}, peak={peak:.0f}, recent={recent:.0f}. "
                            f"Velocity index: {velocity}x ({trend_desc}). "
                            f"Geography: {geo or 'worldwide'}."
                        ),
                        source="google_trends",
                        url=url,
                        timestamp=ts,
                        client_tag=client_tag,
                        raw_meta={
                            "type": "velocity",
                            "keyword": kw,
                            "avg": avg,
                            "peak": peak,
                            "recent": recent,
                            "velocity_index": velocity,
                            "geo": geo,
                            "timeframe": timeframe,
                        },
                    ))
        except Exception as exc:
            if callback:
                callback(f"[Google Trends] interest_over_time error: {exc}")

    except Exception as exc:
        if callback:
            callback(f"[Google Trends] Error: {exc}")

    if callback:
        callback(f"[Google Trends] ✓ {len(signals)} signals")
    return signals


# ── Hacker News (free, no auth) ───────────────────────────────────────────────

def scrape_hacker_news(
    topic: str,
    n: int = 20,
    client_tag: Optional[str] = None,
    callback: Optional[Callable] = None,
    since: int = 0,
) -> list[Signal]:
    """
    Search Hacker News via the Algolia API (free, no auth).
    Good for tech/culture/startup signals with high-signal comment threads.

    `since` (unix seconds) is the scan's window. Without it Algolia searches the
    whole archive by relevance, and a 2014 thread outranks last month's.
    """
    if callback:
        callback(f"[Hacker News] Searching '{topic[:40]}'…")
    signals: list[Signal] = []

    try:
        q = urllib.parse.quote(topic)
        url = (
            f"https://hn.algolia.com/api/v1/search"
            f"?query={q}&tags=story&hitsPerPage={n}"
            f"&numericFilters=created_at_i>{max(0, int(since or 0))}"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "Lighthouse/2.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read())

        for hit in data.get("hits", []):
            story_url = hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID', '')}"
            ts_unix = hit.get("created_at_i", 0)
            ts = datetime.fromtimestamp(ts_unix, tz=timezone.utc).isoformat() if ts_unix else datetime.now(tz=timezone.utc).isoformat()
            title = hit.get("title") or ""
            points = hit.get("points") or 0
            num_comments = hit.get("num_comments") or 0
            content = (
                f"{title}\n\n"
                f"Points: {points} | Comments: {num_comments}\n"
                f"{hit.get('story_text') or ''}"
            ).strip()[:4000]

            signals.append(Signal(
                id=_make_id(story_url, ts),
                title=_clean_title(title, content),
                content=content,
                source="hacker_news",
                url=story_url,
                timestamp=ts,
                client_tag=client_tag,
                raw_meta={
                    "points": points,
                    "num_comments": num_comments,
                    "author": hit.get("author"),
                },
            ))
    except Exception as exc:
        if callback:
            callback(f"[Hacker News] Error: {exc}")

    if callback:
        callback(f"[Hacker News] ✓ {len(signals)} signals")
    return signals


# ── YouTube Trending (needs YOUTUBE_API_KEY) ──────────────────────────────────

def _fetch_youtube_transcript(video_id: str, max_chars: int = 1400) -> str:
    """Return an excerpt of a video's captions, or "" if unavailable.

    A YouTube search result only gives us a title and a truncated description,
    which says little about what was actually said. Captions carry the real
    content. Uses youtube-transcript-api (already a dependency, no key, no cost).

    Fails silently by design — plenty of videos have captions disabled, and
    YouTube also throttles caption requests from datacenter IPs, so this has to
    be a bonus rather than something the pipeline depends on.
    """
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except Exception:
        return ""
    try:
        api = YouTubeTranscriptApi()
        # prefer English, fall back to whatever the video actually has
        try:
            fetched = api.fetch(video_id, languages=["en", "en-US", "en-GB"])
        except Exception:
            fetched = api.fetch(video_id)
        parts = []
        for seg in fetched:
            txt = getattr(seg, "text", None) or (seg.get("text") if isinstance(seg, dict) else "")
            if txt:
                parts.append(str(txt).replace("\n", " ").strip())
        text = " ".join(p for p in parts if p)
        text = re.sub(r"\s+", " ", text).strip()
        text = re.sub(r"\[(Music|Applause|Laughter|Áudio|Music)\]", "", text, flags=re.I).strip()
        if len(text) > max_chars:
            text = text[:max_chars].rsplit(" ", 1)[0] + "…"
        return text
    except Exception:
        return ""


def scrape_youtube(
    topic: str,
    api_key: str,
    n: int = 15,
    region_code: str = "US",
    client_tag: Optional[str] = None,
    callback: Optional[Callable] = None,
    with_transcripts: bool = True,
    transcript_limit: int = 6,
    published_after: str = "",
) -> list[Signal]:
    """
    Search YouTube for videos related to the topic.
    Uses YouTube Data API v3 (free, 10k units/day quota).
    Get key at: console.cloud.google.com → APIs → YouTube Data API v3

    When `with_transcripts` is on, the first `transcript_limit` results are
    enriched with a caption excerpt — far richer signal than the description
    alone, at no API cost. Videos without captions simply keep their metadata.

    `published_after` (RFC 3339, e.g. 2025-10-23T00:00:00Z) is the scan's window.
    THIS IS WHERE THE 2019 TREND CAME FROM. The search asks for order=viewCount,
    and with no date floor that means the most-viewed videos of ALL TIME: a Puma
    basketball scan was handed the 2018-19 relaunch videos, and the brief wrote
    them up as a current. With the floor it is the most-viewed of the window.
    """
    if not api_key:
        return []
    if callback:
        callback(f"[YouTube] Searching '{topic[:40]}' (region={region_code})…")
    signals: list[Signal] = []
    n_transcripts = 0          # defined up front: the closing callback reads it
                               # even when the request itself blew up

    try:
        q = urllib.parse.quote(topic)
        url = (
            f"https://www.googleapis.com/youtube/v3/search"
            f"?part=snippet&q={q}&type=video&maxResults={n}"
            f"&regionCode={region_code}&relevanceLanguage=en"
            f"&order=viewCount&key={api_key}"
        )
        if published_after:
            url += "&publishedAfter=" + urllib.parse.quote(published_after, safe="")
        req = urllib.request.Request(url, headers={"User-Agent": "Lighthouse/2.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())

        # VIEW COUNTS, IN ONE EXTRA CALL.
        # search only returns snippets, so every YouTube signal arrived with no
        # engagement at all — which meant a kids' channel and a video with
        # millions of views were indistinguishable to anything downstream.
        # videos?part=statistics takes up to 50 ids at once and costs 1 quota
        # unit against search's 100, so this is close to free.
        _ids = [it.get("id", {}).get("videoId", "") for it in data.get("items", [])]
        _ids = [i for i in _ids if i]
        _stats: dict = {}
        if _ids:
            try:
                surl = (f"https://www.googleapis.com/youtube/v3/videos"
                        f"?part=statistics&id={','.join(_ids[:50])}&key={api_key}")
                sreq = urllib.request.Request(surl, headers={"User-Agent": "Lighthouse/2.0"})
                with urllib.request.urlopen(sreq, timeout=15) as sresp:
                    for v in json.loads(sresp.read()).get("items", []):
                        st = v.get("statistics", {}) or {}
                        _stats[v.get("id", "")] = {
                            "views": int(st.get("viewCount", 0) or 0),
                            "likes": int(st.get("likeCount", 0) or 0),
                            "comments": int(st.get("commentCount", 0) or 0),
                        }
            except Exception as _sexc:
                if callback:
                    callback(f"[YouTube] statistics unavailable: {_sexc}")

        for idx, item in enumerate(data.get("items", [])):
            vid_id = item.get("id", {}).get("videoId", "")
            if not vid_id:
                continue
            snippet = item.get("snippet", {})
            vid_url = f"https://www.youtube.com/watch?v={vid_id}"
            ts = snippet.get("publishedAt") or datetime.now(tz=timezone.utc).isoformat()
            title = snippet.get("title") or ""
            description = snippet.get("description") or ""
            content = f"{title}\n\n{description}".strip()

            # Captions for the first few results only — each one is an extra
            # round trip, and the top hits are the ones worth transcribing.
            transcript = ""
            if with_transcripts and idx < transcript_limit:
                if callback:
                    callback(f"[YouTube] Reading captions {idx + 1}/{transcript_limit}…")
                transcript = _fetch_youtube_transcript(vid_id)
                if transcript:
                    n_transcripts += 1
                    content += f"\n\nTRANSCRIPT: {transcript}"
            content = content.strip()[:4000]

            signals.append(Signal(
                id=_make_id(vid_url, ts),
                title=_clean_title(title, content),
                content=content,
                source="youtube",
                url=vid_url,
                timestamp=ts,
                client_tag=client_tag,
                raw_meta={
                    **_stats.get(vid_id, {}),
                    "channel": snippet.get("channelTitle"),
                    "region": region_code,
                    "has_transcript": bool(transcript),
                    "thumbnail": (
                        snippet.get("thumbnails", {}).get("medium", {}).get("url")
                        or snippet.get("thumbnails", {}).get("default", {}).get("url")
                        or f"https://i.ytimg.com/vi/{vid_id}/mqdefault.jpg"
                    ),
                },
            ))
    except Exception as exc:
        if callback:
            callback(f"[YouTube] Error: {exc}")

    if callback:
        extra = f" ({n_transcripts} with captions)" if with_transcripts and signals else ""
        callback(f"[YouTube] ✓ {len(signals)} signals{extra}")
    return signals


# ── Web (Firecrawl) — general web search + full page extraction ───────────────

def scrape_web(
    query: str,
    api_key: str,
    n: int = 10,
    client_tag: Optional[str] = None,
    callback: Optional[Callable] = None,
    tbs: str = "",
) -> list[Signal]:
    """General web search via Firecrawl.
    Returns titles, URLs and full page markdown — ideal for competitive
    research and topics not covered by platform-specific scrapers.
    Requires FIRECRAWL_API_KEY (free tier available at firecrawl.dev).

    `tbs` is the scan's window as a date range ("cdr:1,cd_min:…,cd_max:…").
    Search results carry no publication date here, so every page used to be
    stamped "now" and an article from 2019 looked like this morning's.
    """
    if not api_key:
        return []
    if callback:
        callback(f"[Web] Searching '{query[:50]}' via Firecrawl…")
    signals: list[Signal] = []
    try:
        from firecrawl import Firecrawl
        fc = Firecrawl(api_key=api_key)
        # THE SDK MOVED AND TOOK THE METHOD WITH IT.
        # This called fc.search(...) directly. In firecrawl-py 4.x the Firecrawl
        # class is a thin shell — search, scrape and the rest live on .v2, and
        # the only methods left on the top-level object are the academic-paper
        # ones. So the call raised AttributeError, the except below swallowed
        # it, and every scan reported "web 0" as though the web simply had
        # nothing to say. requirements.txt pins no version, so the upgrade
        # arrived on its own.
        _search = getattr(getattr(fc, "v2", None), "search", None) or getattr(fc, "search", None)
        if _search is None:
            raise RuntimeError("this firecrawl-py exposes no search method")
        if tbs:
            try:
                results = _search(query, limit=n, tbs=tbs)
            except TypeError:
                # An SDK without the date filter: search anyway — the scan
                # drops whatever it can date outside the window afterwards.
                results = _search(query, limit=n)
        else:
            results = _search(query, limit=n)

        # v2 answers with typed objects, v1 with dicts. Normalise both.
        def _get(o, *names, default=None):
            for nm in names:
                if isinstance(o, dict):
                    if o.get(nm) not in (None, ""):
                        return o[nm]
                else:
                    v = getattr(o, nm, None)
                    if v not in (None, ""):
                        return v
            return default

        pages = _get(results, "web", "data", default=None)
        if pages is None:
            pages = results if isinstance(results, list) else []
        for page in pages:
            url = _get(page, "url", "sourceURL", default="")
            if not url:
                continue
            meta    = _get(page, "metadata", default={}) or {}
            title   = _get(page, "title", default="") or _get(meta, "title", default="")
            content = (_get(page, "markdown", "content", "description", default="")
                       or _get(meta, "description", default=""))
            # Prefer og:image for thumbnail, fall back to screenshot
            thumbnail = (_get(meta, "og_image", "ogImage", default="")
                         or _get(page, "screenshot", default=""))
            ts = (_get(meta, "publishedTime", "modifiedTime", default="")
                  or datetime.now(tz=timezone.utc).isoformat())
            signals.append(Signal(
                id=_make_id(url, str(ts)),
                title=_clean_title(title, content),
                content=content[:4000], source="web",
                url=url, timestamp=str(ts), client_tag=client_tag,
                raw_meta={"thumbnail": thumbnail},
            ))
    except Exception as exc:
        if callback:
            callback(f"[Web] Error: {exc}")
        raise            # the caller's tally reports it; silence read as "no results"
    if callback:
        callback(f"[Web] ✓ {len(signals)} signals")
    return signals


# ══════════════════════════════════════════════════════════════════════════════
# DEDUPLICATION
# ══════════════════════════════════════════════════════════════════════════════

def _deduplicate(signals: list[Signal]) -> list[Signal]:
    """Remove duplicates by id, then by URL."""
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()
    out: list[Signal] = []
    for s in signals:
        if s.id in seen_ids or (s.url and s.url in seen_urls):
            continue
        seen_ids.add(s.id)
        if s.url:
            seen_urls.add(s.url)
        out.append(s)
    return out


# ══════════════════════════════════════════════════════════════════════════════
# SAVE
# ══════════════════════════════════════════════════════════════════════════════

def _save_signals(signals: list[Signal], callback: Optional[Callable] = None):
    """Save to Supabase (primary) + jsonl file (backup)."""
    dicts = [asdict(s) for s in signals]

    # ── Supabase ──
    try:
        import db
        if db.use_supabase():
            db.bulk_save_signals(dicts)
            if callback:
                callback(f"[DB] ✓ {len(dicts)} signals saved to Supabase")
        else:
            if callback:
                callback("[DB] Supabase not configured — using file fallback")
    except Exception as exc:
        if callback:
            callback(f"[DB] Supabase error: {exc}")

    # ── jsonl file backup ──
    try:
        os.makedirs("data", exist_ok=True)
        with open("data/signals.jsonl", "a") as f:
            for d in dicts:
                f.write(json.dumps(d, ensure_ascii=False) + "\n")
        if callback:
            callback(f"[File] ✓ {len(dicts)} signals appended to data/signals.jsonl")
    except Exception as exc:
        if callback:
            callback(f"[File] Write error: {exc}")


# ══════════════════════════════════════════════════════════════════════════════
# MAIN ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════════

def run_ingestion(
    topic: str,
    client_tag: Optional[str] = None,
    limit: int = 80,
    use_reddit: bool = True,
    use_rss: bool = True,
    use_gdelt: bool = True,
    use_exa: bool = True,
    use_google_trends: bool = True,
    use_hacker_news: bool = True,
    use_youtube: bool = False,
    use_tiktok: bool = False,
    use_instagram: bool = False,
    use_twitter: bool = False,
    tiktok_comments: bool = True,   # enrich TikTok signals with top comments
    trends_geo: str = "",           # "" = worldwide, "GB", "US", "BR", etc.
    youtube_region: str = "US",
    extra_subreddits: Optional[list[str]] = None,
    extra_rss_feeds: Optional[list[tuple[str, str]]] = None,
    callback: Optional[Callable] = None,
) -> dict:
    """
    Run a full ingestion sweep for a topic.

    Returns:
        {"total": int, "by_source": {"reddit": int, ...}, "signals": [Signal, ...]}
    """
    if callback:
        callback(f"🗼 Starting ingestion sweep for: '{topic}'")
        callback(f"   Client tag: {client_tag or 'none'}")

    all_signals: list[Signal] = []
    counts: dict[str, int] = {}

    exa_key     = os.environ.get("EXA_API_KEY", "")
    youtube_key = os.environ.get("YOUTUBE_API_KEY", "")
    apify_key   = os.environ.get("APIFY_API_TOKEN", "")

    if use_reddit:
        subs = (extra_subreddits or []) + _DEFAULT_SUBREDDITS
        r = scrape_reddit(topic, subreddits=subs[:12], max_items=25,
                          client_tag=client_tag, callback=callback)
        all_signals.extend(r)
        counts["reddit"] = len(r)

    if use_rss:
        feeds = (extra_rss_feeds or []) + _DEFAULT_RSS_FEEDS
        r = scrape_rss(feeds=feeds, max_items_per_feed=5,
                       client_tag=client_tag, callback=callback)
        all_signals.extend(r)
        counts["rss"] = len(r)

    if use_gdelt:
        r = scrape_gdelt(topic, n=20, client_tag=client_tag, callback=callback)
        all_signals.extend(r)
        counts["gdelt"] = len(r)

    if use_google_trends:
        r = scrape_google_trends(topic, geo=trends_geo,
                                 client_tag=client_tag, callback=callback)
        all_signals.extend(r)
        counts["google_trends"] = len(r)

    if use_hacker_news:
        r = scrape_hacker_news(topic, n=15, client_tag=client_tag, callback=callback)
        all_signals.extend(r)
        counts["hacker_news"] = len(r)

    if use_exa and exa_key:
        r = scrape_exa(topic, api_key=exa_key, n=15,
                       client_tag=client_tag, callback=callback)
        all_signals.extend(r)
        counts["exa"] = len(r)

    if use_youtube and youtube_key:
        # Split topic by comma and search each term individually
        # (YouTube API doesn't handle comma-separated multi-topic strings well)
        _yt_terms = [t.strip() for t in topic.split(",") if t.strip()][:3]
        _yt_seen_ids: set = set()
        _yt_count = 0
        for _yt_term in _yt_terms:
            for sig in scrape_youtube(_yt_term, api_key=youtube_key, n=10,
                                      region_code=youtube_region,
                                      client_tag=client_tag, callback=callback):
                if sig.id not in _yt_seen_ids:
                    _yt_seen_ids.add(sig.id)
                    all_signals.append(sig)
                    _yt_count += 1
        counts["youtube"] = _yt_count

    if use_tiktok and apify_key:
        r = scrape_tiktok(topic, api_token=apify_key, n=20,
                          fetch_comments=tiktok_comments,
                          client_tag=client_tag, callback=callback)
        all_signals.extend(r)
        counts["tiktok"] = len(r)

    if use_instagram and apify_key:
        r = scrape_instagram(topic, api_token=apify_key, n=20,
                             client_tag=client_tag, callback=callback)
        all_signals.extend(r)
        counts["instagram"] = len(r)

    if use_twitter and apify_key:
        # Use first term only — long comma-separated strings return noResults on Twitter
        _tw_term = topic.split(",")[0].strip()
        r = scrape_twitter(_tw_term, api_token=apify_key, n=20,
                           client_tag=client_tag, callback=callback)
        all_signals.extend(r)
        counts["twitter"] = len(r)

    # Deduplicate and limit
    all_signals = _deduplicate(all_signals)[:limit]

    if callback:
        callback(f"\n✅ {len(all_signals)} unique signals after dedup")

    # Save
    _save_signals(all_signals, callback=callback)

    return {
        "total": len(all_signals),
        "by_source": counts,
        "signals": all_signals,
    }


# ══════════════════════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    from dotenv import load_dotenv
    load_dotenv()

    parser = argparse.ArgumentParser(description="Lighthouse Signal Ingestion")
    parser.add_argument("--topic",  required=True, help="Topic / focus brief to search")
    parser.add_argument("--client", default="",    help="Client tag (e.g. 'Heinz_UK')")
    parser.add_argument("--limit",  type=int, default=80, help="Max signals to save")
    parser.add_argument("--no-reddit",        action="store_true")
    parser.add_argument("--no-rss",           action="store_true")
    parser.add_argument("--no-gdelt",         action="store_true")
    parser.add_argument("--no-exa",           action="store_true")
    parser.add_argument("--no-trends",        action="store_true")
    parser.add_argument("--no-hn",            action="store_true")
    parser.add_argument("--youtube",          action="store_true", help="Enable YouTube (needs YOUTUBE_API_KEY)")
    parser.add_argument("--geo",              default="",  help="Google Trends geo (e.g. GB, US). Default=worldwide")
    parser.add_argument("--youtube-region",   default="US")
    args = parser.parse_args()

    result = run_ingestion(
        topic=args.topic,
        client_tag=args.client or None,
        limit=args.limit,
        use_reddit=not args.no_reddit,
        use_rss=not args.no_rss,
        use_gdelt=not args.no_gdelt,
        use_exa=not args.no_exa,
        use_google_trends=not args.no_trends,
        use_hacker_news=not args.no_hn,
        use_youtube=args.youtube,
        trends_geo=args.geo,
        youtube_region=args.youtube_region,
        callback=print,
    )

    print(f"\n── Summary ──")
    for src, cnt in result["by_source"].items():
        print(f"  {src:10s}: {cnt} signals")
    print(f"  {'total':10s}: {result['total']} signals saved")
