"""Amazon public-page signals (polite scraping, no API).

Amazon offers no free product-data API. Two public surfaces are usable:

* **Best Sellers** -- ``/gp/bestsellers/<category>/?pg=1`` is still rendered
  server-side, giving ~30 ranked products per category: sustained demand.
  Note the trailing slash and ``pg`` parameter; without them Amazon returns a
  ~4 KB redirect stub containing no products at all.
* **Search suggestions** -- the same autocomplete endpoint the search box
  calls. It returns clean JSON ordered by what shoppers actually type, which
  makes it the single most reliable free purchase-intent signal here.

**Movers & Shakers is deliberately not used.** It is now rendered entirely
client-side: the HTML response contains the grid's CSS but zero products, so
scraping it would need a headless browser. Instead we get the same "suddenly
selling" signal for free by storing Best Sellers placement every run and
letting the ranking layer compute momentum from our own history. Set
``AMAZON_TRY_MOVERS=true`` to attempt it anyway (some locales may still
server-render it).

Etiquette, enforced in code:
* one request every ``AMAZON_DELAY_SECONDS`` (default 5s), never parallel
* realistic browser headers
* CAPTCHA/"sorry" pages are detected and the source degrades instead of
  retrying aggressively
* the whole source can be turned off with ``AMAZON_ENABLED=false``

Amazon changes its markup often, so selectors match on class *substrings*
where the class carries a build-specific hash, and parse failures are
non-fatal.
"""

from __future__ import annotations

import logging
import math
import re
from typing import NamedTuple

from bs4 import BeautifulSoup

from ..config import SOURCE_AMAZON
from ..models import METRIC_SALES_RANK_DELTA, Signal
from ..net import BlockedError, RateLimitedError, SourceUnavailableError
from ..normalize import clean_text, display_name, is_probably_product, topic_key
from .base import SourceAdapter

log = logging.getLogger(__name__)

# The trailing slash and ?pg=1 are load-bearing; see the module docstring.
BEST_SELLERS_PATH = "https://{domain}/gp/bestsellers/{category}/?pg=1"
MOVERS_PATH = "https://{domain}/gp/movers-and-shakers/{category}/?pg=1"
SUGGEST_URL = "https://completion.amazon.com/api/2017/suggestions"

# US marketplace id, required by the autocomplete endpoint.
US_MARKETPLACE_ID = "ATVPDKIKX0DER"
US_DOMAIN = "www.amazon.com"


class Marketplace(NamedTuple):
    """One Amazon storefront: where to read listings and suggestions from."""

    domain: str
    marketplace_id: str
    lop: str        # locale passed to the autocomplete endpoint


# Country -> storefront. Best Sellers pages were verified to render products
# server-side on every domain here.
#
# Autocomplete is a different story: completion.amazon.com answers with
# suggestions for the US and CA marketplace ids and returns an empty list for
# the European, Indian and Japanese ones. Those storefronts therefore
# contribute Best Sellers placement only, which is still genuinely local --
# just a weaker signal. :meth:`AmazonSource._suggestions` says so in the
# source status rather than letting the gap pass unexplained.
MARKETPLACES: dict[str, Marketplace] = {
    "US": Marketplace(US_DOMAIN, US_MARKETPLACE_ID, "en_US"),
    "GB": Marketplace("www.amazon.co.uk", "A1F83G8C2ARO7P", "en_GB"),
    "DE": Marketplace("www.amazon.de", "A1PA6795UKMFR9", "de_DE"),
    "IN": Marketplace("www.amazon.in", "A21TJRUUN4KGV", "en_IN"),
    "CA": Marketplace("www.amazon.ca", "A2EUQ1WTGCTBG2", "en_CA"),
    "JP": Marketplace("www.amazon.co.jp", "A1VC38T7YXB528", "ja_JP"),
    "FR": Marketplace("www.amazon.fr", "A13V1IB3VIYZZH", "fr_FR"),
}

#: Marketplaces whose autocomplete actually answers (verified empirically).
SUGGEST_CAPABLE = frozenset({"US", "CA"})

_PERCENT_RE = re.compile(r"([\d,]+)\s*%")
_RANK_RE = re.compile(r"#?([\d,]+)")


class AmazonSource(SourceAdapter):
    """Purchase-intent signals from Best Sellers, Movers & Shakers, autocomplete."""

    name = SOURCE_AMAZON

    def __init__(self, settings, storage=None, geo: str | None = None) -> None:
        # Politeness delay is configuration, so set it before the client exists.
        self.min_interval = settings.amazon.delay_seconds
        super().__init__(settings, storage, geo=geo)

    # -- marketplace --------------------------------------------------------
    @property
    def marketplace(self) -> Marketplace:
        """Storefront for this run's country, falling back to the US one."""
        return MARKETPLACES.get(self.country_code, MARKETPLACES["US"])

    @property
    def is_local_marketplace(self) -> bool:
        """Whether the storefront in use actually matches the run's country.

        False means the numbers are US data shown under a non-US scope, which
        the report labels explicitly instead of passing off as local.
        """
        return bool(self.country_code) and self.country_code in MARKETPLACES

    def default_headers(self) -> dict[str, str]:
        return {
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,*/*;q=0.8"
            ),
            "Accept-Language": "en-US,en;q=0.9",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Device-Memory": "8",
        }

    def missing_config_hint(self) -> str:
        return "disabled via AMAZON_ENABLED"

    # -- suggestions --------------------------------------------------------
    def _suggestions(self, prefix: str) -> list[str]:
        """Autocomplete completions for ``prefix``.

        Suggestion *order* is demand-ranked, so a topic appearing high in its
        own category's suggestions indicates real shopper interest.
        """
        market = self.marketplace
        try:
            data = self.client.get_json(
                SUGGEST_URL,
                params={
                    "alias": "aps",
                    "prefix": prefix,
                    "mid": market.marketplace_id,
                    "client-info": "amazon-search-ui",
                    "lop": market.lop,
                    "site-variant": "desktop",
                    "limit": 10,
                },
            )
        except (SourceUnavailableError, RateLimitedError, BlockedError) as exc:
            self.note(f"suggestions failed for '{prefix}': {exc}")
            return []

        if not isinstance(data, dict):
            return []
        return [
            item.get("value", "")
            for item in data.get("suggestions", [])
            if item.get("value")
        ]

    # -- page parsing -------------------------------------------------------
    def _fetch_listing(self, url: str, *, quiet: bool = False) -> list[dict]:
        """Parse a Best Sellers grid into item dicts.

        Args:
            url: page to fetch.
            quiet: do not record a note when nothing parses. Used for the
                Movers & Shakers attempt, which is expected to come back empty.
        """
        try:
            html = self.client.get_text(url)
        except (SourceUnavailableError, RateLimitedError, BlockedError) as exc:
            self.note(f"{url}: {exc}")
            return []

        soup = BeautifulSoup(html, "html.parser")
        items: list[dict] = []

        # Amazon repeats id="gridItemRoot" for every cell (invalid HTML, but
        # it is what ships). Fall back to the faceout wrappers if that changes.
        cells = soup.select("div#gridItemRoot") or soup.select(
            "div.p13n-sc-uncoverable-faceout, div.zg-grid-general-faceout"
        )

        for index, cell in enumerate(cells, start=1):
            title = ""
            for selector in (
                # The class carries a per-build hash suffix
                # (_cDEzb_p13n-sc-css-line-clamp-3_g3dy1), so match a substring.
                'div[class*="p13n-sc-css-line-clamp"]',
                "div.p13n-sc-truncate-desktop-type2",
                "img[alt]",
            ):
                node = cell.select_one(selector)
                if node is not None:
                    title = (node.get("alt") or node.get_text(" ", strip=True) or "").strip()
                    if title:
                        break
            if not title:
                continue

            # Rank badge ("#1"); fall back to document order.
            rank = index
            rank_node = cell.select_one("span.zg-bdg-text, span.zg-badge-text")
            if rank_node:
                match = _RANK_RE.search(rank_node.get_text(strip=True))
                if match:
                    rank = int(match.group(1).replace(",", ""))

            # Only present on Movers & Shakers-style pages.
            percent = None
            percent_match = _PERCENT_RE.search(cell.get_text(" ", strip=True))
            if percent_match:
                percent = float(percent_match.group(1).replace(",", ""))

            link = cell.select_one("a.a-link-normal[href]")
            href = link["href"] if link else ""
            if href.startswith("/"):
                href = f"https://{self.marketplace.domain}{href}"

            items.append(
                {"title": title, "rank": rank, "percent": percent, "url": href}
            )

        if not items and not quiet:
            self.note(f"no items parsed from {url} (markup may have changed)")
        return items

    # -- public API ---------------------------------------------------------
    def fetch(self, topics: list[str], days: int) -> list[Signal]:
        """Score each topic by its presence in Amazon demand surfaces.

        Cost control: the category pages are fetched **once** per run and all
        topics are matched against that shared snapshot, so adding topics does
        not add requests.
        """
        country = self.country_code
        if country and not self.is_local_marketplace:
            self.note(
                f"no Amazon marketplace mapped for {country}; "
                "showing US Amazon data"
            )
        elif self.is_local_marketplace and country not in SUGGEST_CAPABLE:
            self.note(
                f"{self.marketplace.domain}: Best Sellers only "
                "(autocomplete is unavailable for this marketplace)"
            )

        listings = self._collect_listings()
        signals: list[Signal] = []

        for topic in topics:
            keywords = [w for w in clean_text(topic).split() if len(w) > 2]
            if not keywords:
                continue

            matches: list[dict] = []
            for entry in listings:
                haystack = clean_text(entry["title"])
                if all(word in haystack for word in keywords):
                    matches.append(entry)

            suggestions = self._suggestions(topic)
            # Rank 1 in autocomplete is worth much more than rank 10.
            suggestion_score = 0.0
            for position, suggestion in enumerate(suggestions):
                if all(word in clean_text(suggestion) for word in keywords):
                    suggestion_score += max(10 - position, 1) * 1.5

            listing_score = 0.0
            best_percent = None
            for entry in matches:
                # Log-decayed placement: #1 is worth much more than #10, but
                # #30 still counts. A linear weight would make every top-30
                # slot look nearly identical.
                listing_score += 10.0 / (1.0 + math.log10(max(entry["rank"], 1)))
                if entry.get("percent") is not None:
                    listing_score += min(entry["percent"], 2000.0) / 50.0
                    if best_percent is None or entry["percent"] > best_percent:
                        best_percent = entry["percent"]

            total = listing_score + suggestion_score
            if total <= 0:
                continue

            evidence = [
                {
                    "title": entry["title"][:160],
                    "url": entry["url"],
                    "detail": (
                        f"{entry['source_label']} #{entry['rank']}"
                        + (f" - +{entry['percent']:.0f}% rank jump" if entry.get("percent") else "")
                    ),
                }
                for entry in matches[:4]
            ]

            signals.append(
                Signal(
                    topic=display_name(topic),
                    topic_key=topic_key(topic),
                    source=self.name,
                    metric=METRIC_SALES_RANK_DELTA,
                    value=total,
                    raw_value=float(len(matches)),
                    seed=topic,
                    extra={
                        "listing_matches": len(matches),
                        "best_rank_jump_pct": best_percent,
                        "suggestions": suggestions[:8],
                        "suggestion_score": round(suggestion_score, 2),
                        "evidence": evidence,
                        "marketplace": self.marketplace.domain,
                        "marketplace_is_local": self.is_local_marketplace,
                    },
                )
            )
        return signals

    def _collect_listings(self) -> list[dict]:
        """Fetch Best Sellers (and optionally Movers & Shakers) per category."""
        domain = self.marketplace.domain
        pages: list[tuple[str, str, bool]] = [(BEST_SELLERS_PATH, "Best Sellers", False)]
        if self.settings.amazon.try_movers:
            pages.append((MOVERS_PATH, "Movers & Shakers", True))

        listings: list[dict] = []
        for category in self.settings.amazon.categories:
            for url_template, label, quiet in pages:
                items = self._fetch_listing(
                    url_template.format(domain=domain, category=category), quiet=quiet
                )
                for item in items:
                    item["category"] = category
                    item["source_label"] = label
                listings.extend(items)
                if self.client.breaker.is_open:
                    self.note("stopping early: Amazon is blocking this session")
                    return listings
        log.info("amazon: collected %d listing rows from %s", len(listings), domain)
        return listings

    def discover(self, days: int) -> list[str]:
        """Candidate products from the top of each Best Sellers category.

        What is selling right now is, almost by definition, what people are
        currently interested in -- and unlike a trending-news feed, every entry
        here is already a product.
        """
        candidates: list[str] = []
        seen: set[str] = set()

        for item in sorted(self._collect_listings(), key=lambda i: i["rank"]):
            # Trust the top of each page; deeper rows are long-tail noise.
            if item["rank"] > 12:
                continue
            phrase = self._shorten_title(item["title"])
            key = topic_key(phrase)
            if phrase and key not in seen and is_probably_product(phrase):
                seen.add(key)
                candidates.append(phrase)

        log.info("amazon: %d discovery candidates", len(candidates))
        return candidates

    @staticmethod
    def _shorten_title(title: str) -> str:
        """Reduce a 200-character listing title to a searchable product phrase.

        Amazon titles are SEO soup ("ACME Wireless Earbuds, Bluetooth 5.3, IPX7
        Waterproof, 48H Playtime, for iPhone/Android"). The leading segment
        before the first comma is usually the actual product name.
        """
        head = re.split(r"[,|(\[\u2013\u2014-]", title)[0]
        words = head.split()
        # Drop a leading ALL-CAPS brand token so topics group by product type.
        if words and words[0].isupper() and len(words) > 2:
            words = words[1:]
        return " ".join(words[:4]).strip()
