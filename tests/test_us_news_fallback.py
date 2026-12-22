"""US news fallback, freshness, attribution, and prompt integration."""

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import patch

import requests

from src.config import Config
from src.market_analyzer import MarketAnalyzer, MarketOverview
from src.services.us_news import fetch_us_news


def _article(title, age=0):
    return {"content": {
        "title": title,
        "summary": "Reported quarterly results.",
        "provider": {"displayName": "Example Wire"},
        "canonicalUrl": {"url": f"https://example.org/{age}"},
        "pubDate": (datetime.now(timezone.utc) - timedelta(days=age)).isoformat(),
    }}


def test_yahoo_filters_and_preserves_metadata():
    with patch("yfinance.Ticker") as ticker, patch("src.services.us_news.requests.get") as get:
        ticker.return_value.get_news.return_value = [
            {}, None, _article("Ant colonies expand"), _article("Anthropic results", 5),
            _article("Anthropic future", -1), _article("Anthropic results"), _article("Anthropic results"),
            _article("Anthropic CEO speaks", 1),
        ]
        response = fetch_us_news(3, "ANT", "Anthropic, PBC")
        get.assert_not_called()
    assert [item.title for item in response.results] == ["Anthropic results", "Anthropic CEO speaks"]
    assert response.results[0].source == "Example Wire"
    assert response.results[0].retrieved_at


def test_rss_only_after_empty_yahoo_and_correct_alias():
    stamp = format_datetime(datetime.now(timezone.utc))
    rss = f"""<rss><channel>
      <item><title>SpaceX launch - Example</title><link>https://news.google.com/articles/1</link>
      <source>Example</source><pubDate>{stamp}</pubDate></item>
      <item><title>SpaceX old</title><link>https://news.google.com/articles/2</link></item>
      <item><title>Other news</title><link>https://news.google.com/articles/3</link><pubDate>{stamp}</pubDate></item>
    </channel></rss>"""
    with patch("yfinance.Ticker") as ticker, patch("src.services.us_news.requests.get") as get:
        ticker.return_value.get_news.return_value = [_article("Unrelated")]
        get.return_value.content = rss.encode()
        response = fetch_us_news(3, "SPCX", "Space Exploration Technologies")
        assert '"SpaceX"' in get.call_args.kwargs["params"]["q"]
        assert get.call_args.kwargs["timeout"]
    assert [item.title for item in response.results] == ["SpaceX launch"]
    assert response.results[0].snippet.startswith("Headline only")


def test_provider_failures_do_not_invent_evidence():
    with patch("yfinance.Ticker", side_effect=RuntimeError), \
            patch("src.services.us_news.requests.get", side_effect=requests.Timeout):
        result = fetch_us_news(3, "AAPL")
    assert not result.success and not result.results


def test_market_only_without_general_search():
    config = Config(enable_us_news_fallback=True)
    with patch("src.market_analyzer.DataFetcherManager"), patch("yfinance.Ticker") as ticker:
        ticker.return_value.get_news.return_value = [_article("Wall Street closes higher"), _article("Other")]
        analyzer = MarketAnalyzer(config=config, region="us")
        news = analyzer.search_market_news()
        ticker.assert_called_once_with("^GSPC")
        assert len(news) == 1
        prompt = analyzer._build_review_prompt(MarketOverview(date="2026-01-01"), news)
        assert "Wall Street closes higher" in prompt and "Example Wire" in prompt


def test_opt_out_and_non_us_market_do_not_request_feeds():
    with patch("src.market_analyzer.DataFetcherManager"), patch("yfinance.Ticker") as ticker:
        for enabled, region in [(False, "us"), (True, "cn")]:
            config = SimpleNamespace(enable_us_news_fallback=enabled)
            assert MarketAnalyzer(config=config, region=region).search_market_news() == []
        ticker.assert_not_called()


def test_existing_market_news_keeps_priority():
    config = Config(enable_us_news_fallback=True)
    service = SimpleNamespace(
        is_available=True, search_stock_news=lambda **kwargs: SimpleNamespace(results=["existing"])
    )
    with patch("src.market_analyzer.DataFetcherManager"), patch("yfinance.Ticker") as ticker:
        analyzer = MarketAnalyzer(search_service=service, config=config, region="us")
        assert analyzer.search_market_news()[0] == "existing"
        ticker.assert_not_called()
