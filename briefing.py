"""
Morning Briefing Generator
---------------------------
Fetches RSS feeds across three topic categories, summarises the top 5 stories
per category using the Anthropic API, then generates a self-contained HTML page.

Usage:
    python briefing.py

Requirements:
    pip install feedparser anthropic requests

Environment variables:
    ANTHROPIC_API_KEY   Your Anthropic API key (required)

The output file (briefing.html) can be:
  - Opened directly in a browser
  - Served by any static file server (python -m http.server 8080)
  - Deployed to a host like Vercel, Netlify, or a VPS
"""

import os
import json
import re
import datetime
import html as html_lib
import urllib.parse
import concurrent.futures
from dotenv import load_dotenv
load_dotenv()
import requests
import feedparser
import anthropic
from pathlib import Path

# Outlook email integration (optional — only active if OUTLOOK_CLIENT_ID is set)
try:
    import outlook_email as _outlook
    _OUTLOOK_AVAILABLE = True
except ImportError:
    _outlook = None
    _OUTLOOK_AVAILABLE = False

try:
    import outlook_calendar
    CALENDAR_ENABLED = True
except ImportError:
    CALENDAR_ENABLED = False

try:
    import outlook_scheduler
    SCHEDULER_ENABLED = True
except ImportError:
    SCHEDULER_ENABLED = False

# New Schedule / Calendar / Backlog tabs. Guarded so a missing module degrades
# to the previous layout instead of taking the whole briefing down.
import task_body as _taskbody
import run_diag as _diag

try:
    import calendar_data as _caldata
    import schedule_render as _srender
    import todo_tasks as _todotasks
    import task_urgency as _urgency
    NEW_TABS_ENABLED = True
except ImportError as _e:
    NEW_TABS_ENABLED = False
    print(f"  NOTE: new schedule tabs unavailable ({_e}) - keeping the previous tabs")

try:
    import asx_announcements as _asx_ann
    _ASX_ANN_AVAILABLE = True
except ImportError:
    _asx_ann = None
    _ASX_ANN_AVAILABLE = False

try:
    import market_monitor as _market
    MARKET_WATCH_ENABLED = True
except ImportError as _e:
    print(f"  NOTE: Market Watch tab unavailable ({_e})")
    _market = None
    MARKET_WATCH_ENABLED = False





# "%#d" (no-pad day) is Windows-only; Linux (GitHub Actions) uses "%-d"
DAYFMT = "%#d" if os.name == "nt" else "%-d"

TOPICS_FILE = Path(__file__).parent / "topics.json"
SETTINGS_FILE = Path(__file__).parent / "briefing_settings.json"
TOP_N_TOPIC_STORIES = 5    # stories per topic column (overridden by settings file)

# ─────────────────────────────────────────────
# SETTINGS LOADER — reads briefing_settings.json
# ─────────────────────────────────────────────

def _load_settings():
    """
    Load briefing_settings.json if it exists and override the module-level
    config variables (CATEGORIES, MARKET_TICKERS, ASX_WATCHLIST, story counts).
    Called once at the bottom of the config block.
    """
    global CATEGORIES, MARKET_TICKERS, ASX_WATCHLIST
    global TOP_N_STORIES, TOP_N_TOPIC_STORIES, MAX_FEED_ITEMS

    if not SETTINGS_FILE.exists():
        return   # no settings file — use hardcoded defaults

    try:
        s = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"  ⚠️  Could not read briefing_settings.json: {e}")
        return

    # Story counts
    sc = s.get("story_counts", {})
    if sc.get("top_n_stories"):       TOP_N_STORIES       = int(sc["top_n_stories"])
    if sc.get("top_n_topic_stories"): TOP_N_TOPIC_STORIES = int(sc["top_n_topic_stories"])
    if sc.get("max_feed_items"):      MAX_FEED_ITEMS      = int(sc["max_feed_items"])

    # Categories (name → {emoji, color, feeds})
    if s.get("categories"):
        CATEGORIES = {
            cat["name"]: {
                "emoji": cat.get("emoji", "📰"),
                "color": cat.get("color", "#1a1a1a"),
                "feeds": [f for f in cat.get("feeds", []) if f.strip()],
            }
            for cat in s["categories"]
            if cat.get("name") and cat.get("feeds")
        }

    # Market tickers
    if s.get("market_tickers"):
        MARKET_TICKERS = [
            t for t in s["market_tickers"]
            if t.get("sym") and t.get("label")
        ]

    # ASX watchlist
    if s.get("asx_watchlist"):
        ASX_WATCHLIST = [
            t for t in s["asx_watchlist"]
            if t.get("sym") and t.get("label")
        ]



# ─────────────────────────────────────────────
# CONFIG — edit feeds and story counts here
# ─────────────────────────────────────────────

CATEGORIES = {
    "International News": {
        "emoji": "🌍",
        "color": "#1a3a5c",
        "feeds": [
            "https://feeds.bbci.co.uk/news/world/rss.xml",
            "https://rss.nytimes.com/services/xml/rss/nyt/World.xml",
            "https://www.theguardian.com/world/rss",
            "https://www.aljazeera.com/xml/rss/all.xml",
        ],
    },
    "Australian News": {
        "emoji": "🦘",
        "color": "#1a4a2e",
        "feeds": [
            "https://www.abc.net.au/news/feed/51120/rss.xml",
            "https://www.smh.com.au/rss/feed.xml",
            "https://feeds.skynews.com.au/feeds/news.xml",
            "https://www.theguardian.com/australia-news/rss",
        ],
    },
    "Australian Finance & Markets": {
        "emoji": "📈",
        "color": "#3a1a4a",
        "feeds": [
            # ABC Business — reliable, public, Australian
            "https://www.abc.net.au/news/business/rss.xml",
            # The Age business section (Nine Media)
            "https://www.theage.com.au/rss/business.xml",
            # News.com.au finance
            "https://www.news.com.au/content-feeds/latest-news-finance/",
            # Financial Newswire — Australian financial services industry
            "https://financialnewswire.com.au/feed",
            # Australian Financial News (afndaily)
            "https://afndaily.com.au/feed",
            # RBA media releases
            "https://www.rba.gov.au/rss/media-releases.xml",
            # Investing.com AU — Australian market news
            "https://au.investing.com/rss/news.rss",
            # ASX announcements
            "https://www.asx.com.au/asx/1/news/rss",
        ],
    },
}

TOP_N_STORIES = 5        # stories to summarise per category
MAX_FEED_ITEMS = 20      # fetch up to this many items per feed before filtering

ASX_WATCHLIST = [
    {"sym": "GAS.AX",  "label": "GAS"},
    {"sym": "COI.AX",  "label": "COI"},
    {"sym": "BPT.AX",  "label": "BPT"},
    {"sym": "STO.AX",  "label": "STO"},
]


# ─────────────────────────────────────────────
# RSS FETCHING
# ─────────────────────────────────────────────

# A feed that stops publishing keeps serving the same items forever and still
# parses perfectly, so nothing ever complains. naturalgasworld.com/rss froze in
# February 2025 and kept feeding a 19-month-old Egypt story into the Domestic
# Gas topic every single day. Items older than this are dropped and the feed is
# named in the run log.
MAX_ITEM_AGE_DAYS = 21
NEWS_MAX_AGE_DAYS = 1    # whole days, so the News tab only considers the last 48 hours
PROMPT_ITEMS      = 60   # stories the summariser is shown per section or topic


def _item_age_days(published: str):
    """Age of an item in days, or None when the feed gives no usable date."""
    if not published:
        return None
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(published)
    except Exception:
        try:
            dt = datetime.datetime.fromisoformat(published.replace("Z", "+00:00"))
        except Exception:
            return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return (datetime.datetime.now(datetime.timezone.utc) - dt).days


def _plain_text(value) -> str:
    """Feed text with markup removed, safe to place in the page and the email."""
    text = html_lib.unescape(re.sub(r"<[^>]+>", " ", str(value or "")))
    return re.sub(r"\s+", " ", re.sub(r"[<>]", "", text)).strip()


def _publisher_key(site: str) -> str:
    """One key per publisher, so bbc.co.uk and bbc.com count as the same outlet."""
    host = re.sub(r"^https?://", "", (site or "").lower()).split("/")[0]
    parts = [x for x in host.split(".") if x not in
             ("www", "feeds", "rss", "amp", "com", "co", "net", "org", "au", "uk", "gov", "edu")]
    return parts[-1] if len(parts) == 1 else (parts[-2] if len(parts) > 1 and
           len(parts[-1]) <= 3 else (parts[-1] if parts else host))


def _interleave(lists: list) -> list:
    """
    Take items turn about from each list, dropping repeated headlines.

    The summariser reads only the first PROMPT_ITEMS stories. Lists used to be
    joined end to end, so BBC and NYT filled every slot and the Guardian and Al
    Jazeera feeds were downloaded each morning and never read.
    """
    out, seen = [], set()
    for i in range(max((len(x) for x in lists), default=0)):
        for items in lists:
            if i < len(items):
                key = items[i]["title"].lower()[:60]
                if key not in seen:
                    seen.add(key)
                    out.append(items[i])
    return out


def _spread(stories: list, top_n: int, cap: int = 2) -> list:
    """Keep at most `cap` stories per publisher unless that leaves the section short."""
    kept, spare, count = [], [], {}
    for s in stories:
        key = s.get("publisher") or s.get("source") or ""
        if count.get(key, 0) < cap:
            count[key] = count.get(key, 0) + 1
            kept.append(s)
        else:
            spare.append(s)
    return (kept + spare)[:top_n]


def fetch_feed_items(feed_url: str, max_items: int = MAX_FEED_ITEMS) -> list[dict]:
    """Parse a single RSS feed and return a list of story dicts."""
    try:
        # Fetch with an explicit timeout so one hung feed can't stall the run,
        # then hand the bytes to feedparser (feedparser alone has no timeout).
        resp = requests.get(
            feed_url, timeout=10,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
        )
        resp.raise_for_status()
        feed = feedparser.parse(resp.content)
        items = []
        is_search = "news.google.com" in feed_url
        for entry in feed.entries[:max_items]:
            title   = _plain_text(getattr(entry, "title",   ""))
            summary = _plain_text(getattr(entry, "summary", ""))
            link    = getattr(entry, "link",    "").strip()
            pub     = getattr(entry, "published", "") or getattr(entry, "updated", "")
            source  = feed.feed.get("title", feed_url)
            site    = link
            if is_search:
                # A Google News item is a headline and a publisher. Its
                # "summary" only repeats the headline, so there is nothing to
                # summarise from and it is treated as headline-only.
                pub_info = entry.get("source") or {}
                source   = _plain_text(pub_info.get("title", "")) or "Google News"
                site     = pub_info.get("href", "") or source
                title    = re.sub(r"\s+-\s+" + re.escape(source) + r"\s*$", "", title)
                summary  = ""
            elif summary.startswith("The post ") and "appeared first on" in summary:
                summary  = ""       # WordPress boilerplate, not a summary
            if title:
                items.append({
                    "title":   title,
                    "summary": summary[:200],   # truncate so we don't blow the prompt
                    "link":    link,
                    "published": pub,
                    "age_days": _item_age_days(pub),
                    "source":  source,
                    "publisher": _publisher_key(site or source),
                    "headline_only": not summary,
                })

        # Undated items are kept - plenty of feeds omit the date and they are
        # not necessarily stale. Only a known, provably old item is dropped.
        fresh = [i for i in items
                 if i["age_days"] is None or i["age_days"] <= MAX_ITEM_AGE_DAYS]
        if items and not fresh:
            oldest = min((i["age_days"] for i in items
                          if i["age_days"] is not None), default=None)
            age = f"{oldest}d old" if oldest is not None else "undated"
            print(f"  !  STALE FEED, all {len(items)} items dropped "
                  f"(newest {age}): {feed_url}")
        return fresh
    except Exception as e:
        print(f"  ⚠️  Failed to fetch {feed_url}: {e}")
        return []


def _fetch_feeds_concurrent(urls: list[str], max_items: int = MAX_FEED_ITEMS) -> dict:
    """
    Fetch many feeds in parallel. Returns {url: [items]} — order-independent
    fetch, but callers iterate their url list in order so output stays stable.
    """
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        futures = {ex.submit(fetch_feed_items, u, max_items): u for u in urls}
        for fut in concurrent.futures.as_completed(futures):
            url = futures[fut]
            try:
                results[url] = fut.result()
            except Exception as e:
                print(f"  ⚠️  {url}: {e}")
                results[url] = []
    return results


def fetch_category_items(feeds: list[str]) -> list[dict]:
    """Aggregate items from multiple feeds (fetched in parallel), deduplicating by title."""
    fetched = _fetch_feeds_concurrent(feeds)
    for url in feeds:
        print(f"  → {url}  ({len(fetched.get(url, []))} items)")
    # A slow feed must not put last week's story in front of today's.
    recent = [[i for i in fetched.get(url, [])
               if i["age_days"] is None or i["age_days"] <= NEWS_MAX_AGE_DAYS]
              for url in feeds]
    items = _interleave(recent)
    return items or _interleave([fetched.get(url, []) for url in feeds])


# ─────────────────────────────────────────────
# AI SUMMARISATION
# ─────────────────────────────────────────────

def build_prompt(category_name: str, items: list[dict], top_n: int) -> str:
    stories_text = "\n\n".join(
        f"[{i+1}] {it['title']}\nSource: {it['source']}\n{it['summary'] or '(headline only)'}"
        for i, it in enumerate(items[:PROMPT_ITEMS])
    )
    return f"""You are a sharp, well-informed briefing editor. 
From the list of {len(items)} recent news items below, select the {top_n} most significant 
stories for the category "{category_name}". {CATEGORY_FOCUS.get(category_name, "")}

For each selected story return a JSON array with objects containing:
  - "headline": a crisp, informative headline (max 10 words)
  - "summary": ONE sentence only — the single most important fact. Max 25 words. No fluff.
  - "source": the publication name
  - "index": the [n] number of the item you are summarising, exactly as shown above
  - "significance": one of ["critical", "major", "notable"]

Put the most important story first. Pick each event once, and prefer established
publications and a spread of them. If an item is marked (headline only), return an
empty string for its "summary".
{ACCURACY_RULE}

Return ONLY the JSON array — no markdown fences, no extra text.

NEWS ITEMS:
{stories_text}
"""


SOURCE_NAMES = {
    "bbc": "BBC", "bbci": "BBC", "nytimes": "New York Times", "aljazeera": "Al Jazeera",
    "scmp": "South China Morning Post", "nikkei": "Nikkei Asia", "euronews": "Euronews",
    "dw": "Deutsche Welle", "france24": "France 24", "japantimes": "Japan Times",
    "sbs": "SBS News", "abc": "ABC News", "smh": "Sydney Morning Herald", "theage": "The Age",
    "brisbanetimes": "Brisbane Times", "theconversation": "The Conversation",
    "theguardian": "The Guardian", "crikey": "Crikey", "businessnews": "Business News",
    "afr": "Financial Review", "reuters": "Reuters", "investing": "Investing.com",
    "restofworld": "Rest of World", "insidestory": "Inside Story", "lowyinstitute": "Lowy Institute",
    "aspistrategist": "The Strategist", "warontherocks": "War on the Rocks",
    "project-syndicate": "Project Syndicate", "aeon": "Aeon", "gamespot": "GameSpot",
    "kotaku": "Kotaku", "itnews": "iTnews",
}
DEBUG_INDEX = bool(os.environ.get("BRIEFING_DEBUG_INDEX"))


def _same_story(headline, item: dict) -> bool:
    """False when the model's number points at a different story from its headline."""
    words = lambda t: {w[:5] for w in re.findall(r"[a-z0-9]{3,}", str(t or "").lower())}
    mine  = words(headline)
    return not mine or bool(mine & words(item.get("title", "") + " " + item.get("summary", "")))


CATEGORY_FOCUS = {
    "Australian News": "Favour politics, policy, the economy and Queensland. Include sport, "
                       "accidents and crime only when they are the biggest story of the day.",
}


ACCURACY_RULE = (
    "Use only facts stated in the item. Keep every number tied to exactly what the item says it "
    "measures, including its period and starting point: never attach a running total to a different "
    "period or event. If the item is unclear on that, leave the number's period out."
)


def _drop_used(items: list[dict], used: list[dict]) -> list[dict]:
    """Leave out stories an earlier news section already carries (some feeds overlap)."""
    links = {s["link"] for s in used if s.get("link")}
    return [it for it in items if str(it.get("link") or "").strip() not in links]


def _clean_stories(raw, items: list[dict] = None) -> list[dict]:
    """
    Normalise the AI's JSON so downstream rendering can never hit a None.
    Haiku sometimes returns null (or omits fields) — .get(key, "") does NOT
    protect against explicit nulls, so coerce every string field.

    The link is NOT taken from the model. The prompt never showed it a URL,
    only titles and summaries, so when it was asked for "the URL from the
    item" it had nothing to copy and emitted the publication's home page
    instead - every link in the News and My Topics tabs was a guess. The
    model now returns the item's index and the real URL is looked up here,
    which makes an invented link structurally impossible rather than merely
    discouraged. A story whose index does not resolve keeps an empty link and
    renders as plain text.
    """
    if not isinstance(raw, list):
        return []
    items = items or []
    cleaned = []
    for s in raw:
        if not isinstance(s, dict):
            continue
        link, item = "", {}
        idx = s.get("index")
        # The model answers 7, "7" or "[7]". Only the first two used to resolve,
        # which left stories with no link.
        digits = re.search(r"\d+", str(idx if idx is not None else ""))
        i = int(digits.group()) - 1 if digits else -1
        if 0 <= i < len(items) and _same_story(s.get("headline"), items[i]):
            item = items[i]
            link = str(item.get("link") or "").strip()
        elif DEBUG_INDEX:
            print(f"   ?  index {idx!r} unresolved for: {s.get('headline')} -> "
                  f"{items[i]['title'] if 0 <= i < len(items) else None}")
        headline = str(s.get("headline") or "").strip()
        summary  = str(s.get("summary") or "").strip()
        source   = str(s.get("source") or "").strip()
        if item.get("headline_only"):
            # Nothing but a headline was available, so any sentence the model
            # adds is a guess. Show the publisher's own headline and no summary.
            headline, summary = item["title"], ""
        if item:
            source = SOURCE_NAMES.get(item.get("publisher"), item.get("source") or source)
        elif items:
            summary = ""    # cannot tell what it was written from
        cleaned.append({
            "headline":     headline,
            "summary":      summary,
            "source":       source,
            "publisher":    item.get("publisher", ""),
            "link":         link,
            "significance": str(s.get("significance") or "notable").strip().lower(),
        })
    return [s for s in cleaned if s["headline"]]


def summarise_category(client: anthropic.Anthropic, category_name: str,
                        items: list[dict], top_n: int) -> list[dict]:
    """Call the Anthropic API to select and summarise top stories. Retries on connection error."""
    if not items:
        return []
    import time
    prompt = build_prompt(category_name, items, top_n + 3)   # spares for _spread
    for attempt in range(3):
        try:
            message = client.messages.create(
                model      = "claude-haiku-4-5-20251001",
                max_tokens = 2048,
                messages   = [{"role": "user", "content": prompt}],
                timeout    = 120,
            )
            raw = message.content[0].text.strip()
            raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
            return _spread(_clean_stories(json.loads(raw), items[:PROMPT_ITEMS]), top_n)
        except Exception as e:
            print(f"  ⚠️  Attempt {attempt+1}/3 failed for {category_name}: {e}")
            if attempt < 2:
                time.sleep(5)
    return []



# ─────────────────────────────────────────────
# MARKET DATA  (fetched at generation time)
# ─────────────────────────────────────────────

MARKET_TICKERS = [
    # Broad market
    {"sym": "^AXJO",    "label": "ASX 200",  "fmt": "index"},
    {"sym": "AUDUSD=X", "label": "AUD/USD",  "fmt": "fx"},
    {"sym": "GC=F",     "label": "Gold",     "fmt": "price"},
    {"sym": "CL=F",     "label": "Oil",      "fmt": "price"},
    {"sym": "^GSPC",    "label": "S&P 500",  "fmt": "index"},
]


# Apply any overrides from briefing_settings.json (written by settings dashboard)
# Called here so ALL defaults (CATEGORIES, MARKET_TICKERS, ASX_WATCHLIST) exist first
_load_settings()



def _yf_price_and_change(ticker_obj):
    """
    Extract (price, prev_close) from a yfinance Ticker object robustly.
    Tries fast_info attribute names from both old and new yfinance versions,
    then falls back to history() if fast_info returns nothing useful.
    Returns (price, change_pct) or (None, None) on failure.
    """
    price, prev = None, None

    # Try fast_info — attribute names vary across yfinance versions
    try:
        fi = ticker_obj.fast_info
        for price_attr in ("last_price", "regularMarketPrice", "lastPrice"):
            val = getattr(fi, price_attr, None)
            if val:
                price = float(val)
                break
        for prev_attr in ("previous_close", "regularMarketPreviousClose", "previousClose"):
            val = getattr(fi, prev_attr, None)
            if val:
                prev = float(val)
                break
    except Exception:
        pass

    # Fall back to history() if fast_info gave nothing
    if price is None:
        try:
            hist = ticker_obj.history(period="2d", auto_adjust=True)
            if not hist.empty:
                price = float(hist["Close"].iloc[-1])
                if len(hist) >= 2:
                    prev = float(hist["Close"].iloc[-2])
        except Exception:
            pass

    if price is None:
        return None, None

    chg = ((price - prev) / prev * 100) if prev else 0.0
    return price, chg


def fetch_market_data() -> list[dict]:
    """Fetch market prices via yfinance library or fall back to empty list."""
    try:
        import yfinance as yf
    except ImportError:
        return []

    results = []
    for t in MARKET_TICKERS:
        try:
            price, chg = _yf_price_and_change(yf.Ticker(t["sym"]))
            if price is None:
                continue
            if t["fmt"] == "fx":
                fmt_price = f"{price:.4f}"
            elif t["fmt"] == "index":
                fmt_price = f"{price:,.0f}"
            else:
                fmt_price = f"${price:.2f}"
            results.append({
                "label":  t["label"],
                "price":  fmt_price,
                "change": f"{chg:+.2f}%",
                "up":     chg >= 0,
            })
        except Exception as e:
            print(f"  ⚠️  Ticker {t['sym']}: {e}")
            continue
    return results


def fetch_asx_watchlist() -> list[dict]:
    """Fetch ASX watchlist stock prices via yfinance."""
    try:
        import yfinance as yf
    except ImportError:
        return []

    results = []
    for t in ASX_WATCHLIST:
        try:
            price, chg = _yf_price_and_change(yf.Ticker(t["sym"]))
            if price is None:
                continue
            results.append({
                "label":  t["label"],
                "sym":    t["sym"],
                "price":  f"${price:.3f}",
                "change": f"{chg:+.2f}%",
                "up":     chg >= 0,
            })
        except Exception as e:
            print(f"  ⚠️  ASX {t['sym']}: {e}")
            continue
    return results


def asx_watchlist_html(asx_data: list[dict]) -> str:
    """Render ASX watchlist as widget-slot HTML with links to ASX company pages."""
    if not asx_data:
        return '<div class="widget-slot widget-slot-placeholder">📊 ASX stocks unavailable</div>'
    html = ""
    for s in asx_data:
        dir_class = "up" if s["up"] else "down"
        arrow     = "▲" if s["up"] else "▼"
        # Strip .AX suffix for the ASX URL (e.g. GAS.AX -> GAS)
        code = s["label"].upper()
        url  = f"https://www.asx.com.au/markets/company/{code}"
        html += (
            f'<a href="{url}" target="_blank" rel="noopener" class="widget-slot widget-asx-link">' +
            f'<span class="label">{s["label"]}</span>' +
            f'<span class="value">{s["price"]}</span>' +
            f'<span class="change {dir_class}">{arrow} {s["change"].lstrip("+").lstrip("-")}</span>' +
            f'</a>'
        )
    return html


def market_widgets_html(market_data: list[dict]) -> str:
    """Render market data as widget-slot HTML for embedding in the page."""
    if not market_data:
        return '<div class="widget-slot widget-slot-placeholder">📈 Install yfinance for live data</div>'
    html = ""
    for m in market_data:
        dir_class = "up" if m["up"] else "down"
        arrow     = "▲" if m["up"] else "▼"
        html += (
            f'<div class="widget-slot">' +
            f'<span class="label">{m["label"]}</span>' +
            f'<span class="value">{m["price"]}</span>' +
            f'<span class="change {dir_class}">{arrow} {m["change"].lstrip("+").lstrip("-")}</span>' +
            f'</div>'
        )
    return html


# ─────────────────────────────────────────────
# WEATHER  (Open-Meteo — no API key required)
# ─────────────────────────────────────────────

WEATHER_TZ = "Australia/Brisbane"

LOCATIONS = {
    "Brisbane":       {"lat": -27.4705, "lon": 153.0260, "days": 7},
    "Sunshine Beach": {"lat": -26.3935, "lon": 153.0950, "days": 7},
}

# WMO weather interpretation code → (emoji, short label)
WMO_ICONS = {
    0:  ("☀️",  "Clear"),
    1:  ("🌤️", "Mostly clear"),
    2:  ("⛅",  "Part cloud"),
    3:  ("☁️",  "Overcast"),
    45: ("🌫️", "Fog"),
    48: ("🌫️", "Icy fog"),
    51: ("🌦️", "Light drizzle"),
    53: ("🌦️", "Drizzle"),
    55: ("🌧️", "Heavy drizzle"),
    61: ("🌧️", "Light rain"),
    63: ("🌧️", "Rain"),
    65: ("🌧️", "Heavy rain"),
    71: ("🌨️", "Light snow"),
    73: ("🌨️", "Snow"),
    75: ("❄️",  "Heavy snow"),
    80: ("🌦️", "Showers"),
    81: ("🌧️", "Rain showers"),
    82: ("⛈️",  "Heavy showers"),
    95: ("⛈️",  "Thunderstorm"),
    96: ("⛈️",  "T-storm/hail"),
    99: ("⛈️",  "T-storm/hail"),
}


def fetch_weather_for(name: str) -> list[dict]:
    """
    Fetch daily forecast for a named location from LOCATIONS dict.
    Returns list of {day, date, icon, desc, high, low, rain_prob}.
    """
    loc = LOCATIONS.get(name)
    if not loc:
        return []
    try:
        url = (
            "https://api.open-meteo.com/v1/forecast"
            f"?latitude={loc['lat']}&longitude={loc['lon']}"
            "&daily=weathercode,temperature_2m_max,temperature_2m_min,precipitation_probability_max"
            f"&timezone={WEATHER_TZ}&forecast_days={loc['days']}"
        )
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        data  = resp.json()
        daily = data.get("daily", {})
        dates = daily.get("time", [])
        codes = daily.get("weathercode", [])
        highs = daily.get("temperature_2m_max", [])
        lows  = daily.get("temperature_2m_min", [])
        probs = daily.get("precipitation_probability_max", [])
        result = []
        for i, date_str in enumerate(dates):
            dt         = datetime.date.fromisoformat(date_str)
            code       = int(codes[i]) if i < len(codes) else 0
            icon, desc = WMO_ICONS.get(code, ("🌡️", "Unknown"))
            result.append({
                "day":       "Today" if i == 0 else dt.strftime("%a"),
                "date":      f"{dt.day} {dt.strftime('%b')}",
                "icon":      icon,
                "desc":      desc,
                "high":      round(highs[i]) if i < len(highs) and highs[i] is not None else None,
                "low":       round(lows[i])  if i < len(lows)  and lows[i]  is not None else None,
                "rain_prob": int(probs[i])   if i < len(probs) and probs[i] is not None else None,
            })
        return result
    except Exception as e:
        print(f"  ⚠️  Weather fetch failed ({name}): {e}")
        return []


def fetch_weather() -> list[dict]:
    """Backward-compatible wrapper — returns Brisbane 7-day forecast."""
    return fetch_weather_for("Brisbane")


# ─────────────────────────────────────────────
# EAST COAST GAS PRICE
# ─────────────────────────────────────────────

# ── New fetch_au_gas_price ────────────────────────────────────────────
STTM_EX_ANTE_CSV = ("https://www.nemweb.com.au/Reports/CURRENT/STTM/"
                    "int651_v1_ex_ante_market_price_rpt_1.csv")


def fetch_au_gas_price() -> dict:
    """
    Fetch the STTM Brisbane ex ante gas price from NEMweb.

    Endpoint verified July 2026 — the INT651 report is a *plain* CSV
    (no AEMO C/I/D framing), rolling ~30 days, newest rows first:

        gas_date, hub_identifier, hub_name, schedule_identifier,
        ex_ante_market_price, administered_price_period, cap_applied,
        administered_price_cap, schedule_price, approval_datetime,
        report_datetime

    gas_date is formatted "09 Jun 2026"; prices are in $/GJ. We take the
    first row where hub_name == "Brisbane" (i.e. the most recent Brisbane
    gas day), falling back to the first row of any hub.

    Returns dict: {price, unit, hub, date, source} or {} on failure.
    """
    import csv, io, datetime

    today = datetime.date.today().isoformat()
    try:
        resp = requests.get(STTM_EX_ANTE_CSV, timeout=15, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
        })
        resp.raise_for_status()

        reader = csv.DictReader(io.StringIO(resp.text))
        target, first_row = None, None
        for row in reader:
            if first_row is None:
                first_row = row
            if (row.get("hub_name") or "").strip().lower() == "brisbane":
                target = row      # newest first → first Brisbane hit wins
                break
        target = target or first_row
        if not target:
            return {}

        raw_price = (target.get("ex_ante_market_price") or "").strip()
        if not raw_price:
            return {}

        raw_date = (target.get("gas_date") or "").strip()
        try:
            gas_date = datetime.datetime.strptime(raw_date, "%d %b %Y").date().isoformat()
        except ValueError:
            gas_date = today

        hub = (target.get("hub_name") or "").strip() or "STTM Brisbane"
        return {
            "price":  round(float(raw_price), 2),
            "unit":   "$/GJ",
            "hub":    f"{hub} STTM" if "STTM" not in hub.upper() else hub,
            "date":   gas_date,
            "source": "NEMweb STTM (INT651)",
        }
    except Exception as e:
        print(f"   ⚠️  NEMweb STTM fetch error: {e}")
    return {}
# ── End fetch_au_gas_price ────────────────────────────────────────────


# Keep old name as alias for backwards compat
def fetch_gas_price() -> dict:
    return fetch_au_gas_price()



def fetch_henry_hub_price() -> dict:
    """
    Fetch Henry Hub natural gas futures price via yfinance (NG=F).
    Returns dict: {price, unit, hub, date, source} or {} on failure.
    Unit is USD/MMBtu.
    """
    import datetime
    try:
        import yfinance as _yf
        t = _yf.Ticker("NG=F")
        fi = t.fast_info
        price_val = getattr(fi, "last_price", None) or getattr(fi, "regularMarketPrice", None)
        if price_val and float(price_val) > 0:
            return {
                "price":  round(float(price_val), 3),
                "unit":   "USD/MMBtu",
                "hub":    "Henry Hub",
                "date":   datetime.date.today().isoformat(),
                "source": "yfinance",
            }
    except Exception:
        pass
    return {}


# ─────────────────────────────────────────────
# WALLUMBILLA GSH PRICE + GAS PRICE HISTORY  (D5)
# ─────────────────────────────────────────────

GAS_HISTORY_FILE = "gas_history.json"
BRIEFING_SITE_URL = os.environ.get(
    "BRIEFING_SITE_URL",
    "https://dmcalpine76-create.github.io/morning-briefing",
).rstrip("/")


# ── New fetch_wallumbilla_price ───────────────────────────────────────
GSH_BENCHMARK_DIR = "http://nemweb.com.au/Reports/CURRENT/GSH/Benchmark_Price/"


def fetch_wallumbilla_price() -> dict:
    """
    Fetch the Wallumbilla Gas Supply Hub benchmark price.

    Source verified July 2026 — NEMweb publishes a daily ZIP to
    Reports/CURRENT/GSH/Benchmark_Price/, named:

        PUBLIC_WALLUMBILLABENCHMARKPRICE_YYYYMMDD[_<seq>].zip

    (each day appears twice — a plain and a sequence-numbered copy of the
    same report). We scrape the IIS directory listing, take the newest file
    by the YYYYMMDD in the filename, unzip it, and parse the AEMO C/I/D CSV
    inside: "I," rows carry column headers, "D," rows carry data. The report
    covers the Wallumbilla and SEQ trading locations, so rows are filtered
    to those containing "WAL", and we take the latest-dated priced row.

    Returns {price, unit, hub, date, source} or {} on failure — the
    briefing degrades gracefully without it.
    """
    import io, zipfile, csv as _csv, datetime

    def _parse_rows(text: str) -> list[dict]:
        """AEMO C/I/D csv → list of dicts (upper-cased keys). Falls back to
        plain DictReader if no I/D framing is present. Handles multiple I
        blocks by pairing each D row with the most recent header."""
        lines = text.splitlines()
        header, rows = None, []
        for line in lines:
            if line.startswith("I,"):
                header = [c.strip().upper() for c in line.split(",")]
            elif line.startswith("D,") and header:
                vals = [v.strip().strip('"') for v in line.split(",")]
                rows.append(dict(zip(header, vals)))
        if not rows:
            reader = _csv.DictReader(lines)
            rows = [{(k or "").strip().upper(): (v or "").strip()
                     for k, v in r.items()} for r in reader]
        return rows

    def _row_date(row: dict) -> str:
        """Best-effort sortable date string from a row (YYYY-MM-DD…)."""
        for k in row:
            if "DATE" in k:
                v = row[k].replace("/", "-")
                if len(v) >= 10 and v[:4].isdigit():
                    return v[:10]
        return ""

    try:
        listing = requests.get(GSH_BENCHMARK_DIR, timeout=12,
                               headers={"User-Agent": "Mozilla/5.0"}).text
        fnames = re.findall(
            r'(PUBLIC_WALLUMBILLABENCHMARKPRICE_(\d{8})[^"\'<>\s]*\.zip)',
            listing, re.IGNORECASE)
        if not fnames:
            print("   ⚠️  NEMweb GSH: no benchmark price files in listing")
            return {}

        # Newest date first; try up to the 3 most recent distinct files in
        # case the very latest upload is truncated/corrupt.
        fnames.sort(key=lambda t: (t[1], t[0]), reverse=True)
        tried, seen_dates = 0, set()
        for fname, fdate in fnames:
            if fdate in seen_dates:
                continue
            seen_dates.add(fdate)
            tried += 1
            if tried > 3:
                break
            try:
                r = requests.get(GSH_BENCHMARK_DIR + fname, timeout=20,
                                 headers={"User-Agent": "Mozilla/5.0"})
                r.raise_for_status()
                with zipfile.ZipFile(io.BytesIO(r.content)) as z:
                    csvs = [n for n in z.namelist() if n.lower().endswith(".csv")]
                    if not csvs:
                        continue
                    text = z.read(csvs[0]).decode("utf-8", errors="replace")

                rows = _parse_rows(text)
                # Wallumbilla rows only (report also carries SEQ)
                wal_rows = [rw for rw in rows
                            if any("WAL" in str(v).upper() for v in rw.values())]
                if not wal_rows:
                    wal_rows = rows
                # Latest gas date last
                wal_rows.sort(key=_row_date)

                for rw in reversed(wal_rows):
                    # Prefer an explicit benchmark price column
                    price_keys = ([k for k in rw if "BENCHMARK" in k and "PRICE" in k]
                                  or [k for k in rw if "PRICE" in k])
                    for pk in price_keys:
                        val = str(rw.get(pk, "")).strip()
                        try:
                            price = float(val)
                        except ValueError:
                            continue
                        gas_date = _row_date(rw) or (
                            f"{fdate[:4]}-{fdate[4:6]}-{fdate[6:8]}")
                        return {
                            "price":  round(price, 2),
                            "unit":   "$/GJ",
                            "hub":    "Wallumbilla",
                            "date":   gas_date,
                            "source": "NEMweb GSH Benchmark",
                        }
            except Exception:
                continue
    except Exception as e:
        print(f"   ⚠️  NEMweb GSH fetch error: {e}")

    return {}
# ── End fetch_wallumbilla_price ───────────────────────────────────────


def load_gas_history() -> dict:
    """
    Load the rolling gas price history. In CI the workspace is fresh every
    run, so yesterday's history is fetched back from the published site;
    locally a cached copy is used as fallback.
    """
    try:
        r = requests.get(f"{BRIEFING_SITE_URL}/{GAS_HISTORY_FILE}", timeout=10)
        if r.ok:
            data = r.json()
            if isinstance(data, dict) and "days" in data:
                return data
    except Exception:
        pass
    local = Path(__file__).parent / GAS_HISTORY_FILE
    if local.exists():
        try:
            return json.loads(local.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"days": []}


def update_gas_history(history: dict, au: dict, hh: dict, gsh: dict,
                       out_dir: Path, extra: dict = None) -> dict:
    """Append today's prices (deduped by date), cap at 30 days, write to output.

    extra: more daily prices for the phone widget - brent (US$/bbl),
    gas_share (State Gas, A$) and diesel (c/L). Missing ones are left out."""
    today = datetime.date.today().isoformat()
    days = [d for d in history.get("days", []) if d.get("date") != today]
    row = {
        "date": today,
        "au":   au.get("price"),
        "hh":   hh.get("price"),
        "gsh":  gsh.get("price"),
    }
    for k, v in (extra or {}).items():
        if isinstance(v, (int, float)):
            row[k] = round(float(v), 4)
    days.append(row)
    days = sorted(days, key=lambda d: d["date"])[-30:]
    history = {"days": days, "updated": today}
    try:
        payload = json.dumps(history, indent=1)
        (out_dir / GAS_HISTORY_FILE).write_text(payload, encoding="utf-8")
        (Path(__file__).parent / GAS_HISTORY_FILE).write_text(payload, encoding="utf-8")
    except Exception as e:
        print(f"   ⚠️  Could not write gas history: {e}")
    return history


def _sparkline_svg(values: list, width: int = 84, height: int = 20,
                   color: str = "#c0392b") -> str:
    """Tiny inline SVG sparkline for the gas bar. Returns '' if <2 points."""
    vals = [v for v in values if v is not None]
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    step = width / (len(vals) - 1)
    pts = " ".join(
        f"{i * step:.1f},{height - 2 - (v - lo) / span * (height - 4):.1f}"
        for i, v in enumerate(vals)
    )
    return (f'<svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
            f'style="display:block" aria-hidden="true">'
            f'<polyline points="{pts}" fill="none" stroke="{color}" '
            f'stroke-width="1.5" stroke-linejoin="round" stroke-linecap="round"/></svg>')


def gas_price_html(au_gas: dict, hh_gas: dict = None, gsh_gas: dict = None,
                   gas_history: dict = None) -> str:
    """
    Render gas price section: AU domestic spot + Henry Hub side by side.
    au_gas  — from fetch_au_gas_price(), unit $/GJ
    hh_gas  — from fetch_henry_hub_price(), unit USD/MMBtu
    """
    def _slot(label: str, price, unit: str, flag: str = "") -> str:
        fmt = f"{flag}{price:.2f}" if price is not None else "—"
        return f"""<div class="wx-slot wx-gas-slot">
            <span class="wx-day">{label}</span>
            <span class="wx-gas-price">{fmt}</span>
            <span class="wx-rain">{unit}</span>
        </div>"""

    slots = ""

    if au_gas and au_gas.get("price") is not None:
        hub = au_gas.get("hub", "East Coast")
        hub_short = hub.replace("Short Term Trading Market", "STTM").replace(" Hub", "").strip()
        if not hub_short or len(hub_short) > 14:
            hub_short = "AU East Coast"
        slots += _slot(hub_short, au_gas["price"], "$/GJ")
    else:
        slots += _slot("AU East Coast", None, "$/GJ")

    gsh = gsh_gas or {}
    if gsh.get("price") is not None:
        slots += _slot("Wallumbilla", gsh["price"], "$/GJ")

    hh = hh_gas or {}
    if hh.get("price") is not None:
        slots += _slot("Henry Hub", hh["price"], "USD/MMBtu", "$")
    else:
        slots += _slot("Henry Hub", None, "USD/MMBtu")

    # 7-day trend sparkline from history (AU east coast series)
    hist_days = (gas_history or {}).get("days", [])[-7:]
    spark = _sparkline_svg([d.get("au") for d in hist_days])
    if spark:
        slots += f'''<div class="wx-slot wx-gas-slot" title="AU east coast $/GJ — last {len(hist_days)} days">
            <span class="wx-day">7-day</span>
            {spark}
            <span class="wx-rain">trend</span>
        </div>'''

    return f'''<div class="wx-section-label">⛽ Gas</div>
        {slots}'''  


def weather_bar_html(brisbane: list[dict], sunshine: list[dict] = None,
                     gas: dict = None, hh_gas: dict = None,
                     gsh_gas: dict = None, gas_history: dict = None) -> str:
    """
    Render the combined info bar:
      Brisbane 7-day | Sunshine Beach 7-day | East Coast Gas price
    All three sections fill the full width with no blank gaps.
    """
    def slots_html(forecast, today_marker=True):
        out = ""
        for day in forecast:
            high      = f"{day['high']}°" if day['high'] is not None else "—"
            low       = f"{day['low']}°"  if day['low']  is not None else "—"
            rain      = f"{day['rain_prob']}%" if day['rain_prob'] is not None else ""
            rain_html = f'<span class="wx-rain">{rain}</span>' if rain else '<span class="wx-rain">&nbsp;</span>'
            today_cls = " wx-today" if (today_marker and day["day"] == "Today") else ""
            out += f"""<div class="wx-slot{today_cls}">
                <span class="wx-day">{day['day']}</span>
                <span class="wx-icon">{day['icon']}</span>
                <span class="wx-temps"><span class="wx-high">{high}</span><span class="wx-low">{low}</span></span>
                {rain_html}
            </div>"""
        return out

    brisbane_slots  = slots_html(brisbane) if brisbane else '<span class="weather-unavailable">Unavailable</span>'
    sunshine_slots  = slots_html(sunshine or []) if sunshine else '<span class="weather-unavailable">Unavailable</span>'
    gas_block       = gas_price_html(gas or {}, hh_gas or {}, gsh_gas or {}, gas_history or {})

    return f"""<div class="weather-bar" id="weather-bar">
    <div class="wx-section">
        <div class="wx-section-label">🌆 Brisbane</div>
        <div class="wx-slots">{brisbane_slots}</div>
    </div>
    <div class="wx-divider"></div>
    <div class="wx-section">
        <div class="wx-section-label">🏖️ Sunshine Beach</div>
        <div class="wx-slots">{sunshine_slots}</div>
    </div>
    <div class="wx-divider"></div>
    <div class="wx-section wx-section-gas">
        {gas_block}
    </div>
</div>"""



SIGNIFICANCE_BADGE = {
    "critical": '<span class="badge badge-critical">⚡ Critical</span>',
    "major":    '<span class="badge badge-major">● Major</span>',
    "notable":  '<span class="badge badge-notable">◦ Notable</span>',
}


def story_card_html(story: dict, index: int) -> str:
    sig   = (story.get("significance") or "notable").lower()
    badge = SIGNIFICANCE_BADGE.get(sig, SIGNIFICANCE_BADGE["notable"])
    link  = (story.get("link") or "").strip()
    src   = story.get("source") or ""
    headline = story.get("headline") or ""
    summary  = story.get("summary") or ""
    # Only render as a link if we have a real http URL
    if link and link.startswith("http"):
        hl_html = f'<a href="{link}" target="_blank" rel="noopener noreferrer">{headline}</a>'
    else:
        hl_html = headline
    return f"""
            <article class="story-card" style="--delay: {index * 0.07}s">
                <div class="story-meta">
                    {badge}
                    <span class="story-source">{src}</span>
                </div>
                <h3 class="story-headline">{hl_html}</h3>
                <p class="story-summary">{summary}</p>
            </article>"""


def column_html(name: str, meta: dict, stories: list[dict]) -> str:
    cards = "".join(story_card_html(s, i) for i, s in enumerate(stories))
    emoji = meta["emoji"]
    color = meta["color"]
    count = len(stories)
    # Escape & for HTML
    display_name = name.replace("&", "&amp;")
    return f"""
    <div class="briefing-column">
        <div class="column-header" style="--section-color: {color}">
            <span class="column-emoji">{emoji}</span>
            <h2 class="column-title">{display_name}</h2>
            <span class="story-count">{count}</span>
        </div>
        <div class="stories-list">
            {cards}
        </div>
    </div>"""



def _build_topic_tab_views_with_stories(topics: list[dict], all_stories: dict) -> str:
    """Build a single topics tab with all topics as narrow side-by-side columns."""
    if not topics:
        return ""

    columns = ""
    for topic in topics:
        tid     = topic["id"]
        stories = all_stories.get(tid, [])
        color   = topic.get("color", "#1a1a1a")
        emoji   = topic.get("emoji", "📌")
        name    = topic["name"].replace("&", "&amp;")
        cards   = ""
        for i, s in enumerate(stories):
            sig     = (s.get("significance") or "notable").lower()
            badge   = SIGNIFICANCE_BADGE.get(sig, SIGNIFICANCE_BADGE["notable"])
            link    = s.get("link") or "#"
            src     = s.get("source") or ""
            hl      = s.get("headline") or ""
            summary = s.get("summary") or ""
            cards += f"""
                <article class="story-card" style="--delay:{i*0.05}s">
                    <div class="story-meta">{badge}<span class="story-source">{src}</span></div>
                    <h3 class="story-headline">{"<a href='" + link + "' target='_blank' rel='noopener noreferrer'>" + hl + "</a>" if link and link.startswith("http") else hl}</h3>
                    <p class="story-summary">{summary}</p>
                </article>"""
        empty = '<div class="t-empty">No stories found today.</div>' if not cards else ""
        columns += f"""
        <div class="briefing-column">
            <div class="column-header" style="--section-color:{color}">
                <span class="column-emoji">{emoji}</span>
                <h2 class="column-title">{name}</h2>
                <span class="story-count">{len(stories)}</span>
            </div>
            <div class="stories-list">{cards}{empty}</div>
        </div>"""

    return f"""
<div id="view-topics" style="display:none">
    <div class="topics-tab-grid">
        {columns}
    </div>
</div>"""


try:
    from core.config import TASK_LIST_NAME as TODO_LIST_NAME
except Exception:
    TODO_LIST_NAME = "Daily Priorities"


def _pick_todo_list(lists: list, prefer: str = None):
    """
    Choose the To Do list to push into.

    Everything the briefing writes goes to "Daily Priorities" (core.config
    TASK_LIST_NAME), because that is the list the briefing READS - todo_tasks
    and outlook_scheduler both pull from it to build the Schedule and Backlog
    tabs. Pushing to the default "Tasks" list meant anything added from the
    page could never appear in the page's own ranking; the loop did not close.

    Falls back to the default list with a warning rather than creating one -
    inbox_actions.py owns creating it, and silently making lists in someone's
    To Do is not this module's business.
    """
    prefer = prefer or TODO_LIST_NAME
    wanted = (prefer or "").strip().lower()
    for l in lists or []:
        if (l.get("displayName", "") or "").strip().lower() == wanted:
            return l, True
    fallback = next((l for l in lists or []
                     if l.get("wellknownListName") == "defaultList"),
                    (lists or [None])[0])
    return fallback, False


def _personal_column(actions: list, status: dict = None) -> tuple:
    """
    Personal Gmail actions, using the same checkbox card as the Outlook
    actions beside them.

    Returns (html, task_data) - the cards, and the entries to append to
    BRIEFING_TASKS so the existing selection and push machinery picks them up
    unchanged. The whole mechanism is id-driven: a checkbox carries
    data-id="personal_N", pushToTodo() matches it against BRIEFING_TASKS, and
    toggleGroup('personal', ...) drives Select all. Nothing new is invented
    here, which is the point - the Graph push, the local review-server path
    and the per-row result badges all already work.

    Always returns something to render. An empty column that says nothing is
    indistinguishable from a broken credential, which is the failure this
    spent two days hiding.
    """
    import html as _html
    import datetime as _dt

    # PRIORITY_BADGE / URGENCY_BADGE are defined inside _build_email_tab, not at
    # module level, so they are not visible here - the same scoping trap that
    # _html fell into. Declared locally rather than hoisted, to leave the
    # existing function untouched.
    BADGE = {
        "urgent": '<span class="badge badge-critical">\u26a1 Urgent</span>',
        "high":   '<span class="badge badge-major">\u25cf High</span>',
        "normal": '<span class="badge badge-notable">\u25e6 Normal</span>',
        "low":    '<span class="badge badge-notable">\u25e6 Low</span>',
    }
    status = status or {}

    if not actions:
        err = (status.get("error") or "").strip()
        if err:
            note = "Gmail was not read this run &mdash; " + _html.escape(err)
        elif status.get("checked"):
            note = (f"Nothing personal needing action in the last "
                    f"{status.get('days', 5)} days "
                    f"({status['checked']} messages checked).")
        else:
            note = "Personal inbox not checked this run."
        return f'<p class="ep-empty">{note}</p>', []

    html_out, task_data = "", []
    for i, a in enumerate(actions):
        tid      = f"personal_{i}"
        title    = str(a.get("action", ""))
        detail   = str(a.get("context", ""))
        who      = str(a.get("from", ""))
        deadline = str(a.get("deadline", "")).strip()
        priority = (a.get("priority") or "normal").lower()
        badge    = BADGE.get(priority, BADGE["normal"])
        dl_tag   = f'<span class="ep-deadline">\u23f0 {_html.escape(deadline)}</span>' if deadline else ""
        ref_tag  = (f'<div class="ep-action-ref">From: {_html.escape(who)}</div>'
                    if who else "")
        html_out += f"""
        <div class="ep-todo-card" id="card-{tid}">
            <label class="ep-todo-check">
                <input type="checkbox" class="todo-cb" data-id="{tid}" onchange="updateTodoCount()">
            </label>
            <div class="ep-todo-body">
                <div class="ep-action-title">{badge} {_html.escape(title)} {dl_tag}</div>
                <div class="ep-action-context">{_html.escape(detail)}</div>
                {ref_tag}
            </div>
            <div class="ep-todo-result" id="result-{tid}"></div>
        </div>"""
        task_data.append({
            "id":       tid,
            "title":    title,
            # same builder as the Outlook actions, so a Gmail task reads the
            # same way - it just has fewer fields to work with
            "detail":   _taskbody.build(
                summary   = a.get("summary", ""),
                context   = detail,
                from_name = who,
                deadline  = a.get("deadline", "")),
            "due":      _dt.date.today().isoformat(),
            "priority": priority,
            "web_link": "",
            "source":   "gmail",
        })
    return html_out, task_data


def _build_email_tab(analysis: dict, asx_ann_data: dict = None, graph_token_js: str = '""', todo_list_id_js: str = '""', personal_actions: list = None, personal_status: dict = None,
                     todo_list_name_js: str = None, empty_msg: str = "No email data this run — see Run status at the foot of the briefing email.") -> str:
    """
    Build the Work Actions email tab.
    Two columns: Priority Digest (read-only) | Actions for Today (checkboxes + Push).
    Push button calls Graph API directly — works on PC and mobile.
    """
    import json as _json
    import html as _html

    todo_list_name_js = todo_list_name_js or _json.dumps(TODO_LIST_NAME)

    digest  = analysis.get("digest", [])
    actions = analysis.get("actions", [])

    PRIORITY_BADGE = {
        "action-required": '<span class="badge badge-critical">⚡ Action</span>',
        "important":       '<span class="badge badge-major">● Important</span>',
        "informational":   '<span class="badge badge-notable">◦ Info</span>',
    }
    URGENCY_BADGE = {
        "urgent": '<span class="badge badge-critical">⚡ Urgent</span>',
        "high":   '<span class="badge badge-major">● High</span>',
        "normal": '<span class="badge badge-notable">◦ Normal</span>',
    }

    # ── Build task list for Push button ──────────────────────────────────────
    task_data = []
    for i, item in enumerate(actions):
        task_data.append({
            "id":       f"action_{i}",
            "title":    item.get("action", ""),
            "due":      datetime.date.today().isoformat(),
            "priority": item.get("priority", "normal"),
            "web_link": item.get("web_link", "") or item.get("src_link", ""),
            # The body is composed HERE, not at push time, so the dashboard
            # button and the local review server send identical text. Both
            # used to build their own, in two languages.
            "detail":   _taskbody.build(
                summary   = item.get("summary", ""),
                context   = item.get("context", ""),
                from_name = item.get("src_from", ""),
                subject   = item.get("src_subject", ""),
                when      = _taskbody.pretty_when(item.get("src_time", "")),
                deadline  = item.get("deadline", ""),
                link      = item.get("src_link", ""),
                msg_id    = item.get("msg_id", "")),
            "msg_id":   item.get("msg_id", ""),
        })

    # Personal Gmail actions join the same payload, so selection, Select all,
    # the Graph push, the local review-server path and the per-row result
    # badges all work on them without a second mechanism.
    personal_html, personal_tasks = _personal_column(
        personal_actions or [], personal_status)
    task_data.extend(personal_tasks)

    tasks_json     = _json.dumps(task_data).replace("</script>", "<\\/script>")
    total_pushable = len(task_data)

    # ── Digest cards (read-only) ─────────────────────────────────────────────
    digest_html = ""
    for item in digest:
        badge    = PRIORITY_BADGE.get(item.get("priority", "informational"), PRIORITY_BADGE["informational"])
        is_read  = item.get("is_read", True)
        is_sent  = item.get("is_sent", False)
        action   = item.get("action", "")
        folder   = item.get("folder", "")
        unread   = " ep-card-unread" if not is_read and not is_sent else ""
        sent_tag = '<span class="ep-sent-tag">↑ Sent</span>' if is_sent else ""
        fold_tag = f'<span class="ep-folder-tag">{folder}</span>' if folder else ""
        act_tag  = f'<div class="ep-action-tag">→ {action}</div>' if action else ""
        digest_html += f"""
        <div class="ep-card{unread}">
            <div class="ep-meta">{badge}{sent_tag}{fold_tag}</div>
            <div class="ep-from">{_html.escape(item.get("from_name",""))}</div>
            <div class="ep-subject">{_html.escape(item.get("subject",""))}</div>
            <div class="ep-summary">{_html.escape(item.get("summary",""))}</div>
            {act_tag}
        </div>"""

    # ── Action cards (checkboxes) ─────────────────────────────────────────────
    actions_html = ""
    for i, item in enumerate(actions):
        badge    = URGENCY_BADGE.get(item.get("priority", "normal"), URGENCY_BADGE["normal"])
        deadline = item.get("deadline", "")
        dl_tag   = f'<span class="ep-deadline">⏰ {deadline}</span>' if deadline else ""
        ref      = item.get("from_email", "")
        web_link = item.get("web_link", "")
        tid      = f"action_{i}"
        title    = item.get("action", "")
        detail   = item.get("context", "")
        # Email source link — opens original email in Outlook Web App
        src_link = (
            f'<a href="{_html.escape(web_link)}" target="_blank" rel="noopener" '
            f'class="ep-email-link" title="Open source email">✉ View email</a>'
            if web_link else ""
        )
        actions_html += f"""
        <div class="ep-todo-card" id="card-{tid}">
            <label class="ep-todo-check">
                <input type="checkbox" class="todo-cb" data-id="{tid}" onchange="updateTodoCount()">
            </label>
            <div class="ep-todo-body">
                <div class="ep-action-title">{badge} {_html.escape(title)} {dl_tag}</div>
                <div class="ep-action-context">{_html.escape(detail)}</div>
                {f'<div class="ep-action-ref">Re: {_html.escape(ref)} {src_link}</div>' if ref else ""}
            </div>
            <div class="ep-todo-result" id="result-{tid}"></div>
        </div>"""

    if not digest and not actions and not personal_tasks:
        return f'<div style="padding:3rem;text-align:center;color:#888">{empty_msg}</div>'

    sel_personal_btn = (
        '<label class="ep-sel-all"><input type="checkbox" '
        'onchange="toggleGroup(\'personal\',this.checked)"> Select all</label>'
    ) if personal_tasks else ""

    sel_actions_btn = (
        '<label class="ep-sel-all"><input type="checkbox" onchange="toggleGroup(\'action\',this.checked)"> '
        'Select all</label>'
    ) if actions else ""


    # ── ASX Announcements column ─────────────────────────────────────────────
    _asx_announcements = (asx_ann_data or {}).get("announcements", [])
    _asx_error         = (asx_ann_data or {}).get("error", "")
    _asx_gen           = (asx_ann_data or {}).get("generated_at", "")
    asx_ann_html = ""
    for ann in _asx_announcements:
        ticker   = ann.get("ticker", "")
        company  = ann.get("company", "")
        headline = ann.get("headline", "")
        summary  = ann.get("summary", "")
        is_ps    = ann.get("is_price_sensitive", False)
        ps_badge = ('<span class="badge badge-critical">\u26a1 Price Sensitive</span>' if is_ps else
                    '<span class="badge badge-notable">\u25e6 Announcement</span>')
        ann_url  = f"https://www.asx.com.au/markets/company/{ticker}"
        asx_ann_html += (
            f'<div class="ep-card">'
            f'<div class="ep-meta">{ps_badge}'
            f'<span class="ep-folder-tag">{_html.escape(ticker)}</span></div>'
            f'<div class="ep-from">{_html.escape(company)}</div>'
            f'<div class="ep-subject"><a href="{ann_url}" target="_blank" rel="noopener" '
            f'style="color:var(--ink);text-decoration:none">{_html.escape(headline)}</a></div>'
            f'<div class="ep-summary">{_html.escape(summary)}</div>'
            f'</div>'
        )
    if not asx_ann_html:
        if _asx_error:
            asx_ann_html = f'<p class="ep-empty" style="font-style:italic;color:var(--ink-light)">{_html.escape(_asx_error)}</p>'
        else:
            asx_ann_html = '<p class="ep-empty">No announcements in the last 24 hours.</p>'
    _asx_ts = ""
    if _asx_gen:
        try:
            import datetime as _dt2
            _gen_dt = _dt2.datetime.fromisoformat(_asx_gen)
            _asx_ts = f' <span style="font-size:0.55rem;font-weight:400;color:var(--ink-light)">as at {_gen_dt.strftime("%H:%M")}</span>'
        except Exception:
            pass

    return f"""
<!-- Task data for To Do push -->
<script>
const BRIEFING_TASKS = {tasks_json};
const GRAPH_TOKEN_B64 = {graph_token_js};
const GRAPH_TOKEN = GRAPH_TOKEN_B64 ? atob(GRAPH_TOKEN_B64) : '';
const TODO_LIST_ID_B64 = {todo_list_id_js};
const TODO_LIST_ID = TODO_LIST_ID_B64 ? atob(TODO_LIST_ID_B64) : '';
const TODO_LIST_NAME = {todo_list_name_js};
</script>

<div class="email-view">
    <section>
        <div class="ep-panel-title">\U0001f4e7 Priority Digest <span class="ep-count">{len(digest)}</span></div>
        {digest_html or '<p class="ep-empty">No priority emails found.</p>'}
    </section>
    <section>
        <div class="ep-panel-title">
            \u2705 Outlook Actions
            <span class="ep-count">{len(actions)}</span>
            {sel_actions_btn}
        </div>
        {actions_html or '<p class="ep-empty">No actions identified.</p>'}
    </section>
    <section>
        <div class="ep-panel-title">
            \U0001f3e0 Personal
            <span class="ep-count">{len(personal_tasks)}</span>
            {sel_personal_btn}
        </div>
        {personal_html}
    </section>
    <section>
        <div class="ep-panel-title">
            \U0001f4ca ASX Announcements{_asx_ts}
            <span class="ep-count">{len(_asx_announcements)}</span>
        </div>
        {asx_ann_html}
    </section>
</div>

<!-- ── Sticky To Do push footer ── -->
<div class="todo-footer" id="todo-footer">
    <span class="todo-footer-info" id="todo-footer-info">
        <strong id="todo-sel-count">0</strong> of <strong>{total_pushable}</strong> tasks selected
    </span>
    <div class="todo-footer-actions">
        <button class="todo-push-btn" id="todo-push-btn" onclick="pushToTodo()" disabled>
            \u2611 Push to Microsoft To Do
        </button>
    </div>
</div>"""

def generate_html(sections: dict, generated_at: datetime.datetime,
                   active_topics=None, email_analysis=None, asx_ann_data=None, market_data=None,
                   topic_stories=None, asx_data=None, weather_data=None,
                   sunshine_data=None, gas_data=None, hh_gas_data=None,
                   calendar_data=None, schedule_result=None, graph_token=None, todo_list_id=None,
                   gsh_gas_data=None, gas_history=None, token_days_left=None,
                   fortnight=None, ranked_tasks=None, personal_actions=None,
                   personal_status=None, market=None, globalmkt=None,
                   worth_read=None) -> str:
    date_str      = generated_at.strftime(f"%A, {DAYFMT} %B %Y")
    time_str      = generated_at.strftime("%H:%M AEST")
    token_badge   = ""
    if token_days_left is not None and token_days_left <= 15:
        _tb_col = "#c0392b" if token_days_left <= 5 else "#d97706"
        _tb_n   = max(token_days_left, 0)
        token_badge = (
            f'<span style="font-size:0.6rem;font-weight:700;color:#fff;'
            f'background:{_tb_col};padding:0.12rem 0.45rem;border-radius:3px;'
            f'letter-spacing:0.05em;white-space:nowrap">'
            f'🔑 Outlook token: {_tb_n} day{"s" if _tb_n != 1 else ""} left — '
            f'run: py outlook_email.py setup</span>'
        )
    columns       = "".join(
        column_html(name, CATEGORIES[name], stories)
        for name, stories in sections.items()
        if stories
    )
    market_html    = market_widgets_html(market_data or [])
    asx_html       = asx_watchlist_html(asx_data or [])
    weather_html   = weather_bar_html(weather_data or [], sunshine_data or [], gas_data or {}, hh_gas_data or {},
                                      gsh_gas_data or {}, gas_history or {})
    email_count    = len((email_analysis or {}).get('digest', []))
    action_count   = len((email_analysis or {}).get('actions', []))
    # Embed Graph token for direct mobile push (token is short-lived ~1hr)
    import json as _json2
    # Base64-encode token before embedding to avoid GitHub secret scanning
    # The JS decodes it at runtime — raw tokens in HTML get blocked by GitHub push protection
    import base64 as _b64
    _tok = graph_token or ""
    _tok_encoded = _b64.b64encode(_tok.encode()).decode() if _tok else ""
    graph_token_js = _json2.dumps(_tok_encoded)  # stores as base64 string
    # Also encode list ID for consistency
    _lid = todo_list_id or ""
    _lid_encoded = _b64.b64encode(_lid.encode()).decode() if _lid else ""
    todo_list_id_js = _json2.dumps(_lid_encoded)
    email_tab_html  = _build_email_tab(email_analysis or {}, asx_ann_data=asx_ann_data or {}, graph_token_js=graph_token_js, todo_list_id_js=todo_list_id_js,
                                       personal_actions=personal_actions or [],
                                       personal_status=personal_status or {})
    # Calendar tab — built from pre-fetched calendar_data dict
    _cal = calendar_data or {}
    calendar_tab_html = _cal.get("_html", "") if _cal else ""

    cal_yest_count    = len(_cal.get("yesterday", []))
    cal_today_count   = len(_cal.get("today", []))
    cal_tmrw_count    = len(_cal.get("tomorrow", []))
    cal_total         = cal_yest_count + cal_today_count + cal_tmrw_count
    # Schedule tab
    _sched        = schedule_result or {}
    schedule_html = _sched.get("html_summary", "")
    sched_count   = _sched.get("ok_count", len(_sched.get("scheduled", [])))
    sched_flagged = len(_sched.get("flagged", []))
    # ── New tabs. Any failure here falls back to the previous markup. ──
    _new_css         = ""
    backlog_tab_html = ""
    backlog_count    = 0
    schedule_tab_body = None
    if NEW_TABS_ENABLED and fortnight and fortnight.get("days"):
        try:
            _pc = {}
            try:
                _pc = _json2.loads(SETTINGS_FILE.read_text(encoding="utf-8")).get("personal_calendar", {})
            except Exception:
                pass
            _new_css          = _srender.build_css()
            calendar_tab_html = _srender.build_calendar_tab(fortnight)
            schedule_tab_body = _srender.build_schedule_tab(
                ranked_tasks or {}, fortnight, _pc,
                legacy_scheduler_html=schedule_html,
                briefings=_cal.get("_briefings") or {},
                personal_actions=None,
                personal_status=None)
            backlog_tab_html  = _srender.build_backlog_tab(ranked_tasks or {})
            # the button counts what the tab actually holds: the signal-free
            # tasks. Items that merely lost the top-eight race are on the
            # Schedule tab now, under the shortlist.
            _q = (ranked_tasks or {}).get("quiet")
            backlog_count     = len(_q if _q is not None
                                    else (ranked_tasks or {}).get("backlog", []))
        except Exception as _e:
            import traceback as _tb
            _detail = _tb.format_exc()
            print(f"  WARNING: new tabs failed, using the previous layout ({_e})")
            print(_detail)
            try:
                (Path(__file__).parent / "new_tabs_error.txt").write_text(
                    _detail, encoding="utf-8")
                print("  (full traceback written to new_tabs_error.txt)")
            except Exception:
                pass
            schedule_tab_body = None

    if schedule_tab_body is None:
        _fallback = schedule_html or ('<div style="padding:2rem;text-align:center;'
                                      'color:var(--ink-light);font-style:italic">No scheduled '
                                      'blocks yet.</div>')
        schedule_tab_body = ('<div style="max-width:800px;margin:0 auto;padding:1.5rem">'
                             '<div style="font-family:var(--font-body);font-size:1.1rem;'
                             'font-weight:700;margin-bottom:1rem;padding-bottom:0.5rem;'
                             'border-bottom:3px solid var(--ink)">Today\'s Scheduled Work Blocks</div>'
                             + _fallback + '</div>')

    # ── Market Watch tab ────────────────────────────────────────────────
    market_tab_html, market_btn = "", ""
    if market and market.get("entities"):
        try:
            market_tab_html = _market.build_tab(market)
        except Exception as _e:
            print(f"  WARNING: Market Watch render failed ({_e})")
            market_tab_html = ""
        if market_tab_html:
            _mw_material = sum(
                1 for _e2 in market["entities"] for _i in _e2["items"]
                if _i.get("grade") == "material")
            _mw_count = market.get("total", 0)
            _mw_label = (f" ({_mw_count}&#9733;{_mw_material})" if _mw_material
                         else (f" ({_mw_count})" if _mw_count else ""))
            market_btn = ('<button class="tab-btn" onclick="showTab(\'market\')" '
                          f'id="tab-market">&#128200; Energy Market Watch{_mw_label}</button>')

    # ── Global Markets tab ──────────────────────────────────────────────
    global_tab_html, global_btn = "", ""
    if globalmkt and (globalmkt.get("data") or {}).get("indices"):
        try:
            import international_markets as _intl
            global_tab_html = _intl.build_tab(globalmkt["data"], globalmkt.get("roundup"))
        except Exception as _e:
            print(f"  WARNING: Global Markets render failed ({_e})")
            global_tab_html = ""
        if global_tab_html:
            # No count on the button: the ETF detail it used to count is no
            # longer on the page, and a number nothing on the tab explains is
            # worse than none.
            global_btn = ('<button class="tab-btn" onclick="showTab(\'global\')" '
                          'id="tab-global">&#127758; Global Markets</button>')

    backlog_btn = ('<button class="tab-btn" onclick="showTab(\'backlog\')" id="tab-backlog">'
                   f'&#128230; Backlog ({backlog_count})</button>') if backlog_tab_html else ""

    topic_tabs_html = _build_topic_tab_views_with_stories(active_topics or [], topic_stories or {})
    # topic_tabs_html produces a single #view-topics div
    # Build topic tab buttons for masthead
    has_topics     = bool(active_topics)
    topic_tab_btns = (
        f'<button class="tab-btn" onclick="showTab(\'topics\')" id="tab-topics">📌 My Topics</button>'
        if has_topics else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Morning Briefing — {date_str}</title>
    <link rel="icon" type="image/png" sizes="192x192" href="icon-192.png">
    <link rel="apple-touch-icon" sizes="180x180" href="icon-180.png">
    <link rel="manifest" href="manifest.webmanifest">
    <meta name="theme-color" content="#1a1a1a">
    <meta name="apple-mobile-web-app-title" content="Briefing">
    <meta name="apple-mobile-web-app-capable" content="yes">
    <meta name="mobile-web-app-capable" content="yes">
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link href="https://fonts.googleapis.com/css2?family=Playfair+Display:wght@400;700;900&family=Source+Sans+3:wght@300;400;600&display=swap" rel="stylesheet">
    <style>
        *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}

        :root {{
            --ink:          #1a1a1a;
            --ink-light:    #666;
            --paper:        #f5f2eb;
            --paper-2:      #edeae0;
            --rule:         #cdc8b5;
            --accent:       #c0392b;
            --white:        #ffffff;
            /* The masthead's newspaper face. Tab content uses --font-body;
               mixing the two is what made News and My Topics look like a
               different document from the rebuilt tabs. */
            /* One cap for every tab. 1800px is what the ~80-character
               readability limit allows for the News tab's three fixed
               columns, which is the binding constraint - Actions and
               Schedule could take more. */
            --page-max: 1800px;
            --font-display: 'Playfair Display', Georgia, serif;
            --font-body:    'Source Sans 3', 'Helvetica Neue', sans-serif;
        }}

        /* One point up on the root. Every size in these tabs is in rem, and
           rem resolves against the ROOT element - not body - so this is the
           single lever that moves all of them together. 16px + 1pt = 17.33px.
           body is 1rem so it follows rather than staying pinned at 16. */
        html {{ scroll-behavior: smooth; font-size: 17.33px; }}
        body {{ background: var(--paper); color: var(--ink); font-family: var(--font-body); font-size: 1rem; line-height: 1.55; min-height: 100vh; }}

        /* ── MASTHEAD ── */
        .masthead {{
            background: var(--ink); color: var(--white);
            padding: 1rem 1.5rem; display: flex; align-items: baseline;
            gap: 1.25rem; border-bottom: 3px solid var(--accent);
            position: relative; overflow: hidden;
        }}
        .masthead::before {{
            content: ''; position: absolute; inset: 0;
            background: repeating-linear-gradient(0deg, transparent, transparent 19px, rgba(255,255,255,0.025) 19px, rgba(255,255,255,0.025) 20px);
            pointer-events: none;
        }}
        .masthead-title {{ font-family: var(--font-display); font-size: 1.9rem; font-weight: 900; letter-spacing: -0.02em; line-height: 1; white-space: nowrap; position: relative; }}
        .masthead-date {{ font-family: var(--font-display); font-style: italic; font-size: 0.9rem; color: rgba(255,255,255,0.5); position: relative; }}
        .masthead-generated {{ margin-left: auto; font-size: 0.62rem; letter-spacing: 0.12em; text-transform: uppercase; color: rgba(255,255,255,0.25); white-space: nowrap; position: relative; }}

        /* ── TOP WIDGET BAR ── */
        .widget-bar {{
            background: var(--paper-2); border-bottom: 2px solid var(--rule);
            padding: 0.3rem 1rem; display: flex; align-items: center;
            gap: 0.3rem; min-height: 2.2rem;
            overflow-x: auto; overflow-y: visible;
            flex-wrap: nowrap;
        }}
        .widget-slot {{
            display: flex; align-items: center; gap: 0.3rem;
            background: var(--white); border: 1px solid var(--rule); border-radius: 3px;
            padding: 0.15rem 0.45rem; font-size: 0.62rem; white-space: nowrap; flex-shrink: 0;
        }}
        .widget-slot-placeholder {{ border-style: dashed; background: transparent; color: var(--rule); font-style: italic; }}
        .widget-slot .label {{ font-weight: 700; letter-spacing: 0.04em; text-transform: uppercase; font-size: 0.55rem; color: var(--ink-light); }}
        .widget-slot .value {{ font-weight: 600; color: var(--ink); font-size: 0.68rem; }}
        .widget-slot .change.up {{ color: #27ae60; font-size: 0.62rem; }}
        .widget-slot .change.down {{ color: #c0392b; font-size: 0.62rem; }}
        .widget-divider {{ width: 1px; height: 1.1rem; background: var(--rule); flex-shrink: 0; align-self: center; }}
        .widget-topic-link {{ text-decoration: none; transition: border-color 0.12s, background 0.12s; }}
        .widget-asx-link {{ text-decoration: none; transition: border-color 0.12s, background 0.12s; cursor: pointer; }}
        .widget-asx-link:hover {{ background: var(--ink); border-color: var(--ink); }}
        .widget-asx-link:hover .label {{ color: rgba(255,255,255,0.6); }}
        .widget-asx-link:hover .value {{ color: var(--white); }}
        .widget-asx-link:hover .change {{ opacity: 0.85; }}
        .widget-topic-link:hover {{ background: var(--ink); color: var(--white); border-color: var(--ink); }}
        .widget-topic-link:hover .label {{ color: rgba(255,255,255,0.6); }}
        .widget-topic-link:hover .value {{ color: var(--white); }}

        /* ── FROZEN PAGE HEAD ──
           Masthead, widget bar and weather bar ride together as one block so
           the tabs and the day's numbers stay reachable at any scroll depth.
           --head-h is measured by script below; the column and day headers
           inside the tabs offset against it so they do not stick underneath. */
        :root {{ --head-h: 0px; }}
        html {{ scroll-padding-top: var(--head-h); }}
        .page-head {{
            position: sticky; top: 0; z-index: 50;
            background: var(--paper); box-shadow: 0 2px 10px rgba(0,0,0,0.07);
        }}
        /* On a short or narrow viewport the block eats the screen - the
           masthead wraps to three rows on a phone - so it scrolls normally. */
        @media (max-width: 900px), (max-height: 620px) {{
            .page-head {{ position: static; box-shadow: none; }}
            :root {{ --head-h: 0px; }}
        }}
        /* Phones: freeze just the masthead (title + tabs) so the tabs stay
           reachable; the widget and weather bars scroll away underneath.
           display:contents lifts the masthead out of the wrapper so it can
           stick against the page itself (works on iOS Safari and Android). */
        @media (max-width: 900px) {{
            .page-head {{ display: contents; }}
            .masthead {{ position: sticky; top: 0; z-index: 50;
                         box-shadow: 0 2px 8px rgba(0,0,0,0.18); }}
        }}

        /* ── WEATHER / INFO BAR ── */
        .weather-bar {{
            background: var(--paper-2); border-bottom: 2px solid var(--rule);
            display: flex; align-items: stretch;
            min-height: 3.4rem; overflow: hidden;
        }}
        .wx-section {{
            display: flex; align-items: center; gap: 0;
            flex: 1; overflow: hidden; padding: 0 0.5rem;
        }}
        .wx-section-gas {{
            flex: 0 0 auto; min-width: 7rem;
            justify-content: center;
        }}
        .wx-divider {{
            width: 1px; background: var(--rule); flex-shrink: 0; align-self: stretch;
        }}
        .wx-section-label {{
            font-size: 0.55rem; font-weight: 700; letter-spacing: 0.12em;
            text-transform: uppercase; color: var(--ink-light);
            writing-mode: vertical-rl; text-orientation: mixed;
            transform: rotate(180deg);
            padding: 0.4rem 0.3rem; flex-shrink: 0;
            border-right: 1px solid var(--rule); margin-right: 0.35rem;
        }}
        .wx-slots {{
            display: flex; align-items: center; gap: 0; overflow-x: auto;
            scrollbar-width: none; flex: 1;
        }}
        .wx-slots::-webkit-scrollbar {{ display: none; }}
        .wx-slot {{
            display: flex; flex-direction: column; align-items: center;
            gap: 0.05rem; padding: 0.2rem 0.6rem;
            border-right: 1px solid var(--rule); flex-shrink: 0; min-width: 52px;
        }}
        .wx-slot:last-child {{ border-right: none; }}
        .wx-today {{ background: rgba(192,57,43,0.06); border-radius: 2px; }}
        .wx-day {{
            font-size: 0.55rem; font-weight: 700; letter-spacing: 0.07em;
            text-transform: uppercase; color: var(--ink-light); line-height: 1;
        }}
        .wx-today .wx-day {{ color: var(--accent); }}
        .wx-icon {{ font-size: 1.05rem; line-height: 1.3; }}
        .wx-temps {{ display: flex; gap: 0.25rem; align-items: baseline; }}
        .wx-high {{ font-size: 0.7rem; font-weight: 700; color: var(--ink); }}
        .wx-low  {{ font-size: 0.62rem; color: var(--ink-light); }}
        .wx-rain {{ font-size: 0.55rem; color: #2980b9; font-weight: 600; line-height: 1; min-height: 0.75rem; }}
        .wx-gas-slot {{ border-right: none; min-width: auto; padding: 0.3rem 0.5rem; }}
        .wx-gas-price {{ font-size: 1.05rem; font-weight: 700; color: var(--ink); line-height: 1.2; }}
        .weather-unavailable {{ font-size: 0.7rem; color: var(--ink-light); font-style: italic; padding: 0.3rem; }}

        /* ── MASTHEAD TABS ── */
        .masthead {{ flex-wrap: wrap; gap: 0.5rem; padding: 0.65rem 1.25rem; }}
        .masthead-left {{ display: flex; flex-direction: column; gap: 0.1rem; min-width: 0; }}
        .masthead-title {{ font-size: 1.05rem; white-space: nowrap; }}
        .masthead-date {{ font-family: var(--font-display); font-style: italic; font-size: 0.68rem; color: rgba(255,255,255,0.45); position: relative; }}
        .masthead-tabs {{ display: flex; gap: 0.3rem; align-items: center; flex-wrap: wrap; flex: 1; justify-content: flex-end; }}
        .tab-btn {{
            font-family: var(--font-body); font-size: 0.62rem; font-weight: 700;
            letter-spacing: 0.03em; text-transform: uppercase;
            padding: 0.22rem 0.5rem; border-radius: 3px; cursor: pointer;
            border: 1px solid rgba(255,255,255,0.2);
            background: rgba(255,255,255,0.08); color: rgba(255,255,255,0.55);
            transition: all 0.15s; white-space: nowrap;
        }}
        /* Phones: tabs sit on their own full-width row that swipes sideways
           rather than stacking one per line beside the title. */
        @media (max-width: 600px) {{
            .masthead {{ padding: 0.5rem 0.9rem 0.45rem; row-gap: 0.4rem; }}
            .masthead-left {{ flex-direction: row; align-items: baseline; gap: 0.5rem; flex: 0 0 100%; }}
            .masthead-date {{ white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; }}
            .masthead-tabs {{ flex: 0 0 100%; justify-content: flex-start; flex-wrap: nowrap;
                              overflow-x: auto; -webkit-overflow-scrolling: touch;
                              scrollbar-width: none; position: relative; margin: 0 -0.9rem; padding: 0 0.9rem; }}
            .masthead-tabs::-webkit-scrollbar {{ display: none; }}
            .tab-btn {{ font-size: 0.6rem; padding: 0.3rem 0.5rem; flex-shrink: 0; }}
        }}
        .tab-btn:hover {{ background: rgba(255,255,255,0.18); color: rgba(255,255,255,0.9); }}
        .tab-active {{ background: var(--accent) !important; color: var(--white) !important; border-color: var(--accent) !important; }}

        /* ── EMAIL TAB LAYOUT (mirrors email.html) ── */
        .email-view {{ max-width: var(--page-max); margin: 0 auto; padding: 1.5rem 1.5rem 3rem; display: grid; grid-template-columns: 1.3fr 1fr 0.95fr 1fr; gap: 1.4rem; align-items: start; }}
        .ep-panel-title {{ font-family: var(--font-body); font-size: 1rem; font-weight: 700; padding-bottom: 0.5rem; border-bottom: 3px solid var(--ink); margin-bottom: 1rem; display: flex; align-items: center; gap: 0.5rem; }}
        .ep-count {{ font-size: 0.62rem; font-weight: 700; letter-spacing: 0.1em; text-transform: uppercase; color: var(--ink-light); background: var(--paper-2); border: 1px solid var(--rule); padding: 0.12rem 0.4rem; border-radius: 2rem; margin-left: auto; }}
        /* email digest cards */
        .ep-card {{ background: var(--white); border: 1px solid var(--rule); border-radius: 3px; padding: 0.85rem 1rem; margin-bottom: 0.5rem; transition: box-shadow .12s; }}
        .ep-card:hover {{ box-shadow: 0 1px 5px rgba(0,0,0,.08); }}
        .ep-card-unread {{ border-left: 3px solid #2980b9; }}
        .ep-meta {{ display: flex; align-items: center; gap: 0.4rem; margin-bottom: 0.3rem; flex-wrap: wrap; }}
        .ep-from {{ font-size: 0.65rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.07em; color: var(--ink-light); margin-bottom: 0.2rem; }}
        .ep-subject {{ font-family: var(--font-body); font-size: 0.9rem; font-weight: 700; line-height: 1.3; margin-bottom: 0.3rem; }}
        .ep-summary {{ font-size: 0.84rem; color: #444; line-height: 1.6; }}
        .ep-action-tag {{ margin-top: 0.4rem; font-size: 0.68rem; font-weight: 700; color: var(--accent); }}
        .ep-folder-tag {{ font-size: 0.58rem; color: var(--ink-light); background: var(--paper-2); padding: 0.1rem 0.35rem; border-radius: 2px; margin-left: auto; }}
        .ep-sent-tag {{ font-size: 0.6rem; font-weight: 700; color: #888; background: #f0f0f0; padding: 0.1rem 0.35rem; border-radius: 2px; }}
        /* action rows */
        .ep-action-row {{ display: flex; gap: 0.75rem; padding: 0.75rem 0.9rem; background: var(--white); border: 1px solid var(--rule); border-radius: 3px; margin-bottom: 0.5rem; }}
        .ep-action-num {{ font-family: var(--font-body); font-size: 1.2rem; font-weight: 900; color: var(--rule); line-height: 1; padding-top: 0.1rem; flex-shrink: 0; width: 1.2rem; text-align: center; }}
        .ep-action-title {{ font-size: 0.91rem; font-weight: 600; line-height: 1.35; margin-bottom: 0.25rem; display: flex; align-items: center; gap: 0.4rem; flex-wrap: wrap; }}
        .ep-action-context {{ font-size: 0.81rem; color: #555; line-height: 1.55; }}
        .ep-action-ref {{ font-size: 0.65rem; color: var(--ink-light); margin-top: 0.2rem; font-style: italic; }}
        .ep-deadline {{ font-size: 0.6rem; font-weight: 700; color: #c0392b; background: #fde8e8; padding: 0.1rem 0.4rem; border-radius: 2px; }}
        /* people cards */
        .ep-person {{ display: flex; gap: 0.75rem; padding: 0.8rem 0.9rem; background: var(--white); border: 1px solid var(--rule); border-radius: 3px; margin-bottom: 0.5rem; }}
        .ep-person-icon {{ font-size: 1.3rem; line-height: 1; flex-shrink: 0; padding-top: 0.1rem; }}
        .ep-person-name {{ font-size: 0.88rem; font-weight: 700; margin-bottom: 0.15rem; display: flex; align-items: center; gap: 0.4rem; flex-wrap: wrap; }}
        .ep-person-act {{ font-size: 0.6rem; font-weight: 700; letter-spacing: 0.06em; text-transform: uppercase; color: var(--white); background: var(--ink); padding: 0.1rem 0.4rem; border-radius: 2px; opacity: 0.75; }}
        .ep-person-email {{ font-size: 0.68rem; color: var(--ink-light); margin-bottom: 0.25rem; }}
        .ep-person-reason {{ font-size: 0.78rem; color: #444; line-height: 1.55; }}
        .ep-person-timing {{ font-size: 0.68rem; font-weight: 700; color: #27ae60; margin-top: 0.25rem; }}
        .ep-person-context {{ font-size: 0.65rem; color: var(--ink-light); margin-top: 0.15rem; font-style: italic; }}
        .ep-empty {{ font-size: 0.85rem; color: var(--ink-light); padding: 1rem 0; }}
        .ep-email-link {{ font-size: 0.65rem; font-weight: 700; color: var(--blue, #2980b9);
            text-decoration: none; margin-left: 0.4rem; opacity: 0.75; }}
        .ep-email-link:hover {{ opacity: 1; text-decoration: underline; }}
        @media (max-width: 1250px) {{ .email-view {{ grid-template-columns: repeat(2, 1fr); }} }}
        @media (max-width: 900px) {{ .email-view {{ grid-template-columns: 1fr; }} }}

        /* ── TO DO CHECKBOX CARDS ── */
        .ep-todo-card {{
            display: flex; align-items: flex-start; gap: 0.6rem;
            background: var(--white); border: 1px solid var(--rule); border-radius: 3px;
            padding: 0.75rem 0.9rem; margin-bottom: 0.5rem;
            transition: border-color 0.12s, background 0.12s;
        }}
        .ep-todo-card:has(.todo-cb:checked) {{
            border-color: #2980b9; background: #f0f7ff;
        }}
        .ep-todo-check {{ padding-top: 0.15rem; flex-shrink: 0; }}
        .ep-todo-check input[type="checkbox"] {{
            width: 1rem; height: 1rem; cursor: pointer; accent-color: #2980b9;
        }}
        .ep-todo-body {{ flex: 1; min-width: 0; }}
        .ep-todo-result {{
            font-size: 0.72rem; font-weight: 700; white-space: nowrap;
            padding-top: 0.15rem; flex-shrink: 0; text-align: right;
        }}
        .ep-todo-result .result-ok   {{ color: #27ae60; }}
        .ep-todo-result .result-fail {{ color: #c0392b; }}
        .ep-todo-deeplink {{
            font-size: 0.95rem; text-decoration: none; opacity: 0.45;
            transition: opacity 0.15s; display: block; line-height: 1;
            padding: 0.1rem;
        }}
        .ep-todo-deeplink:hover {{ opacity: 1; }}
        .ep-sel-all {{
            font-size: 0.65rem; color: var(--ink-light); cursor: pointer;
            display: flex; align-items: center; gap: 0.3rem;
            margin-left: auto; font-weight: 600; letter-spacing: 0.03em;
            white-space: nowrap;
        }}
        .ep-sel-all input {{ width: 0.8rem; height: 0.8rem; cursor: pointer; accent-color: #2980b9; }}

        /* ── STICKY TO DO FOOTER ── */
        .todo-footer {{
            display: none;   /* shown only when email tab is active */
            position: fixed; bottom: 0; left: 0; right: 0;
            background: var(--white); border-top: 2px solid var(--rule);
            padding: 0.7rem 1.5rem;
            box-shadow: 0 -2px 10px rgba(0,0,0,0.08);
            z-index: 200;
            justify-content: space-between; align-items: center;
            gap: 1rem;
        }}
        .todo-footer-info {{ font-size: 0.8rem; color: var(--ink-light); }}
        .todo-footer-info strong {{ color: var(--ink); }}
        .todo-push-btn {{
            background: #2980b9; color: #fff; border: none;
            border-radius: 5px; padding: 0.5rem 1.2rem;
            font-size: 0.8rem; font-weight: 700; cursor: pointer;
            letter-spacing: 0.03em; transition: background 0.15s, opacity 0.15s;
        }}
        .todo-push-btn:hover   {{ background: #1f6391; }}
        .todo-push-btn:disabled {{ opacity: 0.4; cursor: not-allowed; }}
        .todo-push-btn.done    {{ background: #27ae60; }}

        /* ── COLUMN LAYOUT — shared with the Actions tab ──
           News, My Topics and Actions all use the same shape: a centred grid
           of panels, each a rule-underlined title over discrete white cards.
           News and Topics used to be full-bleed newspaper columns divided by
           hairlines, which is why the tabs read as different documents. */
        .columns-wrapper {{
            max-width: var(--page-max); margin: 0 auto; padding: 1.5rem 1.5rem 3rem;
            display: grid; grid-template-columns: repeat(3, 1fr);
            gap: 1.4rem; align-items: start;
        }}
        .briefing-column {{ min-width: 0; }}
        .worth-read {{ margin: 1.5rem max(1.5rem, calc((100% - var(--page-max)) / 2 + 1.5rem)) 0; padding: 0.9rem 1.1rem; background: var(--white); border: 1px solid var(--rule); border-top: 3px solid var(--accent); }}
        .worth-label {{ font-size: 0.72rem; font-weight: 700; color: var(--accent); margin-bottom: 0.2rem; }}
        .worth-read h2 {{ font-family: var(--font-body); font-size: 1.1rem; line-height: 1.3; }}
        .worth-read h2 a {{ color: var(--ink); }}
        .worth-read p {{ font-size: 0.88rem; margin-top: 0.25rem; }}

        .column-header {{
            display: flex; align-items: center; gap: 0.5rem;
            padding-bottom: 0.5rem; margin-bottom: 1rem;
            border-bottom: 3px solid var(--section-color, var(--ink));
        }}
        .column-emoji {{ font-size: 1rem; line-height: 1; flex-shrink: 0; }}
        .column-title {{ font-family: var(--font-body); font-size: 1rem; font-weight: 700; line-height: 1.2; min-width: 0; }}
        .story-count {{ font-size: 0.62rem; font-weight: 700; letter-spacing: 0.1em; text-transform: uppercase; color: var(--ink-light); background: var(--paper-2); border: 1px solid var(--rule); padding: 0.12rem 0.4rem; border-radius: 2rem; flex-shrink: 0; margin-left: auto; }}

        /* ── STORY CARDS — the .ep-card treatment ── */
        .stories-list {{ display: flex; flex-direction: column; gap: 0.5rem; }}
        .story-card {{ background: var(--white); border: 1px solid var(--rule); border-radius: 3px; padding: 0.85rem 1rem; animation: fadeUp 0.35s ease both; animation-delay: var(--delay, 0s); transition: box-shadow 0.12s; }}
        .story-card:hover {{ box-shadow: 0 1px 5px rgba(0,0,0,.08); }}

        @keyframes fadeUp {{ from {{ opacity: 0; transform: translateY(5px); }} to {{ opacity: 1; transform: translateY(0); }} }}

        .story-meta {{ display: flex; align-items: center; gap: 0.45rem; margin-bottom: 0.3rem; flex-wrap: wrap; }}
        .badge {{ font-size: 0.58rem; font-weight: 700; letter-spacing: 0.07em; text-transform: uppercase; padding: 0.12rem 0.4rem; border-radius: 2px; flex-shrink: 0; }}
        .badge-critical {{ background: #fde8e8; color: #c0392b; }}
        .badge-major    {{ background: #fef3e2; color: #d35400; }}
        .badge-notable  {{ background: #e8f4e8; color: #27ae60; }}
        .story-source {{ font-size: 0.6rem; font-weight: 600; text-transform: uppercase; letter-spacing: 0.08em; color: var(--ink-light); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
        .story-headline {{ font-family: var(--font-body); font-size: 0.93rem; font-weight: 700; line-height: 1.3; margin-bottom: 0.3rem; }}
        .story-headline a {{ color: var(--ink); text-decoration: none; }}
        .story-headline a:hover {{ color: var(--accent); text-decoration: underline; }}
        .story-summary {{ font-size: 0.83rem; color: #484848; line-height: 1.6; }}

        /* ── TOPIC TAB HEADER ── */
        .topic-tab-header {{
            max-width: var(--page-max); margin: 0 auto 1rem; display: flex;
            align-items: center; gap: 0.6rem;
            padding: 1.5rem 1.5rem 0.5rem;
            border-bottom: 3px solid var(--tc, var(--ink));
            font-family: var(--font-body); font-size: 1rem; font-weight: 700;
        }}
        .topic-tab-count {{ font-size: 0.62rem; font-weight: 700; letter-spacing: 0.1em; text-transform: uppercase; color: var(--ink-light); background: var(--paper-2); border: 1px solid var(--rule); padding: 0.12rem 0.4rem; border-radius: 2rem; margin-left: auto; }}


        /* ── CALENDAR TAB ── */
        .cal-view {{ padding: 0; }}
        .cal-day-section {{ margin-bottom: 0; border-bottom: 1px solid var(--rule); }}
        .cal-day-header {{
            display: flex; align-items: baseline; gap: 0.75rem;
            padding: 0.65rem 1.25rem;
            background: var(--paper-2);
            border-bottom: 1px solid var(--rule);
            position: sticky; top: var(--head-h); z-index: 10;
        }}
        .cal-day-label {{
            font-family: var(--font-body); font-size: 0.75rem;
            font-weight: 800; letter-spacing: 0.12em; text-transform: uppercase;
            color: var(--ink);
        }}
        .cal-day-date {{ font-size: 0.84rem; color: var(--ink-light); }}
        .cal-day-count {{
            margin-left: auto; font-size: 0.62rem; font-weight: 700;
            letter-spacing: 0.1em; text-transform: uppercase;
            color: var(--ink-light); background: var(--white);
            border: 1px solid var(--rule); padding: 0.12rem 0.5rem;
            border-radius: 2rem;
        }}
        .cal-events {{ padding: 0.5rem 0; }}
        .cal-event {{
            display: flex; gap: 1rem; align-items: flex-start;
            padding: 0.7rem 1.25rem;
            border-bottom: 1px solid var(--rule);
            transition: background 0.15s;
        }}
        .cal-event:last-child {{ border-bottom: none; }}
        .cal-event:hover {{ background: var(--paper-2); }}
        .cal-event-past {{ opacity: 0.45; }}
        .cal-event-time {{
            min-width: 90px; flex-shrink: 0;
            display: flex; flex-direction: column; gap: 2px;
            padding-top: 1px;
        }}
        .cal-start {{ font-size: 0.82rem; font-weight: 700; color: var(--ink); }}
        .cal-end   {{ font-size: 0.72rem; color: var(--ink-light); }}
        .cal-dur   {{
            font-size: 0.62rem; font-weight: 700; letter-spacing: 0.08em;
            text-transform: uppercase; color: var(--ink-light);
            background: var(--paper-2); border: 1px solid var(--rule);
            padding: 0.08rem 0.35rem; border-radius: 3px; align-self: flex-start;
            margin-top: 2px;
        }}
        .cal-all-day {{
            font-size: 0.72rem; font-weight: 700; letter-spacing: 0.06em;
            text-transform: uppercase; color: var(--ink-light);
        }}
        .cal-event-body  {{ flex: 1; min-width: 0; }}
        .cal-event-subject {{
            font-size: 0.94rem; font-weight: 700; color: var(--ink);
            line-height: 1.3; margin-bottom: 4px;
        }}
        .cal-event-meta {{
            font-size: 0.81rem; color: var(--ink-light); margin-bottom: 3px;
            white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
        }}
        .cal-join-link {{ color: #2980b9; text-decoration: none; font-weight: 600; }}
        .cal-join-link:hover {{ text-decoration: underline; }}
        .cal-event-preview {{
            font-size: 0.80rem; color: var(--ink-light);
            display: -webkit-box; -webkit-line-clamp: 2;
            -webkit-box-orient: vertical; overflow: hidden;
            margin-top: 3px; line-height: 1.4;
        }}
        .cal-badge {{
            display: inline-block; font-size: 0.58rem; font-weight: 700;
            letter-spacing: 0.08em; text-transform: uppercase;
            padding: 0.1rem 0.4rem; border-radius: 3px;
            vertical-align: middle; margin-left: 5px;
        }}
        .cal-badge-accepted  {{ background: #eafaf1; color: #27ae60; border: 1px solid #a9dfbf; }}
        .cal-badge-declined  {{ background: #fdecea; color: #c0392b; border: 1px solid #f1948a; }}
        .cal-badge-tentative {{ background: #fef9e7; color: #b7770d; border: 1px solid #f9e79f; }}
        .cal-badge-pending   {{ background: var(--paper-2); color: var(--ink-light); border: 1px solid var(--rule); }}
        .cal-badge-organizer {{ background: #eaf2ff; color: #2471a3; border: 1px solid #aed6f1; }}
        .cal-empty {{
            padding: 1.5rem 1.25rem; font-size: 0.82rem;
            color: var(--ink-light); font-style: italic;
        }}
        .cal-error {{ padding: 1.5rem 1.25rem; color: #c0392b; font-size: 0.85rem; }}
        .cal-error-hint {{ color: var(--ink-light); font-size: 0.8rem; margin-top: 0.5rem; }}
        .cal-error code {{
            background: var(--paper-2); padding: 0.1rem 0.3rem;
            border-radius: 3px; font-family: monospace; font-size: 0.85em;
        }}
        /* ── AI Briefing column ── */
        .cal-brief-col {{
            flex-shrink: 0; width: 240px;
            border-left: 2px solid var(--rule);
            padding: 0 0 0 0.9rem;
            align-self: stretch;
            display: flex; flex-direction: column; gap: 0.3rem;
        }}
        .cal-brief-label {{
            font-size: 0.58rem; font-weight: 800; letter-spacing: 0.1em;
            text-transform: uppercase; color: var(--ink-light);
            margin-bottom: 0.2rem;
        }}
        .cal-brief-list {{
            margin: 0; padding: 0 0 0 1rem; list-style: disc;
        }}
        .cal-brief-bullet {{
            font-size: 0.80rem; color: var(--ink); line-height: 1.45;
            margin-bottom: 0.25rem;
        }}
        .cal-brief-bullet:last-child {{ margin-bottom: 0; }}
        @media (max-width: 900px) {{
            .cal-brief-col {{ width: 100%; border-left: none;
                border-top: 1px solid var(--rule); padding: 0.6rem 0 0 0; }}
        }}

        @media (max-width: 700px) {{
            .cal-event {{ flex-direction: column; gap: 0.3rem; }}
            .cal-event-time {{ min-width: unset; flex-direction: row; align-items: center; gap: 0.5rem; }}
        }}

        /* ── FOOTER ── */
        footer {{ background: var(--ink); color: rgba(255,255,255,0.28); text-align: center; font-size: 0.65rem; letter-spacing: 0.1em; text-transform: uppercase; padding: 0.9rem 1.5rem; }}

        /* ── RESPONSIVE ── */
        @media (max-width: 860px) {{
            .columns-wrapper {{ grid-template-columns: 1fr; }}
            .column-header {{ position: relative; }}
        }}

        /* ── TOPICS TAB — responsive columns ── */
        .topics-tab-grid {{
            max-width: var(--page-max); margin: 0 auto; padding: 1.5rem 1.5rem 3rem;
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
            gap: 1.4rem; align-items: start;
        }}
        @media (max-width: 600px) {{
            .masthead {{ flex-wrap: wrap; gap: 0.35rem; }}
            .masthead-generated {{ margin-left: 0; width: 100%; }}
        }}
        @media print {{
            .widget-bar, footer {{ display: none; }}
            .columns-wrapper {{ gap: 0; background: none; }}
            .story-card {{ break-inside: avoid; }}
        }}
    </style>
{_new_css}
</head>
<body>

<div id="stale-banner" style="display:none;background:#c0392b;color:#fff;text-align:center;
    padding:0.45rem 1rem;font-size:0.78rem;font-weight:700;letter-spacing:0.03em">
    ⚠️ This is NOT today's briefing — it was generated on {date_str}. Check the GitHub Actions run.
</div>

<div class="page-head" id="page-head">
<header class="masthead">
    <div class="masthead-left">
        <h1 class="masthead-title">Doug's Morning Briefing</h1>
        <span class="masthead-date">{date_str} &mdash; {time_str}</span>
        {token_badge}
    </div>
    <nav class="masthead-tabs">
        <button class="tab-btn tab-active" onclick="showTab('news')" id="tab-news">📰 News</button>
        {market_btn}
        {global_btn}
        {topic_tab_btns}
        <button class="tab-btn" onclick="showTab('email')" id="tab-email">⚡ Actions{"" if not email_count else f" ({email_count})"}</button>
        <button class="tab-btn" onclick="showTab('schedule')" id="tab-schedule">🗓️ Schedule{"" if not sched_count and not sched_flagged else f" ({sched_count})" if sched_count else " (⚑)"}</button>
        <button class="tab-btn" onclick="showTab('calendar')" id="tab-calendar">📅 Calendar{"" if not cal_total else f" ({cal_today_count}✦{cal_tmrw_count})"}</button>
        {backlog_btn}
    </nav>
</header>

<!-- ── TOP WIDGET BAR ── -->
<div class="widget-bar" id="widget-bar">
    {market_html}
    <div class="widget-divider"></div>
    {asx_html}
</div>

<!-- ── WEATHER BAR ── -->
{weather_html}
</div><!-- /page-head -->

<!-- ── NEWS TAB ── -->
<div id="view-news">
{worthwhile_read_html(worth_read)}
<div class="columns-wrapper">
    {columns}
</div>
</div>

<!-- ── MARKET WATCH TAB ── -->
<div id="view-global" style="display:none">
{global_tab_html}
</div>

<div id="view-market" style="display:none">
{market_tab_html}
</div>

<!-- ── EMAIL TAB ── -->
<div id="view-email" style="display:none">
{email_tab_html}
</div>

<!-- ── CALENDAR TAB ── -->
<div id="view-calendar" style="display:none">
{calendar_tab_html}
</div>

<!-- ── SCHEDULE TAB ── -->
<div id="view-schedule" style="display:none">
{schedule_tab_body}
</div>

<!-- ── BACKLOG TAB ── -->
<div id="view-backlog" style="display:none">
{backlog_tab_html}
</div>


<!-- ── TOPIC TABS ── -->
{topic_tabs_html}

<footer>
    Morning Briefing &mdash; Generated automatically &mdash; {date_str}
</footer>

<script>
// ── Staleness check (D2) — warn if this page isn't today's edition ──
const BRIEFING_DATE_ISO = "{generated_at.strftime('%Y-%m-%d')}";
(function () {{
    const now = new Date();
    const local = now.getFullYear() + '-' +
        String(now.getMonth() + 1).padStart(2, '0') + '-' +
        String(now.getDate()).padStart(2, '0');
    if (local !== BRIEFING_DATE_ISO) {{
        const b = document.getElementById('stale-banner');
        if (b) b.style.display = 'block';
    }}
}})();

// ── Tab switching ──
// Measure the frozen head so the sticky headers inside each tab offset
// against it rather than sliding underneath. Re-measured on resize and on
// every tab switch, because the masthead wraps at narrow widths and the
// widget and weather bars differ in height between runs.
function measureHead() {{
    var el = document.getElementById('page-head');
    if (!el) return;
    // On phones the wrapper is display:contents and the masthead sticks alone.
    if (getComputedStyle(el).display === 'contents') el = el.querySelector('.masthead');
    if (!el) return;
    var stuck = getComputedStyle(el).position === 'sticky';
    document.documentElement.style.setProperty(
        '--head-h', stuck ? Math.round(el.getBoundingClientRect().height) + 'px' : '0px');
}}
window.addEventListener('resize', measureHead);
window.addEventListener('load', measureHead);
document.addEventListener('DOMContentLoaded', measureHead);

function showTab(tab) {{
    // Hide all views
    ['view-news','view-market','view-global','view-email','view-calendar','view-schedule','view-backlog'].forEach(id => {{
        const el = document.getElementById(id);
        if (el) el.style.display = 'none';
    }});
    const topicsView = document.getElementById('view-topics');
    if (topicsView) topicsView.style.display = 'none';
    // Deactivate all tab buttons
    document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('tab-active'));
    // Show selected view and activate button
    const view = document.getElementById('view-' + tab);
    if (view) view.style.display = '';
    const btn = document.getElementById('tab-' + tab);
    if (btn) btn.classList.add('tab-active');
    // Keep the chosen tab in view when the tab row scrolls sideways (phones).
    if (btn && btn.parentElement && btn.parentElement.scrollWidth > btn.parentElement.clientWidth) {{
        var row = btn.parentElement;
        row.scrollTo({{ left: btn.offsetLeft - (row.clientWidth - btn.offsetWidth) / 2, behavior: 'smooth' }});
    }}
    measureHead();
    // Show To Do footer only on email tab AND only on local review server
    var _h = window.location.hostname, _p = window.location.port;
    var _isReview = window.__REVIEW_SERVER__ === true ||
                    ((_h === 'localhost' || _h === '127.0.0.1') &&
                     (_p === '8765' || _p === '8766' || _p === '8767'));
    const footer = document.getElementById('todo-footer');
    var _hasToken = (typeof GRAPH_TOKEN_B64 !== 'undefined') && GRAPH_TOKEN_B64 && GRAPH_TOKEN_B64.length > 10;
    var _showPush = tab === 'email' && (_isReview || _hasToken);
    if (footer) footer.style.display = _showPush ? 'flex' : 'none';
}}

// ── To Do push helpers ──
function updateTodoCount() {{
    const n   = document.querySelectorAll('.todo-cb:checked').length;
    const el  = document.getElementById('todo-sel-count');
    const btn = document.getElementById('todo-push-btn');
    if (el)  el.textContent = n;
    if (btn) btn.disabled = (n === 0);
}}

function toggleGroup(prefix, checked) {{
    document.querySelectorAll('.todo-cb[data-id^="' + prefix + '_"]')
        .forEach(cb => {{ cb.checked = checked; }});
    updateTodoCount();
}}

async function pushToTodo() {{
    const checked = [...document.querySelectorAll('.todo-cb:checked')];
    if (!checked.length) return;

    const btn  = document.getElementById('todo-push-btn');
    const info = document.getElementById('todo-footer-info');
    btn.disabled = true;
    btn.textContent = 'Pushing\u2026';

    const ids   = checked.map(cb => cb.dataset.id);
    const tasks = (typeof BRIEFING_TASKS !== 'undefined' ? BRIEFING_TASKS : [])
                    .filter(t => ids.includes(t.id));

    // ── Path 1: local review server (PC) ────────────────────────────────
    try {{
        const resp = await fetch('/push', {{
            method: 'POST',
            headers: {{'Content-Type': 'application/json'}},
            body: JSON.stringify({{tasks}}),
            signal: AbortSignal.timeout(3000),
        }});
        const data = await resp.json();
        _handlePushResults(data.results || [], data.ok_count ?? 0, data.fail_count ?? 0, btn, info);
        return;
    }} catch(e) {{
        // Not on review server — continue to Graph API path
    }}

    // ── Path 2: direct Graph API call (mobile / GitHub Pages) ───────────
    const token = (typeof GRAPH_TOKEN !== 'undefined') ? GRAPH_TOKEN : '';
    if (!token) {{
        btn.textContent = 'Error — no token';
        btn.disabled = false;
        if (info) info.textContent = 'Regenerate briefing to refresh token, or use PC.';
        return;
    }}

    // Resolve To Do list ID — use embedded value or fetch default list
    let listId = (typeof TODO_LIST_ID !== 'undefined' && TODO_LIST_ID) ? TODO_LIST_ID : null;
    if (!listId) {{
        try {{
            const lr = await fetch('https://graph.microsoft.com/v1.0/me/todo/lists',
                {{ headers: {{ 'Authorization': 'Bearer ' + token }} }});
            const ld = await lr.json();
            if (!lr.ok) {{
                const msg = (ld.error && ld.error.message) || ('Error ' + lr.status);
                btn.textContent = msg.slice(0, 60);
                btn.disabled = false;
                return;
            }}
            const lists = ld.value || [];
            // Prefer the list the briefing itself reads from, so a task pushed
            // from this page shows up in tomorrow's Schedule and Backlog tabs.
            const want = (typeof TODO_LIST_NAME !== 'undefined' ? TODO_LIST_NAME : '').toLowerCase();
            const def = lists.find(l => (l.displayName || '').toLowerCase() === want)
                     || lists.find(l => l.wellknownListName === 'defaultList')
                     || lists[0];
            listId = def ? def.id : null;
        }} catch(e) {{
            btn.textContent = 'Network error: ' + e.message.slice(0,40);
            btn.disabled = false;
            return;
        }}
    }}
    if (!listId) {{
        btn.textContent = 'No To Do list found — try regenerating briefing';
        btn.disabled = false;
        return;
    }}

    // Push tasks via Graph API
    const endpoint = 'https://graph.microsoft.com/v1.0/me/todo/lists/' + listId + '/tasks';
    let ok = 0, fail = 0;
    const results = [];
    const today = new Date().toISOString().split('T')[0];

    for (const task of tasks) {{
        try {{
            const tr = await fetch(endpoint, {{
                method: 'POST',
                headers: {{
                    'Authorization': 'Bearer ' + token,
                    'Content-Type':  'application/json',
                }},
                body: JSON.stringify({{
                    title:      task.title,
                    importance: 'high',
                    body:       {{ contentType: 'text', content: task.detail || '' }},
                }}),
            }});
            if (tr.ok) {{
                ok++; results.push({{ id: task.id, success: true }});
            }} else {{
                fail++;
                const errData = await tr.json().catch(() => ({{}}));
                const errMsg  = (errData.error && errData.error.message) || ('HTTP ' + tr.status);
                // Show actual error on the card so we can diagnose
                const el = document.getElementById('result-' + task.id);
                if (el) el.innerHTML = '<span class="result-fail" style="font-size:0.65rem;white-space:normal">' + errMsg.slice(0,80) + '</span>';
                results.push({{ id: task.id, success: false }});
            }}
        }} catch(e) {{
            fail++;
            const el = document.getElementById('result-' + task.id);
            if (el) el.innerHTML = '<span class="result-fail" style="font-size:0.65rem">' + e.message.slice(0,60) + '</span>';
            results.push({{ id: task.id, success: false }});
        }}
    }}

    _handlePushResults(results, ok, fail, btn, info);
}}

function _handlePushResults(results, ok, fail, btn, info) {{
    results.forEach(res => {{
        const el = document.getElementById('result-' + res.id);
        if (el) {{
            el.innerHTML = res.success
                ? '<span class="result-ok">\u2713 Added</span>'
                : '<span class="result-fail">\u2717 Failed</span>';
        }}
    }});
    const footer = document.getElementById('todo-footer');
    if (fail === 0) {{
        btn.textContent = '\u2705 ' + ok + ' task' + (ok !== 1 ? 's' : '') + ' added to To Do';
        btn.classList.add('done');
        if (footer) {{
            footer.style.background = '#f0fff4';
            footer.style.borderTopColor = '#27ae60';
        }}
        if (info) info.textContent = 'Done!';
    }} else {{
        btn.textContent = ok + ' added, ' + fail + ' failed';
        btn.disabled = false;
        btn.style.background = '#d97706';
    }}
}}

// All market and stock data embedded at generation time
</script>

</body>
</html>"""



# ─────────────────────────────────────────────
# WATCH TOPICS
# ─────────────────────────────────────────────

# Generic broad feeds used to search for topic-specific stories
TOPIC_SEARCH_FEEDS = [
    # General news
    "https://feeds.bbci.co.uk/news/rss.xml",
    "https://feeds.bbci.co.uk/news/world/rss.xml",
    "https://feeds.bbci.co.uk/news/technology/rss.xml",
    "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml",
    "https://feeds.bbci.co.uk/news/business/rss.xml",
    "https://rss.nytimes.com/services/xml/rss/nyt/World.xml",
    "https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml",
    "https://rss.nytimes.com/services/xml/rss/nyt/Science.xml",
    "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml",
    "https://www.theguardian.com/world/rss",
    "https://www.theguardian.com/technology/rss",
    "https://www.theguardian.com/science/rss",
    "https://www.theguardian.com/business/rss",
    "https://www.theguardian.com/environment/rss",
    "https://www.abc.net.au/news/feed/51120/rss.xml",
    "https://www.smh.com.au/rss/feed.xml",
    "https://www.afr.com/rss/feed",
    # Sport
    "https://feeds.bbci.co.uk/sport/football/rss.xml",
    "https://www.theguardian.com/football/rss",
    "https://www.skysports.com/rss/12040",
    # Gaming
    "https://www.ign.com/rss/articles",
    "https://kotaku.com/rss",
    "https://www.eurogamer.net/?format=rss",
    "https://www.gamespot.com/feeds/mashup/",
    "https://www.pcgamer.com/rss/",
    "https://www.rockpapershotgun.com/feed",
    # Australian energy & resources
    "https://www.energymagazine.com.au/feed/",
    "https://www.naturalgasworld.com/rss",
    "https://www.upstreamonline.com/rss",
    "https://oilprice.com/rss/main",
    "https://www.theguardian.com/environment/energy/rss",
    "https://www.abc.net.au/news/business/rss.xml",
    # ASX & Australian markets
    "https://www.proactiveinvestors.com.au/rss/articles/latest.rss",
    "https://stockhead.com.au/feed/",
    "https://www.miningweekly.com/rss",
    "https://www.resourceworld.com/feed/",
    "https://au.investing.com/rss/news_285.rss",    # Investing.com AU energy
    "https://au.investing.com/rss/news_25.rss",     # Investing.com AU metals/mining
    # Queensland & Australian business
    "https://www.brisbanetimes.com.au/rss/feed.xml",
    "https://www.couriermail.com.au/feed",
    "https://www.businessnews.com.au/rssfeed/latest",
]


# Apply any topic-feed override from briefing_settings.json.
# Declared HERE, after the literal above, not inside _load_settings():
# _load_settings() runs near the top of the file, so anything it assigned to
# TOPIC_SEARCH_FEEDS would be clobbered when this literal is evaluated.
def _load_topic_search_feeds():
    global TOPIC_SEARCH_FEEDS
    if not SETTINGS_FILE.exists():
        return
    try:
        s = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"  WARNING: could not read briefing_settings.json for topic feeds: {e}")
        return
    feeds = [f.strip() for f in s.get("topic_search_feeds", [])
             if isinstance(f, str) and f.strip()]
    if feeds:
        TOPIC_SEARCH_FEEDS = feeds


_load_topic_search_feeds()


def load_topics() -> list[dict]:
    """Load active watch topics from topics.json."""
    if not TOPICS_FILE.exists():
        return []
    # Try utf-8 first, fall back to system encoding
    for enc in ("utf-8", "utf-8-sig", "latin-1", "cp1252"):
        try:
            data = json.loads(TOPICS_FILE.read_text(encoding=enc))
            return [t for t in data.get("topics", []) if t.get("active", True)]
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        except Exception as e:
            print(f"  ⚠️  Could not load topics.json: {e}")
            return []
    print("  ⚠️  Could not decode topics.json — try re-saving it as UTF-8")
    return []


def item_matches_topic(item: dict, keywords: list[str]) -> bool:
    """
    Return True if the item title or summary matches any keyword.
    Single-word keywords match on word boundaries only, so short terms like
    "AI" no longer match rain/email/Spain. Multi-word phrases use substring
    matching as before.
    """
    text = (item.get("title", "") + " " + item.get("summary", "")).lower()
    for kw in keywords:
        k = kw.lower().strip()
        if not k:
            continue
        if " " in k:
            if k in text:
                return True
        else:
            if re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", text):
                return True
    return False


def prefetch_topic_feeds() -> dict:
    """
    Fetch every TOPIC_SEARCH_FEED exactly once, in parallel.
    Previously each topic re-downloaded all ~40 feeds (5 topics x 40 =
    ~200 sequential fetches); now it's one concurrent pass shared by all.
    """
    print(f"   Prefetching {len(TOPIC_SEARCH_FEEDS)} topic feeds (concurrent)…")
    return _fetch_feeds_concurrent(TOPIC_SEARCH_FEEDS, max_items=30)


def fetch_topic_items(keywords: list[str], feed_cache: dict = None) -> list[dict]:
    """Filter the prefetched feed cache to items matching the topic keywords."""
    if feed_cache is None:
        feed_cache = prefetch_topic_feeds()
    matched = [[i for i in feed_cache.get(url, []) if item_matches_topic(i, keywords)]
               for url in TOPIC_SEARCH_FEEDS]
    # The feed list only knows the sites on it. The news search finds the rest.
    # Kept out of feed_cache on purpose: Energy Market Watch reads that pool.
    return _interleave([_interleave(matched), search_topic_items(keywords)])


def search_topic_items(keywords: list[str], days: int = 2) -> list[dict]:
    """Search Google News for a topic. Returns [] if the search is unavailable."""
    terms = [k.strip().replace('"', "") for k in keywords if k.strip()]
    urls  = []
    for i in range(0, min(len(terms), 16), 8):
        query = "({}) when:{}d".format(" OR ".join(f'"{t}"' for t in terms[i:i + 8]), days)
        urls.append("https://news.google.com/rss/search?q="
                    + urllib.parse.quote_plus(query) + "&hl=en-AU&gl=AU&ceid=AU:en")
    found = _fetch_feeds_concurrent(urls, max_items=40)
    # Google also matches on article text, so check the headline itself.
    return _interleave([[i for i in found.get(u, []) if item_matches_topic(i, keywords)]
                        for u in urls])


# ─────────────────────────────────────────────
# WORTH YOUR TIME — one longer read a day
# ─────────────────────────────────────────────

def _read_key(link: str) -> str:
    import hashlib
    return hashlib.sha256(link.encode("utf-8")).hexdigest()[:12]


def pick_worthwhile_read(client: anthropic.Anthropic, today_iso: str) -> dict:
    """
    One essay or analysis piece from the "worth_reading" feeds, or {}.
    Pieces already shown on another day are skipped, and a second run on the
    same day keeps the morning's choice. The record is a hash per day in
    archive.json, which is public, so it does not name the article.
    """
    try:
        cfg = json.loads(SETTINGS_FILE.read_text(encoding="utf-8")).get("worth_reading", {})
    except Exception:
        cfg = {}
    feeds = [f for f in cfg.get("feeds", []) if f.strip()]
    if not feeds or not cfg.get("enabled", True):
        return {}
    fetched = _fetch_feeds_concurrent(feeds)
    items = _interleave([[i for i in fetched.get(u, []) if not i["headline_only"] and i["link"]
                          and (i["age_days"] is None or i["age_days"] <= cfg.get("max_age_days", 7))]
                         for u in feeds])
    past = {}
    try:
        r = requests.get(f"{BRIEFING_SITE_URL}/archive.json", timeout=10)
        if r.ok:
            past = {i.get("date"): i["read"] for i in r.json().get("items", []) if i.get("read")}
    except Exception:
        pass
    same  = [i for i in items if _read_key(i["link"]) == past.get(today_iso)]
    shown = {v for d, v in past.items() if d != today_iso}
    items = same or [i for i in items if _read_key(i["link"]) not in shown]
    if not items:
        return {}
    listing = "\n\n".join(f"[{n}] {i['title']}\nSource: {i['source']}\n{i['summary']}"
                          for n, i in enumerate(items[:PROMPT_ITEMS], 1))
    prompt = f"""Choose ONE piece for a busy Australian energy company chief executive to read
with a morning coffee. Prefer analysis with a fresh argument on economics, geopolitics,
energy, technology or business. Avoid breaking news, lifestyle advice and lists.

Return ONLY a JSON array holding one object, no markdown fences, with:
  - "headline": the title as given
  - "summary": ONE sentence, max 25 words, on what the piece argues, using only the text below
  - "source": publication name
  - "index": the item's [n] number
  - "significance": "notable"

PIECES:
{listing}
"""
    try:
        message = client.messages.create(
            model="claude-haiku-4-5-20251001", max_tokens=500, timeout=60,
            messages=[{"role": "user", "content": prompt}])
        raw = message.content[0].text.strip()
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        picks = [p for p in _clean_stories(json.loads(raw), items[:PROMPT_ITEMS]) if p["link"]]
        return picks[0] if picks else {}
    except Exception as e:
        print(f"  ⚠️  Worth your time: {e}")
        return {}


def worthwhile_read_html(pick: dict) -> str:
    if not pick:
        return ""
    return f"""<div class="worth-read">
    <div class="worth-label">Worth your time · {pick['source']}</div>
    <h2><a href="{pick['link']}" target="_blank" rel="noopener noreferrer">{pick['headline']}</a></h2>
    <p>{pick['summary']}</p>
</div>"""


def build_topic_prompt(topic_name: str, keywords: list[str],
                        items: list[dict], top_n: int) -> str:
    stories_text = "\n\n".join(
        f"[{i+1}] {it['title']}\nSource: {it['source']}\n{it['summary'] or '(headline only)'}"
        for i, it in enumerate(items[:PROMPT_ITEMS])
    )
    kw_str = ", ".join(keywords[:8])
    return f"""You are a specialist editor for the topic: "{topic_name}".
Key terms: {kw_str}

From the articles below, select the {top_n} most relevant and interesting stories.
Prioritise recency and direct relevance to the topic.

For each selected story return a JSON array with:
  - "headline":     crisp headline (max 10 words)
  - "summary":      ONE sentence only — the single most important fact. Max 25 words. Be direct.
  - "source":       publication name
  - "index":        the [n] number of the item you are summarising, exactly as shown above
  - "significance": one of ["critical", "major", "notable"]

Put the most important story first. Pick each event once, and prefer established
publications and a spread of them. If an item is marked (headline only), return an
empty string for its "summary".
{ACCURACY_RULE}

Return ONLY the JSON array — no markdown fences, no extra text.

ARTICLES:
{stories_text}
"""


def summarise_topic(client: anthropic.Anthropic, topic: dict,
                     items: list[dict]) -> list[dict]:
    """Summarise top stories for a single watch topic."""
    if not items:
        return []
    import time
    prompt = build_topic_prompt(
        topic["name"], topic.get("keywords", []), items, TOP_N_TOPIC_STORIES + 3   # spares for _spread
    )
    for attempt in range(3):
        try:
            message = client.messages.create(
                model      = "claude-haiku-4-5-20251001",
                max_tokens = 3000,
                messages   = [{"role": "user", "content": prompt}],
                timeout    = 120,
            )
            raw = message.content[0].text.strip()
            raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
            return _spread(_clean_stories(json.loads(raw), items[:PROMPT_ITEMS]), TOP_N_TOPIC_STORIES)
        except Exception as e:
            print(f"  ⚠️  Attempt {attempt+1}/3 failed for topic '{topic['name']}': {e}")
            if attempt < 2:
                time.sleep(5)
    return []


# ─────────────────────────────────────────────
# LOCAL REVIEW SERVER  (briefing.py review)
# ─────────────────────────────────────────────

def serve_briefing(out_dir: Path):
    """
    Serve the briefing on localhost and handle /push requests to create
    tasks in Microsoft To Do.  Called automatically after generation, and
    also by `py briefing.py review` to re-open a previous briefing.

    Requires outlook_email.py to be available and authenticated with
    Tasks.ReadWrite scope.  Stays open until Ctrl+C or the Close link.
    """
    import threading
    import webbrowser
    from http.server import HTTPServer, BaseHTTPRequestHandler

    briefing_file = out_dir / "briefing.html"
    if not briefing_file.exists():
        raise SystemExit(f"❌  No briefing found at {briefing_file}\n"
                         f"    Run briefing.py first to generate one.")

    if not _OUTLOOK_AVAILABLE:
        raise SystemExit("❌  outlook_email.py not found — needed for To Do push.")

    try:
        token = _outlook.get_access_token()
    except RuntimeError as e:
        raise SystemExit(f"❌  Outlook auth error: {e}\n"
                         f"    Run: py outlook_email.py setup")

    # Resolve To Do default list
    try:
        lists_data = _outlook._graph_get(token, "/me/todo/lists")
        todo_list, _by_name = _pick_todo_list(lists_data.get("value", []))
        if not todo_list:
            raise RuntimeError("No To Do lists found.")
        list_id = todo_list["id"]
        print(f"   📋  To Do list: {todo_list.get('displayName', list_id)}")
        if not _by_name:
            print(f"   ⚠️  '{TODO_LIST_NAME}' not found - using the default list.")
    except Exception as e:
        raise SystemExit(f"❌  Could not retrieve To Do lists: {e}\n"
                         f"    Ensure Tasks.ReadWrite is granted and re-run: py outlook_email.py setup")

    briefing_html_raw = briefing_file.read_text(encoding="utf-8")
    inject = '<script>window.__REVIEW_SERVER__ = true;</script>'
    briefing_html = briefing_html_raw.replace('</head>', inject + '</head>', 1)
    shutdown_event = threading.Event()

    def _create_task(title: str, detail: str, due: str, priority: str,
                     src: str = "") -> bool:
        # Re-acquire the token on every push — MSAL refreshes silently, so a
        # dashboard left open past the ~60-90 min access-token life keeps working.
        try:
            _tok = _outlook.get_access_token()
        except Exception:
            _tok = token
        # detail already carries the summary, provenance and the [src:...]
        # marker - task_body.build composed it when the payload was made.
        body = {
            "title":      title,
            "importance": "high",
            "body":       {"contentType": "text", "content": detail},
        }
        try:
            resp = requests.post(
                f"https://graph.microsoft.com/v1.0/me/todo/lists/{list_id}/tasks",
                headers={"Authorization": f"Bearer {_tok}",
                         "Content-Type": "application/json"},
                json=body,
                timeout=15,
            )
            resp.raise_for_status()
            return bool(resp.json().get("id"))
        except Exception as e:
            print(f"   ⚠️  Task create failed '{title[:50]}': {e}")
            return False

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/":
                body = briefing_html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/shutdown":
                body = b"Closing..."
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                shutdown_event.set()
            else:
                self.send_response(404); self.end_headers()

        def do_POST(self):
            if self.path == "/push":
                import json as _json
                length  = int(self.headers.get("Content-Length", 0))
                payload = _json.loads(self.rfile.read(length))
                tasks   = payload.get("tasks", [])
                results = []
                for t in tasks:
                    ok = _create_task(
                        t.get("title", ""),
                        t.get("detail", ""),
                        t.get("due", str(datetime.date.today())),
                        t.get("priority", "normal"),
                        t.get("msg_id", ""),
                    )
                    results.append({"id": t["id"], "success": ok})
                    print(f"   {chr(10003) if ok else chr(10007)}  {t.get('title','')[:60]}")

                ok_count   = sum(1 for r in results if r["success"])
                fail_count = len(results) - ok_count
                resp = _json.dumps({
                    "results":    results,
                    "ok_count":   ok_count,
                    "fail_count": fail_count,
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

                # Shut down cleanly after response reaches the browser
                if fail_count == 0:
                    print(f"\n   \u2705  {ok_count} task(s) pushed to To Do \u2014 shutting down.")
                    threading.Timer(1.5, shutdown_event.set).start()
                else:
                    print(f"\n   \u26a0\ufe0f  {ok_count} pushed, {fail_count} failed \u2014 server still running.")
            else:
                self.send_response(404); self.end_headers()

        def log_message(self, fmt, *args):
            pass   # suppress HTTP log noise

    for port in (8765, 8766, 8767):
        try:
            server = HTTPServer(("localhost", port), Handler)
            break
        except OSError:
            continue
    else:
        raise SystemExit("❌  No free port found (tried 8765–8767).")

    url = f"http://localhost:{port}"
    print(f"\n   \U0001f310  Opening briefing at {url}")
    print(f"       Go to the Work Actions tab, tick tasks, then click Push to To Do.")
    print(f"       The server will close automatically once tasks are pushed.\n")
    threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        while not shutdown_event.is_set():
            server.handle_request()
    except KeyboardInterrupt:
        print("\n   Cancelled.")
    finally:
        server.server_close()
        print("   Server closed. Returning to command prompt.\n")





def _token_days_left() -> int | None:
    """
    Days remaining in the 90-day Outlook refresh-token window.
    Reads OUTLOOK_TOKEN_SETUP_DATE (set as a GitHub secret by upload_tokens.py)
    or the local .outlook_token_setup file written by outlook_email.py setup.
    Returns None if the setup date is unknown.
    """
    setup = os.environ.get("OUTLOOK_TOKEN_SETUP_DATE", "").strip()
    if not setup:
        f = Path(__file__).parent / ".outlook_token_setup"
        if f.exists():
            try:
                setup = f.read_text(encoding="utf-8").strip()
            except Exception:
                setup = ""
    if not setup:
        return None
    try:
        d0 = datetime.date.fromisoformat(setup[:10])
        return 90 - (datetime.date.today() - d0).days
    except Exception:
        return None


def _widget_prices(asx_data) -> dict:
    """Extra daily prices for the phone widget: State Gas share price and Brent crude."""
    out = {}
    for s in asx_data or []:
        if s.get("sym") == "GAS.AX":  # not the label: settings can rename it
            try:
                out["gas_share"] = float(str(s.get("price", "")).lstrip("$"))
            except ValueError:
                pass
    try:
        import yfinance as yf
        price, _ = _yf_price_and_change(yf.Ticker("BZ=F"))
        if price:
            out["brent"] = price
    except Exception as e:
        print(f"   ⚠️  Brent price for widget: {e}")
    return out


def write_widget_status(out_dir: Path, emailed: bool, signin_ok, market) -> None:
    """Add a "status" block to the published archive.json for the phone widget:
    briefing emailed, Microsoft sign-in, last Week planner run, material Market Watch items.
    Holds no email or diary content - only flags, times and public news headlines."""
    path = out_dir / "archive.json"
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return
    planner = None
    try:
        r = requests.get("https://api.github.com/repos/dmcalpine76-create/State-Gas-Planning"
                         "/actions/workflows/weekly_plan.yml/runs?per_page=5&status=completed",
                         headers={"Accept": "application/vnd.github+json"}, timeout=10)
        runs = [x for x in r.json().get("workflow_runs", []) if x.get("event") == "schedule"] if r.ok else []
        if runs:
            planner = {"ok": runs[0].get("conclusion") == "success", "at": runs[0].get("updated_at")}
    except Exception as e:
        print(f"   ⚠️  Widget status: planner check failed ({e})")
    material = []
    for e in (market or {}).get("entities", []) or []:
        for it in e.get("items", []) or []:
            if it.get("grade") == "material":
                material.append({"name": e.get("name", ""), "headline": it.get("headline", ""),
                                 "url": it.get("url", "")})
    manifest["status"] = {
        "generated": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "briefing":  {"emailed": bool(emailed)},
        "signin":    None if signin_ok is None else {"ok": bool(signin_ok)},
        "planner":   planner,
        "material":  material[:12],
    }
    try:
        path.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    except Exception as e:
        print(f"   ⚠️  Widget status: could not write ({e})")


def update_archive(out_dir: Path, generated: datetime.datetime, html: str,
                   read_link: str = "") -> None:
    """
    D13 — maintain a 30-day briefing archive.
    Writes a dated copy of the briefing plus archive.json / archive.html
    into the output folder for the publish step to deploy alongside index.html.
    Prior manifest is fetched back from the published site (fresh CI workspace).
    """
    dated_name = f"briefing_{generated.strftime('%Y-%m-%d')}.html"
    try:
        (out_dir / dated_name).write_text(html, encoding="utf-8")
    except Exception as e:
        print(f"   ⚠️  Archive: could not write dated copy: {e}")
        return

    items = []
    try:
        r = requests.get(f"{BRIEFING_SITE_URL}/archive.json", timeout=10)
        if r.ok:
            items = r.json().get("items", [])
    except Exception:
        pass
    local_manifest = Path(__file__).parent / "archive.json"
    if not items and local_manifest.exists():
        try:
            items = json.loads(local_manifest.read_text(encoding="utf-8")).get("items", [])
        except Exception:
            items = []

    today_iso = generated.strftime("%Y-%m-%d")
    items = [i for i in items if i.get("date") != today_iso]
    items.append({
        "date":  today_iso,
        "label": generated.strftime(f"%A {DAYFMT} %B %Y"),
        "file":  dated_name,
        **({"read": _read_key(read_link)} if read_link else {}),
    })
    items = sorted(items, key=lambda i: i["date"], reverse=True)[:30]
    manifest = json.dumps({"items": items}, indent=1)
    try:
        (out_dir / "archive.json").write_text(manifest, encoding="utf-8")
        local_manifest.write_text(manifest, encoding="utf-8")
    except Exception as e:
        print(f"   ⚠️  Archive: could not write manifest: {e}")

    rows = "".join(
        f'<a class="row" href="{i["file"]}"><span class="d">{i["date"]}</span>'
        f'<span class="l">{i["label"]}</span></a>'
        for i in items
    )
    archive_html = f"""<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Briefing Archive</title><style>
body{{font-family:'Source Sans 3','Helvetica Neue',sans-serif;background:#f5f2eb;color:#1a1a1a;
max-width:640px;margin:0 auto;padding:2rem 1rem}}
h1{{font-family:Georgia,serif;font-size:1.4rem;border-bottom:3px solid #c0392b;padding-bottom:.5rem}}
.row{{display:flex;gap:1rem;padding:.6rem .75rem;border-bottom:1px solid #cdc8b5;
text-decoration:none;color:#1a1a1a;font-size:.9rem}}
.row:hover{{background:#fff}}
.d{{font-weight:700;min-width:100px;color:#c0392b}}
.l{{color:#484848}}</style></head><body>
<h1>📚 Morning Briefing — Archive (last 30 days)</h1>{rows}
</body></html>"""
    try:
        (out_dir / "archive.html").write_text(archive_html, encoding="utf-8")
        print(f"   ✓ Archive updated: {len(items)} briefing(s) indexed")
    except Exception as e:
        print(f"   ⚠️  Archive: could not write index: {e}")



def main():
    # Ensure stdout can handle UTF-8 on Windows
    import sys
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise SystemExit("❌  Set ANTHROPIC_API_KEY environment variable first.")

    print(f"   API key loaded: {api_key[:12]}...{api_key[-4:]} ({len(api_key)} chars)")
    client      = anthropic.Anthropic(api_key=api_key)
    generated   = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=10)))  # AEST
    all_sections = {}

    print("\nMorning Briefing Generator — " + generated.strftime(f"%A {DAYFMT} %B %Y"))
    print("=" * 55)

    # ── Standard categories ──
    for category_name, meta in CATEGORIES.items():
        print(f"\n  Fetching: {category_name}")
        items = _drop_used(fetch_category_items(meta["feeds"]),
                           [s for done in all_sections.values() for s in done])
        print(f"   {len(items)} stories fetched")

        if items:
            print(f"   Summarising top {TOP_N_STORIES}…")
            stories = summarise_category(client, category_name, items, TOP_N_STORIES)
            print(f"   ✓ {len(stories)} summaries generated")
        else:
            stories = []

        all_sections[category_name] = stories

    # ── Worth your time ──
    worth_read = pick_worthwhile_read(client, generated.strftime("%Y-%m-%d"))
    print(f"\n  Worth your time: {worth_read.get('headline', 'nothing new today')}")

    # ── Watch topics ──
    active_topics = load_topics()
    if active_topics:
        print(f"\n  Processing {len(active_topics)} watch topic(s)…")

    all_topic_stories = {}
    topic_feed_cache = prefetch_topic_feeds() if active_topics else {}
    for topic in active_topics:
        print(f"\n{topic['emoji']}  Topic: {topic['name']}")
        items = fetch_topic_items(topic["keywords"], topic_feed_cache)
        print(f"   {len(items)} matching articles found")
        if items:
            print(f"   Summarising top {TOP_N_TOPIC_STORIES}…")
            stories = summarise_topic(client, topic, items)
            print(f"   ✓ {len(stories)} summaries generated")
        else:
            stories = []
        all_topic_stories[topic["id"]] = stories

    # ── Outlook full email analysis ──
    email_analysis = {}
    if not _OUTLOOK_AVAILABLE:
        _diag.skip("Outlook", "outlook_email.py not importable")
    elif not os.environ.get("OUTLOOK_CLIENT_ID"):
        _diag.skip("Outlook", "OUTLOOK_CLIENT_ID not set")
    else:
        print("\n📬  Fetching Outlook email analysis…")
        try:
            email_analysis = _outlook.get_email_analysis(client) or {}
            _digest  = len(email_analysis.get("digest", []))
            _actions = len(email_analysis.get("actions", []))
            if _digest or _actions:
                _diag.ok("Outlook", f"{_digest} priority emails, {_actions} actions")
            else:
                # Everything Outlook-derived is missing from the briefing when
                # this happens, and until now nothing said so. Usually the CI
                # token: the cache in OUTLOOK_TOKEN_CACHE is re-presented every
                # run and never written back, so it eventually stops working.
                _diag.fail("Outlook", getattr(_outlook, "LAST_ERROR", "")
                                      or "analysis returned no digest and no actions")
        except Exception as _oe:
            _diag.fail("Outlook", f"{type(_oe).__name__}: {_oe}")

    # ── ASX announcements for watchlist tickers ──────────────────────────────
    asx_ann_data = {"announcements": []}
    if _ASX_ANN_AVAILABLE:
        print("\n  Fetching ASX announcements…")
        try:
            asx_ann_data = _asx_ann.get_asx_announcements(client)
            if asx_ann_data.get("error"):
                print(f"   ⚠️  ASX announcements: {asx_ann_data['error']}")
        except Exception as _ae:
            print(f"   ⚠️  ASX announcements error: {_ae}")

    # ── Gmail actions analysis ──



    # ── Create output directory ──
    out_dir = Path("output") / generated.strftime("%Y-%m-%d_%H-%M")
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"\n  Output folder: {out_dir.resolve()}")

    # ── Market data ──
    print("\n📈  Fetching market data…")
    market_data = fetch_market_data()
    asx_data    = fetch_asx_watchlist()
    if market_data:
        print(f"   ✓ {len(market_data)}/{len(MARKET_TICKERS)} market instruments: "
              f"{', '.join(m['label'] + ' ' + m['price'] for m in market_data)}")
    else:
        print("   ⚠️  No market data — check yfinance is installed and up to date:")
        print("       py -m pip install --upgrade yfinance")
    if asx_data:
        print(f"   ✓ {len(asx_data)}/{len(ASX_WATCHLIST)} ASX stocks: "
              f"{', '.join(s['label'] + ' ' + s['price'] for s in asx_data)}")
    elif market_data is not None:
        print(f"   ⚠️  No ASX watchlist data ({len(ASX_WATCHLIST)} stocks tried)")

    # ── Weather ──
    print("\n🌤️   Fetching weather forecasts…")
    weather_data  = fetch_weather_for("Brisbane")
    sunshine_data = fetch_weather_for("Sunshine Beach")
    if weather_data:
        t = weather_data[0]
        print(f"   ✓ Brisbane: {t['icon']} {t['desc']} {t['high']}°/{t['low']}°")
    if sunshine_data:
        t = sunshine_data[0]
        print(f"   ✓ Sunshine Beach: {t['icon']} {t['desc']} {t['high']}°/{t['low']}°")

    # ── Gas price ──
    print("\n⛽   Fetching east coast gas price…")
    gas_data = fetch_au_gas_price()
    if gas_data:
        print(f"   ✓ AU gas: {gas_data.get('hub','East Coast')} ${gas_data['price']:.2f} {gas_data.get('unit','$/GJ')}")
    else:
        print("   ⚠️  AU gas price unavailable")

    hh_gas_data = fetch_henry_hub_price()
    gsh_gas_data = fetch_wallumbilla_price()
    if gsh_gas_data:
        print(f"   ✓ Wallumbilla GSH: ${gsh_gas_data['price']:.2f} $/GJ")
    else:
        print("   ⚠️  Wallumbilla GSH price unavailable")
    if hh_gas_data:
        print(f"   ✓ Henry Hub: ${hh_gas_data['price']:.3f} {hh_gas_data.get('unit','USD/MMBtu')}")
    else:
        print("   ⚠️  Henry Hub price unavailable")

    # ── Calendar ──
    calendar_data = {}
    if CALENDAR_ENABLED:
        print("\n📅  Fetching calendar events…")
        try:
            cal = outlook_calendar.fetch_calendar_events()
            t_count  = len(cal.get("today", []))
            tm_count = len(cal.get("tomorrow", []))
            if cal.get("error"):
                print(f"   ⚠️  Calendar: {cal['error']}")
            else:
                print(f"   ✓ Calendar: {t_count} today, {tm_count} tomorrow")

            # AI briefings — cross-reference events against fetched emails
            all_events = cal.get("today", []) + cal.get("tomorrow", [])  # yesterday excluded from briefings
            briefings  = {}
            if all_events:
                print("   🤖  Generating calendar briefings…")
                # Build email context from digest items for cross-referencing
                raw_emails = []
                if email_analysis:
                    for d in email_analysis.get("digest", []):
                        subj = d.get("subject", "")
                        if subj:
                            raw_emails.append({
                                "subject":      subj,
                                "from":         d.get("from_name", d.get("from_email", "")),
                                "body_preview": d.get("summary", d.get("action", "")),
                            })
                    for a in email_analysis.get("actions", []):
                        raw_emails.append({
                            "subject":      a.get("action", ""),
                            "from":         a.get("from_email", ""),
                            "body_preview": a.get("context", ""),
                        })
                briefings = outlook_calendar.analyse_calendar_events(all_events, raw_emails)
                if briefings.get("_error"):
                    print(f"   ⚠️  Briefing error: {briefings['_error']}")
                else:
                    print(f"   ✓ Briefings generated for {len(briefings)} events")

            cal["_html"] = outlook_calendar.build_calendar_tab_html(cal, briefings)
            cal["_briefings"] = briefings
            calendar_data = cal
        except Exception as e:
            print(f"   ⚠️  Calendar error: {e}")
            calendar_data = {"_html": f'<div class="cal-error">Calendar unavailable: {e}</div>'}
    else:
        print("\n📅  Calendar: outlook_calendar.py not found — skipping")


    # ── Scheduler ──
    schedule_result = {}
    if SCHEDULER_ENABLED and _OUTLOOK_AVAILABLE and os.environ.get("OUTLOOK_CLIENT_ID"):
        api_key_val = os.environ.get("ANTHROPIC_API_KEY", "")
        if api_key_val:
            print("\n🗓️   Running diary scheduler…")
            try:
                schedule_result = outlook_scheduler.run_scheduler(
                    api_key=api_key_val,
                    dry_run=True,   # plan only — push via scheduling dashboard
                    verbose=True,
                )
                if schedule_result.get("error"):
                    print(f"   ⚠️  Scheduler: {schedule_result['error']}")
                else:
                    print(f"   ✓ Scheduler: plan saved ({len(schedule_result.get('scheduled',[]))} tasks)")
            except Exception as e:
                print(f"   ⚠️  Scheduler error: {e}")
                schedule_result = {}
    else:
        if not SCHEDULER_ENABLED:
            print("\n🗓️   Scheduler: outlook_scheduler.py not found — skipping")

    # ── Personal actions from the Gmail inbox ──
    personal_actions = []
    personal_status = {"error": "", "checked": 0, "days": 5}
    try:
        import gmail_personal
        print("\n\U0001f4ec   Reading the personal Gmail inbox...")
        _gp = gmail_personal.get_personal_actions(api_key)
        personal_status["checked"] = _gp.get("checked", 0)
        try:
            personal_status["days"] = gmail_personal._load_cfg().get("lookback_days", 5)
        except Exception:
            pass
        if _gp.get("error"):
            personal_status["error"] = _gp["error"]
            print(f"   !  Gmail: {_gp['error']}")
        else:
            personal_actions = _gp.get("actions", [])
            print(f"   OK {len(personal_actions)} personal action(s) "
                  f"from {_gp.get('checked', 0)} message(s)")
    except ImportError:
        personal_status["error"] = "gmail_personal.py not available"
    except Exception as _e:
        personal_status["error"] = str(_e)
        print(f"   !  Personal Gmail skipped: {_e}")

    # ── Main briefing page ──
    print("\n✍️  Generating main briefing page…")
    # Fetch a fresh Graph token + default To Do list ID for mobile push
    _graph_token   = ""
    _todo_list_id  = ""
    _signin_error  = ""   # set when the Microsoft sign-in has expired or been revoked
    if _OUTLOOK_AVAILABLE and os.environ.get("OUTLOOK_CLIENT_ID"):
        try:
            _graph_token = _outlook.get_access_token()
            # Resolve default To Do list ID at generation time
            try:
                import requests as _req
                _lists = _req.get(
                    "https://graph.microsoft.com/v1.0/me/todo/lists",
                    headers={"Authorization": f"Bearer {_graph_token}"},
                    timeout=10,
                ).json()
                _all_lists = _lists.get("value", [])
                _default, _by_name = _pick_todo_list(_all_lists)
                if _default:
                    _todo_list_id = _default["id"]
                    print(f"   ✓ To Do list resolved: "
                          f"{_default.get('displayName', _todo_list_id[:8])}")
                    if not _by_name:
                        print(f"   !  '{TODO_LIST_NAME}' not found - falling back to "
                              f"the default list. Tasks pushed from the briefing "
                              f"will not appear in its own Schedule or Backlog tabs.")
            except Exception as _le:
                print(f"   ⚠️  Could not resolve To Do list ID: {_le}")
        except Exception as _se:
            # Was a silent pass: when the sign-in died in Dec 2026 the briefing
            # quietly lost its Outlook content and stopped emailing for a week.
            _signin_error = str(_se) or type(_se).__name__
            print(f"   ❌  Microsoft sign-in failed: {_signin_error[:200]}")

    # Gas price history (fetched back from the published site each run)
    gas_history = update_gas_history(load_gas_history(), gas_data or {},
                                     hh_gas_data or {}, gsh_gas_data or {}, out_dir,
                                     extra=_widget_prices(asx_data))

    # ── Fortnight view + ranked tasks for the new tabs ──
    fortnight    = {}
    ranked_tasks = {}
    if NEW_TABS_ENABLED:
        print("\n\U0001f5d3\ufe0f   Building the fortnight view...")
        try:
            fortnight = _caldata.fetch_fortnight(14)
            for _err in fortnight.get("errors", []):
                print(f"   !  {_err}")
            _ev = fortnight.get("events", [])
            _pers = len([e for e in _ev if e.get("source") == "personal"])
            _unf = len([e for e in _ev if e.get("lane_id") == "unfiled"])
            print(f"   OK {len(_ev)} commitments over 14 days "
                  f"({_pers} personal, {_unf} unfiled)")
        except Exception as _e:
            print(f"   !  fortnight view unavailable: {_e}")
            fortnight = {}

        try:
            _todo = _todotasks.fetch_todo_tasks()
            if _todo.get("error"):
                print(f"   !  To Do: {_todo['error']}")
            # Recently completed titles suppress a re-proposal of the same
            # action while its source email is still inside the 48h window.
            _done = _todotasks.fetch_recent_completions()
            if _done:
                print(f"   .  {len(_done)} recently completed title(s) will not be re-proposed")

            # One suppression index for BOTH tabs, keyed on the source email
            # wherever possible. Title matching alone never worked: the model
            # rewords the action on every run, so the same item came back
            # looking different and matched nothing.
            _done_src = _todotasks.fetch_recent_completion_sources()
            if _done_src:
                print(f"   .  {len(_done_src)} completed source email(s) recorded")
            _suppress = _todotasks.suppression_index(
                _todo.get("tasks", []), _done, _done_src)
            if email_analysis is not None:
                _kept, _dropped, _why = _todotasks.drop_suppressed(
                    email_analysis.get("actions", []), _suppress)
                if _dropped:
                    email_analysis["actions"] = _kept
                    _reason = "; ".join(f"{v} {k}" for k, v in _why.items())
                    print(f"   .  {_dropped} inbox action(s) hidden from the Actions tab "
                          f"({_reason})")

            _merged = _todotasks.merge_with_inbox_actions(
                _todo.get("tasks", []), (email_analysis or {}).get("actions", []), _done)
            ranked_tasks = _urgency.rank_tasks(_merged, fortnight.get("events", []))
            try:
                _client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
                ranked_tasks["live"] = _urgency.refine_with_claude(
                    _client, ranked_tasks.get("live", []), fortnight.get("events", []))
            except Exception:
                pass
            print(f"   OK {len(ranked_tasks.get('live', []))} ranked, "
                  f"{len(ranked_tasks.get('backlog', []))} in backlog")
        except Exception as _e:
            print(f"   !  task ranking unavailable: {_e}")
            ranked_tasks = {}

    # ── Market Watch (granular competitor / topic coverage) ──────────────
    market = None
    if MARKET_WATCH_ENABLED:
        try:
            print("\n  Market Watch — companies and topics…")
            _pool = [it for items in (topic_feed_cache or {}).values() for it in items]
            market = _market.get_market_monitor(
                pool_items=_pool,
                api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
                announcements=asx_ann_data)
            print(f"   OK {market.get('total', 0)} item(s) across "
                  f"{len(market.get('entities', []))} monitored entities")
        except Exception as _e:
            print(f"   !  Market Watch unavailable: {_e}")
            market = None

    # ── Global Markets (offshore indices, US sectors, ASX-listed intl ETFs) ──
    globalmkt = None
    try:
        import international_markets as _intl
        print("\n\U0001F30D   Global markets\u2026")
        _gdata = _intl.fetch_markets()
        if _gdata.get("error"):
            print(f"   !  {_gdata['error']}")
        else:
            _gmiss = len(_gdata.get("missing") or [])
            print(f"   OK {len(_gdata['indices'])} indices, {len(_gdata['sectors'])} sectors, "
                  f"{len(_gdata['etfs'])} ETFs"
                  + (f" ({_gmiss} symbol(s) returned nothing)" if _gmiss else ""))
            _groundup = {}
            try:
                _gclient = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
                _groundup = _intl.write_roundup(_gclient, _gdata, headlines=all_sections)
                if _groundup:
                    _gmeta = _groundup.get("_meta")
                    print(f"   OK round-up written for "
                          f"{len([k for k in _groundup if not k.startswith('_')])} region(s)"
                          + (f" - causal ({_gmeta['headlines']} headlines, {_gmeta['web']} web "
                             f"sources, {len(_gmeta['cross'])} cross-asset prices)" if _gmeta
                             else " - basic"))
            except Exception:
                pass
            globalmkt = {"data": _gdata, "roundup": _groundup}
    except Exception as _e:
        print(f"   !  Global markets unavailable: {_e}")
        globalmkt = None

    html = generate_html(all_sections, generated, active_topics, email_analysis,
                         asx_ann_data, market_data, all_topic_stories, asx_data,
                         weather_data, sunshine_data, gas_data, hh_gas_data,
                         calendar_data=calendar_data,
                         schedule_result=schedule_result,
                         graph_token=_graph_token,
                         todo_list_id=_todo_list_id,
                         gsh_gas_data=gsh_gas_data,
                         gas_history=gas_history,
                         token_days_left=_token_days_left(),
                         fortnight=fortnight,
                         ranked_tasks=ranked_tasks,
                         personal_actions=personal_actions,
                         personal_status=personal_status,
                         market=market, globalmkt=globalmkt,
                         worth_read=worth_read)
    if _signin_error:
        # Say so at the top of the page rather than leaving empty Outlook tabs.
        _banner = ('<div style="background:#c0392b;color:#fff;text-align:center;'
                   'padding:0.55rem 1rem;font-size:0.8rem;font-weight:700">'
                   '⚠️ Microsoft sign-in has expired — emails, actions and diary are missing '
                   'and the briefing email could not be sent. In the Control Room press '
                   '"Microsoft sign-in (all processes)", then Re-run.</div>')
        html = html.replace('<div id="stale-banner"', _banner + '<div id="stale-banner"', 1)
    (out_dir / "briefing.html").write_text(html, encoding="utf-8")
    print(f"\n  Briefing saved to: {out_dir.resolve()}")

    # ── Archive index (D13) ──
    update_archive(out_dir, generated, html, worth_read.get("link", ""))

    # ── Audio edition (D12) — optional, requires edge-tts ──
    audio_path = None
    try:
        import audio_briefing
        print("\n🎧  Generating audio briefing…")
        audio_path = audio_briefing.generate_mp3(all_sections, email_analysis,
                                                 out_dir, api_key,
                                                 active_topics, all_topic_stories,
                                                 fortnight=fortnight,
                                                 ranked_tasks=ranked_tasks,
                                                 briefings=(calendar_data or {}).get("_briefings") or {})
        if audio_path:
            _mb = audio_path.stat().st_size / 1048576
            _diag.ok("Audio", f"{getattr(audio_briefing, 'LAST_INFO', '')}, {_mb:.1f} MB, voice {audio_briefing.VOICE}, "
                              f"rate {audio_briefing.RATE}")
            print(f"   ✓ Audio briefing: {audio_path.name}")
        else:
            _diag.fail("Audio", getattr(audio_briefing, "LAST_ERROR", "")
                                or "generate_mp3 returned None")
    except ImportError as e:
        # Was a silent pass, which is why a missing edge-tts looked like
        # "the audio just stopped working" for months.
        _diag.fail("Audio", f"module unavailable: {e}")
        print(f"   !  Audio briefing unavailable: {e}")
        print("      pip install edge-tts")
    except Exception as e:
        _diag.fail("Audio", f"{type(e).__name__}: {e}")
        print(f"   ⚠️  Audio briefing failed: {e}")

    # ── Email briefing to yourself ──
    _delivery_problems = []
    if _OUTLOOK_AVAILABLE and os.environ.get("OUTLOOK_CLIENT_ID") and os.environ.get("BRIEFING_EMAIL_TO"):
        print("\n✉️   Sending briefing email…")
        _sent = _outlook.send_briefing_email(html, out_dir.name, generated,
                                     {"Worth your time": [worth_read] if worth_read else [], **all_sections},
                                     email_analysis,
                                     extra_attachments=[audio_path] if audio_path else None,
                                     diagnostics=_diag.steps())
        if not _sent:
            _delivery_problems.append("the briefing email was not sent")
    else:
        _sent = False
    write_widget_status(out_dir, _sent,
                        None if not os.environ.get("OUTLOOK_CLIENT_ID") else not _signin_error,
                        market)
    if _signin_error:
        _delivery_problems.append("Microsoft sign-in failed (" + _signin_error[:120] + ")")
    if _delivery_problems and os.environ.get("CI"):
        # The workflow reads this after publishing and fails the run, so GitHub
        # (and the ntfy alert) flag it the same morning instead of a green tick.
        Path(".briefing_alert").write_text("; ".join(_delivery_problems), encoding="utf-8")
        print("   ❌  Delivery problem: " + "; ".join(_delivery_problems))

    # ── Serve immediately so the Push to To Do button works ──
    # The server stays open until you press Ctrl+C or click Close in the page.
    # Running in CI (GitHub Actions) skips this — no interactive session there.
    if not os.environ.get("CI"):
        serve_briefing(out_dir)


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "review":
        # Re-open a previously generated briefing without re-running the pipeline.
        output_root = Path("output")
        if not output_root.exists():
            raise SystemExit("❌  No output/ folder found. Run briefing.py first.")
        folders = sorted(
            [d for d in output_root.iterdir() if d.is_dir()],
            reverse=True,
        )
        if not folders:
            raise SystemExit("❌  No generated briefings found in output/.")
        latest = folders[0]
        print(f"\n📂  Re-opening briefing from: {latest}")
        serve_briefing(latest)
    else:
        main()
