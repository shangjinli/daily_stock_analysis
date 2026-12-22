"""Recent US ticker and broad-market news for the standard report pipeline."""

import logging
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests
from lxml import etree

from src.core.stock_execution_context import raise_if_stock_cancelled
from src.data.stock_mapping import STOCK_ENGLISH_NAME_MAP
from src.search_service import SearchResponse, SearchResult, SearchService

logger = logging.getLogger(__name__)

_MARKET_TERMS = ("S&P 500", "Nasdaq", "Dow Jones", "Wall Street", "Federal Reserve", "US stocks")
_HEADLINE_ONLY = "Headline only. No article text available."


def _clean(value, limit):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _yahoo_articles(symbol):
    import yfinance as yf

    for row in yf.Ticker(symbol).get_news(count=20) or []:
        content = row.get("content") if isinstance(row, dict) else None
        if not isinstance(content, dict):
            continue
        provider = content.get("provider")
        link = content.get("canonicalUrl") or content.get("clickThroughUrl")
        if not isinstance(link, dict):
            continue
        yield SearchResult(
            title=_clean(content.get("title"), 280),
            snippet=_clean(content.get("summary") or content.get("description"), 500) or _HEADLINE_ONLY,
            source=(_clean(provider.get("displayName"), 80) if isinstance(provider, dict) else "") or "Yahoo Finance",
            url=_clean(link.get("url"), 2048),
            published_date=_clean(content.get("pubDate"), 48),
        )


def _google_headlines(query, days):
    response = requests.get(
        "https://news.google.com/rss/search",
        params={"q": f"{query} when:{days}d", "hl": "en-US", "gl": "US", "ceid": "US:en"},
        timeout=(3, 6),
    )
    response.raise_for_status()
    root = etree.fromstring(response.content, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    for item in root.findall("channel/item"):
        source = _clean(item.findtext("source"), 80) or "Google News"
        try:
            published = parsedate_to_datetime(item.findtext("pubDate") or "")
        except (TypeError, ValueError, OverflowError):
            continue
        yield SearchResult(
            title=_clean(item.findtext("title"), 280).removesuffix(f" - {source}"),
            snippet=_HEADLINE_ONLY,
            source=source,
            url=_clean(item.findtext("link"), 2048),
            published_date=published.isoformat(),
        )


def fetch_us_news(days: int, code: str = "", name: str = "") -> SearchResponse:
    """An omitted ticker selects broad-market headlines, never an individual company."""
    symbol = code.strip().upper() or "^GSPC"
    market = symbol == "^GSPC"
    if market:
        terms = _MARKET_TERMS
        query = '"S&P 500" OR "Wall Street" OR "US stocks"'
    else:
        aliases = STOCK_ENGLISH_NAME_MAP.get(symbol)
        terms = aliases or SearchService._company_identity_terms(name)
        terms = [term.rstrip(",") for term in terms if term.upper() != symbol and len(term) > 2]
        # Keep custom display names local. Only send public aliases or a ticker.
        query = f'"{aliases[-1] if aliases else symbol}" stock'

    now = datetime.now(timezone.utc)
    earliest = now.astimezone().date() - timedelta(days=max(0, days - 1))
    completed = False
    for provider, articles in (
        ("Yahoo Finance", _yahoo_articles(symbol)),
        ("Google News RSS", _google_headlines(query, days)),
    ):
        raise_if_stock_cancelled()
        selected = []
        seen = set()
        try:
            for article in articles:
                if not article.title or not article.url.startswith("https://"):
                    continue
                try:
                    published = datetime.fromisoformat(article.published_date.replace("Z", "+00:00"))
                    if not published.tzinfo or published > now or published.astimezone().date() < earliest:
                        continue
                except (ValueError, TypeError, OverflowError):
                    continue
                title = article.title
                if not any(SearchService._contains_identity_term(title, term) for term in terms):
                    # Short tickers are also English words (ANT, SPY) or generic terms (CRM).
                    if market or len(symbol) < 4 or not re.search(rf"\b{re.escape(symbol)}\b", title):
                        continue
                key = SearchService._dedup_title_key(title)
                if key in seen or article.url in seen:
                    continue
                seen.update((key, article.url))
                article.published_date = published.astimezone().date().isoformat()
                selected.append(article)
                if len(selected) == (6 if market else 4):
                    break
            completed = True
        except Exception as exc:
            # yfinance can raise provider-specific errors in addition to HTTP failures.
            logger.warning("US news provider %s failed for %s: %s", provider, symbol, type(exc).__name__)
            continue
        if selected:
            logger.info("US news for %s: %d articles via %s", symbol, len(selected), provider)
            response = SearchResponse(
                query=symbol if provider == "Yahoo Finance" else query, results=selected, provider=provider
            )
            response.mark_retrieved()
            return response

    logger.warning("US news for %s: no recent matched articles (provider responded=%s)", symbol, completed)
    return SearchResponse(query=query, results=[], provider="Yahoo Finance / Google News RSS", success=completed)
