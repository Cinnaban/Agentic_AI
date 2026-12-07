import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
from integrations import hermes_data_sources as sources


def test_robinhood_uses_uncached_market_data(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "Agentic_Trader"))
    from agentic_trader.robinhood import data, oauth

    calls = []
    monkeypatch.setattr(oauth, "is_configured", lambda: True)
    monkeypatch.setattr(data, "_storage", lambda: pytest.fail("stale cache must not be used"))

    def fetch(self, tool, args):
        calls.append(tool)
        if tool == "search":
            return {"results": [{"symbol": "ABC", "name": "Example"}]}
        if tool == "get_equity_quotes":
            return {"results": [{"quote": {"symbol": "ABC", "last_trade_price": "10",
                    "venue_last_trade_time": "2026-12-01T10:00:00Z"}}]}
        return {"results": [{"symbol": "ABC", "market_cap": "100"}]}

    monkeypatch.setattr(data.RobinhoodData, "_fetch", fetch)
    result = sources._robinhood("ABC")
    assert calls == ["search", "get_equity_quotes", "get_equity_fundamentals"]
    assert result["quote"]["as_of"] == "2026-12-01T10:00:00+00:00"
    assert result["matches"][0]["name"] == "Example"
    assert result["errors"] == {}


def test_market_data_reports_each_failure_and_rejects_bad_symbols(monkeypatch):
    def failed(_symbol):
        raise RuntimeError("unavailable")

    monkeypatch.setattr(sources, "_robinhood", failed)
    monkeypatch.setattr(sources, "_yahoo", lambda symbol: {"data": {"symbol": symbol}, "price_as_of": None})
    result = sources.market_data("abc")
    assert "error" in result["sources"]["robinhood"]
    assert result["sources"]["yfinance"]["price_as_of"] is None
    with pytest.raises(ValueError):
        sources.market_data("ABC; invalid")


def test_steam_news_newest_first_and_source_metadata(monkeypatch):
    monkeypatch.setattr(sources, "_http_json", lambda url, params: {"appnews": {
        "appid": 42, "newsitems": [
            {"title": "older", "date": 10, "feedlabel": "Community"},
            {"title": "newer", "date": 20, "feedlabel": "Publisher", "contents": "patch"},
        ]}})
    result = sources.steam_news(42)
    assert [item["title"] for item in result["items"]] == ["newer", "older"]
    assert result["items"][0]["feed"] == "Publisher"
    assert result["items"][0]["published_at"] == "1970-01-01T00:00:20+00:00"
    assert result["content_may_be_truncated"] is True
    with pytest.raises(ValueError):
        sources.steam_news(True)


def test_wikipedia_preserves_search_relevance_and_edit_dates(monkeypatch):
    monkeypatch.setattr(sources, "_http_json", lambda url, params: {"query": {"pages": [
        {"index": 2, "title": "Second", "revisions": [{"timestamp": "2026-01-01T00:00:00Z"}]},
        {"index": 1, "title": "First page", "extract": "Text"},
    ]}})
    result = sources.wikipedia_search("topic")
    assert [page["title"] for page in result["results"]] == ["First page", "Second"]
    assert result["results"][0]["last_edited_at"] is None
    assert result["results"][0]["url"] == "https://en.wikipedia.org/wiki/First_page"
    assert result["results"][1]["last_edited_at"] == "2026-01-01T00:00:00Z"


def test_sources_mcp_exposes_no_account_or_order_tools():
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "paper_trader_status", "arguments": {}}},
    ]
    process = subprocess.run(
        [sys.executable, str(ROOT / "integrations" / "hermes_mcp_server.py"), "--sources"],
        input="".join(json.dumps(message) + "\n" for message in messages),
        capture_output=True, text=True, timeout=20, check=True,
    )
    replies = [json.loads(line) for line in process.stdout.splitlines()]
    names = {tool["name"] for tool in replies[0]["result"]["tools"]}
    assert names == {"market_data", "steam_games", "steam_news", "wikipedia_search"}
    assert replies[1]["result"]["isError"] is True


def test_review_mcp_exposes_only_financial_review():
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
         "params": {"name": "paper_trader_status", "arguments": {}}},
    ]
    process = subprocess.run(
        [sys.executable, str(ROOT / "integrations" / "hermes_mcp_server.py"), "--review"],
        input="".join(json.dumps(message) + "\n" for message in messages),
        capture_output=True, text=True, timeout=20, check=True,
    )
    replies = [json.loads(line) for line in process.stdout.splitlines()]
    assert [tool["name"] for tool in replies[0]["result"]["tools"]] == ["financial_research_review"]
    assert replies[1]["result"]["isError"] is True
