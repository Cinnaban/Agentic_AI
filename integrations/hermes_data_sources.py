"""Read-only, timestamped market and public-reference sources for Hermes."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from urllib.parse import quote

import requests

log = logging.getLogger(__name__)
HEADERS = {"User-Agent": "AgenticAI-Hermes/1.0 (public research client)"}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _http_json(url, params):
    response = requests.get(url, params=params, headers=HEADERS, timeout=20)
    response.raise_for_status()
    result = response.json()
    if not isinstance(result, dict):
        raise ValueError("Provider returned an unexpected response")
    if result.get("error"):
        raise RuntimeError("Provider returned an API error")
    return result


def _timestamp(value):
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(int(value), timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _quote_freshness(as_of, retrieved_at):
    if not as_of:
        return {"status": "unknown", "age_seconds": None,
                "warning": "Quote timestamp unavailable; do not describe this price as current."}
    try:
        quoted = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
        retrieved = datetime.fromisoformat(retrieved_at.replace("Z", "+00:00"))
        if quoted.tzinfo is None or retrieved.tzinfo is None:
            raise ValueError("Quote timestamps must include a timezone")
        age = (retrieved - quoted).total_seconds()
    except (TypeError, ValueError, AttributeError):
        log.warning("Market quote has an invalid timestamp")
        return {"status": "unknown", "age_seconds": None,
                "warning": "Invalid quote timestamp; do not describe this price as current."}
    if age < 0:
        return {"status": "future_timestamp", "age_seconds": age,
                "warning": "Quote timestamp is in the future; do not use it as a current price."}
    if age > 86400:
        return {"status": "older_than_24h", "age_seconds": age,
                "warning": "Quote is over 24 hours old. It may be a prior close during a weekend or holiday; disclose its date, not a live price."}
    return {"status": "recent_timestamp", "age_seconds": age,
            "warning": "A recent timestamp does not establish real-time data; disclose the source, session and delay."}


def _robinhood(symbol):
    from agentic_trader.robinhood import oauth
    from agentic_trader.robinhood.data import RobinhoodData

    if not oauth.is_configured():
        raise RuntimeError("Robinhood is not configured")

    class FreshData(RobinhoodData):
        def _call(self, tool, args, ttl):
            return self._fetch(tool, args)

    data = FreshData()
    results = {}
    errors = {}
    for label, fn in (
        ("matches", lambda: data.search(symbol, 10)),
        ("quote", lambda: data.quotes([symbol]).get(symbol)),
        ("fundamentals", lambda: data.fundamentals([symbol]).get(symbol)),
    ):
        try:
            value = fn()
            if label != "matches" and not value:
                raise RuntimeError("Provider returned no data")
            results[label] = value
        except Exception as exc:
            log.warning("Robinhood %s failed: %s", label, type(exc).__name__)
            errors[label] = f"Unavailable ({type(exc).__name__})"
    q = results.get("quote")
    if q and q.get("as_of"):
        q["as_of"] = q["as_of"].isoformat()
    results["matches"] = [
        {k: item[k] for k in ("symbol", "name", "simple_name", "type", "exchange") if k in item}
        for item in (results.get("matches") or []) if isinstance(item, dict)
    ]
    retrieved_at = _now()
    results.update({"source": "Robinhood", "retrieved_at": retrieved_at, "errors": errors,
                    "quote_freshness": _quote_freshness((q or {}).get("as_of"), retrieved_at)})
    return results


def _yahoo(symbol):
    import yfinance as yf

    info = yf.Ticker(symbol).get_info()
    if not isinstance(info, dict) or not info:
        raise RuntimeError("Yahoo Finance returned no information")
    if str(info.get("symbol") or "").upper() != symbol:
        raise RuntimeError("Yahoo Finance did not confirm the requested instrument")
    fields = (
        "symbol", "shortName", "longName", "quoteType", "exchange", "currency",
        "financialCurrency", "regularMarketPrice", "regularMarketPreviousClose",
        "marketState", "exchangeTimezoneName", "exchangeDataDelayedBy",
        "marketCap", "trailingPE", "forwardPE", "trailingEps", "totalRevenue",
        "mostRecentQuarter", "lastFiscalYearEnd",
    )
    result = {key: info[key] for key in fields if key in info}
    for key in ("mostRecentQuarter", "lastFiscalYearEnd"):
        if key in result:
            result[key] = _timestamp(result[key])
    retrieved_at = _now()
    as_of = _timestamp(info.get("regularMarketTime"))
    delay_minutes = info.get("exchangeDataDelayedBy")
    delay = "unknown; Yahoo quotes may be delayed"
    if isinstance(delay_minutes, int) and not isinstance(delay_minutes, bool) and delay_minutes >= 0:
        delay = f"Yahoo reports {delay_minutes} minutes of exchange delay; real-time delivery is not guaranteed"
    return {"source": "Yahoo Finance via yfinance", "retrieved_at": retrieved_at,
            "price_as_of": as_of, "quote_freshness": _quote_freshness(as_of, retrieved_at),
            "delay": delay, "data": result}


def _normalize_symbol(symbol):
    if not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z0-9^][A-Za-z0-9.^=-]{0,14}", symbol.strip()):
        raise ValueError("Provide one valid ticker symbol")
    return symbol.strip().upper()


def market_data(symbol):
    requested_symbol = _normalize_symbol(symbol)
    symbol = {"NDX": "^NDX"}.get(requested_symbol, requested_symbol)
    sources = {}
    for name, fn in (("robinhood", _robinhood), ("yfinance", _yahoo)):
        try:
            sources[name] = fn(symbol)
        except Exception as exc:
            log.warning("%s market data failed: %s", name, type(exc).__name__)
            sources[name] = {"error": f"Unavailable ({type(exc).__name__})", "retrieved_at": _now()}
    return {"symbol": symbol, "requested_symbol": requested_symbol, "sources": sources,
            "limitations": [
                "NDX/^NDX is the Nasdaq-100 index, not the Nasdaq Composite (^IXIC) or QQQ.",
                "Retrieval time is not quote time. Check quote_freshness and provider timestamps before using a price.",
                "This tool does not provide an options chain, contract premiums, implied volatility or Greeks.",
            ]}


def steam_games(query):
    if not isinstance(query, str) or not query.strip() or len(query) > 200:
        raise ValueError("Provide a game title of at most 200 characters")
    data = _http_json("https://store.steampowered.com/api/storesearch/",
                      {"term": query.strip(), "l": "english", "cc": "US"})
    if not isinstance(data.get("items"), list):
        raise ValueError("Steam returned an unexpected search response")
    return {"source": "Steam Store", "retrieved_at": _now(), "query": query.strip(),
            "matches": [{"app_id": item["id"], "name": item["name"]}
                        for item in data["items"][:10]
                        if isinstance(item, dict) and "id" in item and "name" in item]}


def steam_news(app_id, count=10):
    if isinstance(app_id, bool) or not isinstance(app_id, int) or app_id <= 0:
        raise ValueError("app_id must be a positive Steam app ID")
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 20:
        raise ValueError("count must be between 1 and 20")
    data = _http_json("https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/",
                      {"appid": app_id, "count": count, "maxlength": 4000})
    news = data.get("appnews")
    if not isinstance(news, dict) or news.get("appid") != app_id or not isinstance(news.get("newsitems"), list):
        raise ValueError("Steam returned an unexpected news response")
    items = sorted(news["newsitems"], key=lambda item: item.get("date") or 0, reverse=True)
    return {"source": "Steam News", "app_id": app_id, "retrieved_at": _now(),
            "content_may_be_truncated": True,
            "items": [{"title": item.get("title"), "url": item.get("url"),
                       "published_at": _timestamp(item.get("date")), "feed": item.get("feedlabel"),
                       "author": item.get("author"), "content": item.get("contents"),
                       "external": item.get("is_external_url")} for item in items]}


def wikipedia_search(query):
    if not isinstance(query, str) or not query.strip() or len(query) > 200:
        raise ValueError("Provide a search query of at most 200 characters")
    data = _http_json("https://en.wikipedia.org/w/api.php", {
        "action": "query", "generator": "search", "gsrsearch": query.strip(), "gsrlimit": 5,
        "prop": "extracts|revisions", "exintro": 1, "explaintext": 1,
        "rvprop": "timestamp", "format": "json", "formatversion": 2,
    })
    pages = data.get("query", {}).get("pages", [])
    if not isinstance(pages, list):
        raise ValueError("Wikipedia returned an unexpected response")
    pages.sort(key=lambda page: page.get("index", 0))
    return {"source": "English Wikipedia", "retrieved_at": _now(), "query": query.strip(),
            "results": [{"title": page.get("title"),
                         "url": "https://en.wikipedia.org/wiki/" + quote(page["title"].replace(" ", "_")),
                         "last_edited_at": next((r.get("timestamp") for r in page.get("revisions", [])), None),
                         "extract": page.get("extract")} for page in pages if page.get("title")]}


def _tool(name, description, properties, required):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": required},
            "annotations": {"readOnlyHint": True}}


TOOLS = [
    _tool("market_data", "Fetch uncached market data for a specific ticker using Robinhood and Yahoo Finance. NDX resolves to Nasdaq-100 (^NDX), not Nasdaq Composite or QQQ. Check quote_freshness, quote timestamps, session and delay; retrieval time is not quote time. Missing/stale data must not be presented as current. No options chain, account data or orders.", {"symbol": {"type": "string"}}, ["symbol"]),
    _tool("steam_games", "Find candidate Steam app IDs by game title; confirm the correct game before requesting news.", {"query": {"type": "string"}}, ["query"]),
    _tool("steam_news", "Get recent Steam news and patch announcements for a confirmed app ID, newest first. Feed and author identify the source; not all posts are official.", {"app_id": {"type": "integer"}, "count": {"type": "integer", "minimum": 1, "maximum": 20}}, ["app_id"]),
    _tool("wikipedia_search", "Search English Wikipedia and return relevant article introductions and last-edit timestamps. An edit date does not date every fact.", {"query": {"type": "string"}}, ["query"]),
]

_HANDLERS = {"market_data": market_data, "steam_games": steam_games,
             "steam_news": steam_news, "wikipedia_search": wikipedia_search}


def call_tool(name, arguments):
    if name not in _HANDLERS:
        raise ValueError("unknown tool: " + str(name))
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    return _HANDLERS[name](**arguments)
