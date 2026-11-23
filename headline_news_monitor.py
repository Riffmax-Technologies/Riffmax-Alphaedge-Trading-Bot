"""
headline_news_monitor.py — AlphaEdge Real-Time Geopolitical & Macro Headline Radar
==================================================================================
Zero-API-key breaking headline monitor built on verified fast RSS feeds
(FXStreet, Investing.com Commodities & Forex, MarketWatch, CNBC World,
and Google News 48h Geopolitics/Oil & Gold/Fed queries), with optional
Finnhub JSON support if FINNHUB_API_KEY is set in .env.

Mode: ALERTS & BRIEFINGS ONLY (non-blocking — does not alter live trade execution).
  - Polls verified feeds concurrently every 5 minutes with persistent disk caching.
  - Filters fluff/noise and scores geopolitical, energy, central bank, tariff,
    and market-shock headlines by severity (CRITICAL / HIGH / MEDIUM) and
    affected AlphaEdge live assets (XAUUSDm, USOILm, US30m, DE30m).
  - Sends Monday Pre-Open Weekend Risk Briefing (08:30-08:59 EAT) summarizing
    48h+ weekend geopolitical/macro risk before the 09:00 EAT session opens.
  - Sends live breaking CRITICAL/HIGH Telegram alerts Mon-Fri (08:00-23:00 EAT)
    with fuzzy deduplication, 45-min per-category cooldown, and Sat/Sun silence.
  - Powers on-demand Telegram /news and /headlines command 24/7.
"""

import concurrent.futures
import email.utils
import hashlib
import html
import json
import logging
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

logger = logging.getLogger("AlphaEdge.Headlines")

EAT_OFFSET = 3  # East Africa Time = UTC+3
POLL_INTERVAL_SECONDS = 300  # 5-minute feed cache
MANUAL_REFRESH_COOLDOWN = 60  # 1-minute cooldown for /news command
FEED_TIMEOUT_SECONDS = 6
CATEGORY_COOLDOWN_SECONDS = 2700  # 45 min between alerts in same category
MAX_DAILY_BREAKING_ALERTS = 6
MAX_ALERT_AGE_MINUTES = 90

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"

_Q_GEO_OIL = urllib.parse.quote(
    '("Strait of Hormuz" OR "Red Sea" OR "oil tanker" OR OPEC OR "crude oil" '
    'OR "Middle East" war OR airstrike OR sanctions) when:2d'
)
_Q_GOLD_MACRO = urllib.parse.quote(
    '(XAUUSD OR "gold price" OR "gold prices" OR "Federal Reserve" OR ECB '
    'OR "Dow Jones" OR DAX OR "emergency rate" OR tariffs) when:2d'
)

VERIFIED_RSS_FEEDS = [
    ("FXStreet", "https://www.fxstreet.com/rss/news"),
    ("Investing Commodities", "https://www.investing.com/rss/news_11.rss"),
    ("Investing Forex", "https://www.investing.com/rss/news_1.rss"),
    ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
    ("CNBC World", "https://www.cnbc.com/id/100727362/device/rss/rss.html"),
    ("GoogleNews Geo/Oil", f"https://news.google.com/rss/search?q={_Q_GEO_OIL}&hl=en-US&gl=US&ceid=US:en"),
    ("GoogleNews Macro/Gold", f"https://news.google.com/rss/search?q={_Q_GOLD_MACRO}&hl=en-US&gl=US&ceid=US:en"),
]

# Reject human-interest, lifestyle, entertainment, and routine fluff
_NOISE_PATTERNS = [
    r"\bswims?\b", r"\bswimming\b", r"\bmarathon\b", r"\bpodcast\b",
    r"\bquiz\b", r"\brecipe\b", r"\bmovie\b", r"\bfilm\b", r"\bcelebrity\b",
    r"\bfootball\b", r"\bsoccer\b", r"\bbasketball\b", r"\bconcert\b",
    r"\btravel tips\b", r"\bhoroscope\b", r"\bopinion:\b", r"\bwatch live:\b",
    r"\bbest credit cards?\b", r"\bmortgage rates today\b", r"\bstudent loan\b",
]
_NOISE_RE = re.compile("|".join(_NOISE_PATTERNS), re.IGNORECASE)

_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "into", "over", "after",
    "amid", "says", "said", "will", "are", "was", "were", "has", "have", "had",
    "its", "not", "but", "about", "more", "than", "new", "near", "could", "may",
    "might", "would", "reuters", "bloomberg", "cnbc", "marketwatch", "fxstreet",
    "investing", "guardian", "times", "post", "journal", "news", "report", "reports",
})

# Category keyword rules
_CONFLICT_TRIGGERS = [
    "strait of hormuz", "hormuz", "blockade", "shipping halt", "tanker attack",
    "tanker seized", "oil tanker", "airstrike", "air strike", "missile", "drone attack",
    "retaliation", "retaliatory", "war escalat", "military strike", "invasion",
    "bombing", "explosion", "ceasefire", "embargo", "opec+ cut", "opec cut",
    "surprise cut", "production cut", "supply shock", "pipeline attack", "red sea",
    "houthi", "attacked", "strikes", "war", "conflict",
]
_ENERGY_GEO_ANCHORS = [
    "hormuz", "iran", "israel", "middle east", "opec", "crude", "brent", "wti",
    "oil", "energy", "red sea", "suez", "gulf", "russia", "ukraine", "yemen",
    "saudi", "gold", "xau", "tanker", "shipping",
]

_CENTRAL_BANK_TRIGGERS = [
    "emergency rate", "surprise hike", "surprise cut", "intermeeting", "rate decision",
    "fomc", "federal reserve", "fed chair", "powell", "ecb", "lagarde", "cpi",
    "inflation surge", "stagflation", "recession", "bank run", "bank collapse",
    "liquidity crisis", "credit crunch", "debt ceiling", "sovereign default",
    "yield spike", "treasury", "quantitative tightening", "quantitative easing",
]

_TARIFF_TRIGGERS = [
    "tariff", "tariffs", "trade war", "retaliatory duty", "export ban",
    "import duty", "sanctions", "trade embargo", "trade deal collapse",
]

_MARKET_SHOCK_TRIGGERS = [
    "oil surges", "oil spikes", "oil plunges", "oil crashes", "crude surges",
    "crude plunges", "crude crashes", "gold surges", "gold spikes", "gold plunges",
    "gold crashes", "gold tumbles", "dow plunges", "dow tumbles", "dow crashes",
    "dax plunges", "dax tumbles", "market crash", "flash crash", "circuit breaker",
    "global selloff", "global sell-off", "panic selling", "safe haven", "safe-haven",
    "liquidation", "black monday", "stocks plunge", "stocks tumble", "futures plunge",
]

_CRITICAL_BOOSTERS = [
    "breaking", "urgent", "emergency", "strait of hormuz", "closure", "closed",
    "blockade", "tanker", "airstrike", "missile", "invasion", "circuit breaker",
    "flash crash", "bank collapse", "surprise hike", "surprise cut", "opec",
    "plunges", "crashes", "surges", "soars", "tumbles", "liquidation",
]


def _eat_str(dt_utc: datetime) -> str:
    eat = dt_utc + timedelta(hours=EAT_OFFSET)
    return eat.strftime("%a %H:%M EAT")


def _clean_title(raw_title: str) -> str:
    text = html.unescape(raw_title or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _title_tokens(title: str) -> set:
    # Strip trailing source suffix like " - Reuters" or " | CNBC"
    base = re.split(r"\s[-|–—]\s", title)[0]
    words = re.findall(r"[a-z0-9]{3,}", base.lower())
    return {w for w in words if w not in _STOPWORDS}


def _jaccard_similarity(tokens_a: set, tokens_b: set) -> float:
    if not tokens_a or not tokens_b:
        return 0.0
    inter = len(tokens_a & tokens_b)
    union = len(tokens_a | tokens_b)
    return (inter / union) if union > 0 else 0.0


def _parse_pub_date(date_str: str, fallback_utc: datetime) -> datetime:
    if not date_str:
        return fallback_utc
    try:
        dt = email.utils.parsedate_to_datetime(date_str.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(date_str.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return fallback_utc


def classify_headline(title: str, source: str = "") -> dict | None:
    """
    Classify a raw headline into category, severity (CRITICAL / HIGH / MEDIUM),
    numeric score, and impacted AlphaEdge live assets.
    Returns None if headline is noise/irrelevant.
    """
    clean = _clean_title(title)
    if len(clean) < 15:
        return None
    if _NOISE_RE.search(clean):
        return None

    low = clean.lower()

    # Category detection
    conflict_hits = [k for k in _CONFLICT_TRIGGERS if k in low]
    anchor_hits = [k for k in _ENERGY_GEO_ANCHORS if k in low]
    cb_hits = [k for k in _CENTRAL_BANK_TRIGGERS if k in low]
    tariff_hits = [k for k in _TARIFF_TRIGGERS if k in low]
    shock_hits = [k for k in _MARKET_SHOCK_TRIGGERS if k in low]
    boost_hits = [k for k in _CRITICAL_BOOSTERS if k in low]

    score = 0
    category = None

    # 1. War / Geopolitics / Strait of Hormuz / Energy Shock (must pair conflict + market/geo anchor)
    if conflict_hits and anchor_hits:
        category = "WAR_ENERGY"
        score = 2 + min(2, len(conflict_hits)) + (1 if len(anchor_hits) >= 2 else 0)
        if "hormuz" in low or "tanker" in low or "opec" in low:
            score += 1
    # 2. Explicit Market Crash / Surge / Safe-Haven Liquidation
    elif shock_hits:
        category = "MARKET_SHOCK"
        score = 3 + min(2, len(shock_hits) - 1)
    # 3. Tariff / Trade War / Sanctions Shock
    elif tariff_hits and (any(w in low for w in ("us", "u.s.", "china", "eu", "europe", "oil", "gold", "stocks", "dow", "dax", "iran", "russia", "trump", "market")) or boost_hits):
        category = "TARIFF_TRADE"
        score = 2 + min(2, len(tariff_hits))
    # 4. Central Bank / Macro Shock
    elif cb_hits:
        category = "CENTRAL_BANK_MACRO"
        score = 2 + min(2, len(cb_hits) - 1)
        if any(k in low for k in ("emergency", "surprise", "bank collapse", "bank run", "liquidity crisis", "default", "recession")):
            score += 2
    else:
        return None

    if boost_hits:
        score += 1

    if score >= 5:
        severity = "CRITICAL"
    elif score >= 3:
        severity = "HIGH"
    elif score >= 2:
        severity = "MEDIUM"
    else:
        return None

    # Map impacted AlphaEdge live assets
    assets = []
    if category == "WAR_ENERGY" or any(k in low for k in ("oil", "crude", "brent", "wti", "opec", "hormuz", "tanker", "energy", "pipeline")):
        assets.append("USOILm")
    if category in ("WAR_ENERGY", "CENTRAL_BANK_MACRO") or any(k in low for k in ("gold", "xau", "safe haven", "safe-haven", "fed", "fomc", "powell", "inflation", "cpi", "war", "hormuz", "iran", "dollar", "usd")):
        assets.append("XAUUSDm")
    if any(k in low for k in ("dow", "us30", "wall street", "s&p", "stocks", "fed", "fomc", "powell", "tariff", "recession", "bank", "crash", "selloff", "sell-off", "futures")):
        assets.append("US30m")
    if any(k in low for k in ("dax", "de30", "germany", "german", "euro", "ecb", "lagarde", "europe", "eu ", "tariff", "global selloff", "global sell-off", "crash")):
        assets.append("DE30m")

    if not assets:
        if category == "TARIFF_TRADE":
            assets = ["US30m", "DE30m", "XAUUSDm"]
        elif category == "MARKET_SHOCK":
            assets = ["XAUUSDm", "USOILm", "US30m", "DE30m"]
        else:
            assets = ["XAUUSDm", "US30m"]

    # Preserve canonical order
    order = ["XAUUSDm", "USOILm", "US30m", "DE30m"]
    assets = [a for a in order if a in assets]

    hid = hashlib.sha1(f"{clean.lower()[:120]}".encode("utf-8")).hexdigest()[:16]
    return {
        "id": hid,
        "title": clean,
        "source": source,
        "category": category,
        "severity": severity,
        "score": int(score),
        "assets": assets,
    }


class HeadlineNewsMonitor:
    """
    Non-blocking real-time geopolitical & macro headline monitor for AlphaEdge.
    Sends breaking CRITICAL/HIGH alerts and Monday Pre-Open Weekend Risk Briefings
    to owner Telegram DM, and serves on-demand /news reports.
    """

    def __init__(self, cache_file: str | None = None):
        base_dir = os.path.dirname(os.path.abspath(__file__))
        self.cache_file = cache_file or os.path.join(base_dir, "headline_news_cache.json")
        self.headlines: list[dict] = []
        self.seen_ids: set[str] = set()
        self.alerted_titles: list[dict] = []  # [{"tokens": [...], "ts": float, "category": str}]
        self.last_category_alert_ts: dict[str, float] = {}
        self.daily_alert_date: str = ""
        self.daily_alert_count: int = 0
        self.last_monday_briefing_date: str = ""
        self.last_sync_utc: datetime | None = None
        self._seeded: bool = False
        self._load_state()

    # ── Persistence ──────────────────────────────────────────────────────────
    def _load_state(self):
        if not os.path.exists(self.cache_file):
            return
        try:
            with open(self.cache_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.seen_ids = set(data.get("seen_ids", [])[-500:])
            self.alerted_titles = data.get("alerted_titles", [])[-100:]
            self.last_category_alert_ts = data.get("last_category_alert_ts", {})
            self.daily_alert_date = data.get("daily_alert_date", "")
            self.daily_alert_count = int(data.get("daily_alert_count", 0))
            self.last_monday_briefing_date = data.get("last_monday_briefing_date", "")
            self.headlines = data.get("headlines", [])[-150:]
            self._seeded = bool(self.seen_ids)
        except Exception as exc:
            logger.debug(f"[Headlines] State load skipped: {exc}")

    def _save_state(self):
        try:
            payload = {
                "seen_ids": list(self.seen_ids)[-500:],
                "alerted_titles": self.alerted_titles[-100:],
                "last_category_alert_ts": self.last_category_alert_ts,
                "daily_alert_date": self.daily_alert_date,
                "daily_alert_count": self.daily_alert_count,
                "last_monday_briefing_date": self.last_monday_briefing_date,
                "headlines": self.headlines[-150:],
                "updated_utc": datetime.now(timezone.utc).isoformat(),
            }
            with open(self.cache_file, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
        except Exception as exc:
            logger.debug(f"[Headlines] State save skipped: {exc}")

    # ── Feed Fetching ────────────────────────────────────────────────────────
    def _fetch_single_rss(self, source_name: str, url: str) -> list[dict]:
        now_utc = datetime.now(timezone.utc)
        out = []
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=FEED_TIMEOUT_SECONDS) as resp:
                raw = resp.read()
            root = ET.fromstring(raw)
            for item in root.findall(".//item")[:40]:
                title = item.findtext("title") or ""
                link = (item.findtext("link") or "").strip()
                pub_raw = item.findtext("pubDate") or item.findtext("{http://purl.org/dc/elements/1.1/}date") or ""
                dt_utc = _parse_pub_date(pub_raw, now_utc)
                # Ignore headlines older than 72 hours
                if (now_utc - dt_utc).total_seconds() > 72 * 3600:
                    continue
                classified = classify_headline(title, source=source_name)
                if classified is None:
                    continue
                classified["link"] = link
                classified["timestamp"] = dt_utc.timestamp()
                classified["pub_utc"] = dt_utc.isoformat()
                out.append(classified)
        except Exception as exc:
            logger.debug(f"[Headlines] Feed {source_name} skipped: {exc}")
        return out

    def _fetch_optional_finnhub(self) -> list[dict]:
        api_key = os.getenv("FINNHUB_API_KEY", "").strip()
        if not api_key:
            return []
        now_utc = datetime.now(timezone.utc)
        out = []
        try:
            url = f"https://finnhub.io/api/v1/news?category=general&token={urllib.parse.quote(api_key)}"
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=FEED_TIMEOUT_SECONDS) as resp:
                items = json.loads(resp.read().decode("utf-8", errors="ignore"))
            for item in (items or [])[:40]:
                ts = float(item.get("datetime", 0) or 0)
                if ts <= 0:
                    continue
                dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc)
                if (now_utc - dt_utc).total_seconds() > 72 * 3600:
                    continue
                classified = classify_headline(item.get("headline", ""), source=f"Finnhub/{item.get('source', 'Wire')}")
                if classified is None:
                    continue
                classified["link"] = item.get("url", "")
                classified["timestamp"] = dt_utc.timestamp()
                classified["pub_utc"] = dt_utc.isoformat()
                out.append(classified)
        except Exception as exc:
            logger.debug(f"[Headlines] Optional Finnhub skipped: {exc}")
        return out

    def sync_headlines(self, force: bool = False, min_interval: int = POLL_INTERVAL_SECONDS) -> list[dict]:
        """Fetch and merge verified RSS feeds concurrently with strict cache interval."""
        now_utc = datetime.now(timezone.utc)
        if not force and self.last_sync_utc is not None:
            if (now_utc - self.last_sync_utc).total_seconds() < min_interval:
                return self.headlines

        raw_items: list[dict] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(VERIFIED_RSS_FEEDS) + 1) as pool:
            futs = [pool.submit(self._fetch_single_rss, name, url) for name, url in VERIFIED_RSS_FEEDS]
            futs.append(pool.submit(self._fetch_optional_finnhub))
            for fut in concurrent.futures.as_completed(futs):
                try:
                    raw_items.extend(fut.result() or [])
                except Exception:
                    continue

        # Sort newest & highest severity first, then fuzzy-deduplicate
        raw_items.sort(key=lambda x: (x.get("timestamp", 0.0), x.get("score", 0)), reverse=True)
        merged: list[dict] = []
        seen_tokens: list[set] = []
        seen_local_ids: set[str] = set()

        for item in raw_items:
            if item["id"] in seen_local_ids:
                continue
            toks = _title_tokens(item["title"])
            if any(_jaccard_similarity(toks, prev) >= 0.50 for prev in seen_tokens):
                continue
            seen_local_ids.add(item["id"])
            seen_tokens.append(toks)
            merged.append(item)

        if merged:
            self.headlines = merged[:150]
        self.last_sync_utc = now_utc
        self._save_state()
        return self.headlines

    # ── Risk Assessment & Formatting ─────────────────────────────────────────
    def compute_risk_summary(self, hours: int = 48, now_utc: datetime | None = None) -> dict:
        """Compute aggregate geopolitical/macro risk level over the last `hours`."""
        now_utc = now_utc or datetime.now(timezone.utc)
        cutoff = now_utc.timestamp() - (hours * 3600)
        recent = [h for h in self.headlines if float(h.get("timestamp", 0)) >= cutoff]
        recent.sort(key=lambda x: (x.get("score", 0), x.get("timestamp", 0.0)), reverse=True)

        crit_cnt = sum(1 for h in recent if h.get("severity") == "CRITICAL")
        high_cnt = sum(1 for h in recent if h.get("severity") == "HIGH")

        if crit_cnt >= 2 or (crit_cnt >= 1 and high_cnt >= 3):
            level = "HIGH"
            badge = "🔴 HIGH RISK"
            advice = "Major geopolitical/macro headline shock active. Watch Monday/session opens closely; use /stop_scanner if spreads or whipsaws widen."
        elif crit_cnt >= 1 or high_cnt >= 2:
            level = "ELEVATED"
            badge = "🟡 ELEVATED RISK"
            advice = "Active macro/geopolitical headlines in play. Monitor USOILm & XAUUSDm for headline-driven spikes."
        else:
            level = "LOW"
            badge = "🟢 NORMAL"
            advice = "No major unscheduled geopolitical or macro shock detected."

        return {
            "level": level,
            "badge": badge,
            "advice": advice,
            "critical_count": crit_cnt,
            "high_count": high_cnt,
            "total_count": len(recent),
            "top_headlines": recent[:6],
        }

    def _is_similar_to_recent_alert(self, title: str, now_ts: float) -> bool:
        toks = _title_tokens(title)
        # Keep only alerts from the last 12 hours
        self.alerted_titles = [
            entry for entry in self.alerted_titles
            if (now_ts - float(entry.get("ts", 0))) <= 12 * 3600
        ]
        for entry in self.alerted_titles:
            prev_toks = set(entry.get("tokens", []))
            if _jaccard_similarity(toks, prev_toks) >= 0.45:
                return True
        return False

    # ── Telegram Delivery ────────────────────────────────────────────────────
    def _telegram(self, message: str, allow_on_weekend: bool = False):
        if not allow_on_weekend:
            try:
                from pure_price_action import is_weekend_quiet
                if is_weekend_quiet():
                    return
            except Exception:
                pass
        token = os.getenv("TELEGRAM_TOKEN", "")
        chat_id = os.getenv("TELEGRAM_CHAT_ID", "915238743")
        if not token or not chat_id:
            return
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=10):
                pass
        except Exception:
            try:
                payload.pop("parse_mode", None)
                data = json.dumps(payload).encode("utf-8")
                req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=10):
                    pass
            except Exception as exc2:
                logger.debug(f"[Headlines] Telegram send failed: {exc2}")

    # ── Scheduled Checks (Called every bot cycle) ────────────────────────────
    def check_monday_preopen_briefing(self, now_utc: datetime | None = None) -> bool:
        """
        Monday 08:30-08:59 EAT (05:30-05:59 UTC): sends a single Weekend
        Geopolitical & Macro Risk Briefing scanning the last 56 hours BEFORE
        the 09:00 EAT Monday trading window opens.
        """
        now_utc = now_utc or datetime.now(timezone.utc)
        now_eat = now_utc + timedelta(hours=EAT_OFFSET)

        if now_eat.weekday() != 0:  # Monday only
            return False
        if not (now_eat.hour == 8 and 30 <= now_eat.minute <= 59):
            return False

        today_str = now_eat.strftime("%Y-%m-%d")
        if self.last_monday_briefing_date == today_str:
            return False

        self.sync_headlines(force=True)
        summary = self.compute_risk_summary(hours=56, now_utc=now_utc)
        top = summary["top_headlines"][:5]

        lines = []
        for item in top:
            sev_icon = "🔴" if item["severity"] == "CRITICAL" else ("🟠" if item["severity"] == "HIGH" else "🟡")
            dt_item = datetime.fromtimestamp(float(item["timestamp"]), tz=timezone.utc)
            assets_str = ", ".join(item.get("assets", []))
            safe_title = html.escape(item["title"])
            safe_src = html.escape(item.get("source", "Wire"))
            lines.append(
                f"{sev_icon} <b>[{item['category']}]</b> {safe_title}\n"
                f"   <i>{safe_src} · {_eat_str(dt_item)} · Watch: {assets_str}</i>"
            )

        body = "\n\n".join(lines) if lines else "✅ No major weekend war, oil, or macro shock headlines detected."

        msg = (
            "<b>🌍 AlphaEdge Monday Pre-Open Risk Brief (08:30 EAT)</b>\n"
            f"<b>Weekend Headline Risk:</b> {summary['badge']} "
            f"(Critical: {summary['critical_count']} | High: {summary['high_count']})\n\n"
            f"{body}\n\n"
            f"<b>Guidance:</b> {html.escape(summary['advice'])}\n"
            "🛡️ <i>Mode: Alerts Only (non-blocking). Send /stop_scanner if you want to skip Monday open.</i>"
        )
        self._telegram(msg, allow_on_weekend=False)
        self.last_monday_briefing_date = today_str
        self._save_state()
        logger.info(f"[Headlines] Monday Pre-Open Risk Briefing sent ({summary['level']}).")
        return True

    def check_and_send_breaking_alerts(self, now_utc: datetime | None = None) -> int:
        """
        Poll verified RSS feeds (5-min cache) and alert owner DM on brand-new
        CRITICAL/HIGH geopolitical or macro headlines Mon-Fri (08:00-23:00 EAT).
        Strictly non-blocking (never pauses trades on its own).
        """
        now_utc = now_utc or datetime.now(timezone.utc)
        try:
            from pure_price_action import is_weekend_quiet
            if is_weekend_quiet(now_utc):
                return 0
        except Exception:
            pass

        now_eat = now_utc + timedelta(hours=EAT_OFFSET)
        if now_eat.weekday() in (5, 6) or now_eat.hour < 8 or now_eat.hour >= 23:
            return 0

        self.sync_headlines(force=False)
        if not self.headlines:
            return 0

        now_ts = now_utc.timestamp()
        today_str = now_eat.strftime("%Y-%m-%d")
        if self.daily_alert_date != today_str:
            self.daily_alert_date = today_str
            self.daily_alert_count = 0

        # First-ever run: seed existing headlines so startup never spams old news
        if not self._seeded:
            for item in self.headlines:
                self.seen_ids.add(item["id"])
            self._seeded = True
            self._save_state()
            logger.info(f"[Headlines] Seeded {len(self.headlines)} baseline headlines (zero startup spam).")
            return 0

        sent_count = 0
        for item in self.headlines:
            hid = item["id"]
            if hid in self.seen_ids:
                continue
            self.seen_ids.add(hid)

            sev = item.get("severity", "MEDIUM")
            if sev not in ("CRITICAL", "HIGH"):
                continue

            age_min = (now_ts - float(item.get("timestamp", now_ts))) / 60.0
            if age_min > MAX_ALERT_AGE_MINUTES or age_min < -15:
                continue

            if self.daily_alert_count >= MAX_DAILY_BREAKING_ALERTS:
                continue

            cat = item.get("category", "MACRO")
            last_cat_ts = float(self.last_category_alert_ts.get(cat, 0.0))
            if (now_ts - last_cat_ts) < CATEGORY_COOLDOWN_SECONDS and sev != "CRITICAL":
                continue
            if (now_ts - last_cat_ts) < 900 and sev == "CRITICAL":
                continue

            if self._is_similar_to_recent_alert(item["title"], now_ts):
                continue

            sev_header = "🚨 <b>BREAKING CRITICAL HEADLINE</b>" if sev == "CRITICAL" else "⚠️ <b>HIGH-IMPACT MARKET HEADLINE</b>"
            dt_item = datetime.fromtimestamp(float(item["timestamp"]), tz=timezone.utc)
            assets_str = ", ".join(item.get("assets", []))
            safe_title = html.escape(item["title"])
            safe_src = html.escape(item.get("source", "Wire"))

            msg = (
                f"{sev_header}\n\n"
                f"<b>{safe_title}</b>\n\n"
                f"• <b>Category:</b> {cat}\n"
                f"• <b>Watch Assets:</b> {assets_str}\n"
                f"• <b>Source:</b> {safe_src} ({_eat_str(dt_item)})\n\n"
                "🛡️ <i>Alert-only mode (bot continues normally). Tap /stop_scanner to pause entries if volatility spikes.</i>"
            )
            self._telegram(msg, allow_on_weekend=False)
            self.last_category_alert_ts[cat] = now_ts
            self.alerted_titles.append({
                "tokens": list(_title_tokens(item["title"])),
                "ts": now_ts,
                "category": cat,
            })
            self.daily_alert_count += 1
            sent_count += 1
            logger.info(f"[Headlines] Breaking {sev} alert sent ({cat}): {item['title'][:80]}")

        self._save_state()
        return sent_count

    def generate_news_report(self, calendar_events: list[dict] | None = None) -> str:
        """Build an instant on-demand Telegram report for the /news command (works 24/7)."""
        now_utc = datetime.now(timezone.utc)
        self.sync_headlines(force=False, min_interval=MANUAL_REFRESH_COOLDOWN)
        summary = self.compute_risk_summary(hours=48, now_utc=now_utc)
        top = summary["top_headlines"][:6]

        headline_lines = []
        for item in top:
            sev_icon = "🔴" if item["severity"] == "CRITICAL" else ("🟠" if item["severity"] == "HIGH" else "🟡")
            dt_item = datetime.fromtimestamp(float(item["timestamp"]), tz=timezone.utc)
            age_h = max(0.0, (now_utc - dt_item).total_seconds() / 3600.0)
            age_str = f"{int(age_h * 60)}m ago" if age_h < 1.0 else f"{age_h:.1f}h ago"
            assets_str = ", ".join(item.get("assets", []))
            safe_title = html.escape(item["title"])
            safe_src = html.escape(item.get("source", "Wire"))
            headline_lines.append(
                f"{sev_icon} <b>[{item['category']}]</b> {safe_title}\n"
                f"   <i>{safe_src} · {age_str} · {assets_str}</i>"
            )

        body = "\n\n".join(headline_lines) if headline_lines else "✅ No high-impact geopolitical or macro headlines in the last 48h."

        cal_section = ""
        if calendar_events is not None:
            today_start = datetime(now_utc.year, now_utc.month, now_utc.day, tzinfo=timezone.utc)
            today_end = today_start + timedelta(days=1)
            todays = [ev for ev in calendar_events if today_start <= ev["dt_utc"] < today_end]
            if todays:
                cal_lines = []
                for ev in sorted(todays, key=lambda x: x["timestamp"]):
                    flag = "🇺🇸" if ev["country"] == "USD" else "🇪🇺"
                    eat_t = (ev["dt_utc"] + timedelta(hours=EAT_OFFSET)).strftime("%H:%M EAT")
                    cal_lines.append(f"  {flag} <b>{eat_t}</b> — {html.escape(ev['title'])}")
                cal_section = "\n\n<b>📅 Today's High-Impact Calendar:</b>\n" + "\n".join(cal_lines)
            else:
                cal_section = "\n\n<b>📅 Today's High-Impact Calendar:</b> None scheduled."

        return (
            "<b>🌍 AlphaEdge Live Headline & Risk Radar (48h)</b>\n"
            f"<b>Risk Regime:</b> {summary['badge']} "
            f"(Critical: {summary['critical_count']} | High: {summary['high_count']})\n\n"
            f"{body}"
            f"{cal_section}\n\n"
            "<i>Mode: Alerts & Briefings Only (non-blocking) · Sources: FXStreet, Investing, CNBC, MarketWatch, Google News</i>"
        )


_GLOBAL_MONITOR: HeadlineNewsMonitor | None = None


def get_headline_monitor() -> HeadlineNewsMonitor:
    global _GLOBAL_MONITOR
    if _GLOBAL_MONITOR is None:
        _GLOBAL_MONITOR = HeadlineNewsMonitor()
    return _GLOBAL_MONITOR
