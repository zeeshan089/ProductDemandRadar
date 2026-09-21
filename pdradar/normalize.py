"""Text normalization, topic keys and product-phrase mining.

Two jobs:

1. Canonicalize topic names so ``"Wireless Earbuds!"`` from Reddit and
   ``"wireless earbuds"`` from Google Trends collapse into one topic.
2. In discover mode, mine product-like phrases out of free text (post titles,
   video titles) while rejecting news, people and generic chatter.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from typing import Iterable

# Words that carry no product meaning on their own.
STOPWORDS: frozenset[str] = frozenset(
    """
    a an the and or but if then than that this these those there here
    i me my we our you your he she it its they them their who whom whose
    is are was were be been being am do does did doing have has had having
    can could will would shall should may might must
    of in on at to from by for with without about into over under again
    very really just so too also only even still ever never always
    what which when where why how all any both each few more most other some such
    no nor not own same only too s t don now
    get got getting make makes making use used using need needs want wants
    best worst good bad new old first last next
    like love hate think thought know knew see seen look looking
    help please thanks thank hey guys anyone someone everyone nobody
    day days week weeks month months year years today tomorrow yesterday
    time times way ways thing things stuff lot lots bit
    buy bought buying sell selling price prices cheap expensive worth deal deals
    review reviews recommend recommendation recommendations advice question
    post comment update news
    http https www com reddit youtube amazon
    """.split()
)

# Words that signal news/politics/sport/entertainment rather than products.
# Google's trending feed is dominated by these, so the list is deliberately
# broad -- a missed product costs us little, a news headline ranked as a
# "hot product" destroys trust in the whole report.
NOISE_MARKERS: frozenset[str] = frozenset(
    """
    election vote voting senate congress president minister parliament governor
    mayor campaign poll polls democrat republican
    earthquake hurricane wildfire tornado flood shooting crash died death dead
    obituary funeral killed injured victim missing arrested arrest charged
    lawsuit court trial verdict indictment sentenced police sheriff patrol
    investigation controversy scandal allegations apology feud drama
    score scores match fixture vs highlights playoff playoffs tournament
    league championship final finals draft roster trade injury coach coaches
    nfl nba mlb nhl ncaa fifa ufc olympics soccer football basketball baseball
    hockey cricket tennis golf boxing racing
    weather forecast horoscope lottery jackpot powerball
    movie trailer episode season finale netflix hulu disney spoiler premiere
    celebrity actor actress singer rapper concert tour album song lyrics
    stock stocks shares earnings ipo crypto bitcoin ethereum
    university college school district county city state highway
    birthday age net worth wife husband boyfriend girlfriend dating divorce
    """.split()
)

# Retail/product vocabulary. A candidate containing one of these is very
# likely a product, which lets us keep short two-word phrases like "air fryer".
PRODUCT_HINTS: frozenset[str] = frozenset(
    """
    earbuds headphones headset speaker soundbar microphone camera lens drone
    laptop tablet phone smartphone monitor keyboard mouse webcam charger cable
    powerbank battery adapter dock hub ssd drive router modem projector
    watch smartwatch tracker ring band scale thermometer
    vacuum robot purifier humidifier dehumidifier heater fan ac conditioner
    fryer blender mixer grinder kettle toaster microwave oven cooker grill
    fridge freezer dishwasher washer dryer
    mattress pillow blanket duvet sheets sofa chair desk table lamp shelf
    bottle tumbler mug flask cooler backpack luggage suitcase wallet
    serum moisturizer sunscreen cleanser shampoo conditioner retinol
    treadmill dumbbell kettlebell bike mat resistance
    console controller gpu cpu motherboard case cooler
    stroller carseat crib monitor
    trimmer shaver toothbrush dryer straightener curler
    """.split()
)

# Unit/spec fragments that make a phrase a spec string, not a product name.
_SPECY = re.compile(r"^\d+(\.\d+)?\s*(w|v|mah|gb|tb|mm|cm|in|inch|ml|l|kg|g|hz|k)?$")

_PUNCT_RE = re.compile(r"[^\w\s\-+&']")
_WS_RE = re.compile(r"\s+")


def strip_accents(text: str) -> str:
    """Fold accented characters to ASCII so keys match across sources."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def clean_text(text: str) -> str:
    """Lowercase, de-accent and strip punctuation, preserving word shape."""
    cleaned = _PUNCT_RE.sub(" ", strip_accents(text).lower())
    return _WS_RE.sub(" ", cleaned).strip()


def topic_key(text: str) -> str:
    """Canonical identifier for a topic.

    Singularizes trailing plurals and drops stopwords so that
    ``"the best wireless earbuds"`` and ``"Wireless Earbud"`` share a key.
    """
    words = [w for w in clean_text(text).split() if w not in STOPWORDS]
    if not words:
        words = clean_text(text).split()
    normalized = [_singularize(w) for w in words]
    return "-".join(normalized)[:120]


def _singularize(word: str) -> str:
    """Crude, dependency-free singularizer that is good enough for keys."""
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("ches", "shes", "sses", "xes")):
        return word[:-2]
    # "earbuds" -> "earbud", but never "gas" -> "ga" or "lens" -> "len".
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is", "ns")):
        return word[:-1]
    return word


def display_name(text: str) -> str:
    """Tidy a raw topic string for display (title-ish, keeps acronyms)."""
    cleaned = _WS_RE.sub(" ", text.strip())
    if not cleaned:
        return cleaned
    words = []
    for word in cleaned.split():
        if word.isupper() and len(word) <= 5:
            words.append(word)          # keep GPU, USB, 4K
        else:
            words.append(word[0].upper() + word[1:] if word else word)
    return " ".join(words)[:80]


def is_probably_product(phrase: str, *, strict: bool = False) -> bool:
    """Heuristic filter for discover mode.

    Accepts 1-4 word phrases that either contain retail vocabulary or look
    like a brand/model phrase, and rejects news, people and generic chatter.

    Args:
        phrase: candidate text.
        strict: require explicit product vocabulary. Use this for candidates
            mined from general-interest feeds (Google's trending searches are
            overwhelmingly news and people, where "two content words" happily
            admits "Ohio State Highway Patrol"). Leave it off for sources that
            are already product-scoped, such as Amazon Movers & Shakers or
            gadget subreddits, where brand+model names like "steam deck" must
            still get through.
    """
    words = clean_text(phrase).split()
    if not (1 <= len(words) <= 4):
        return False
    if any(w in NOISE_MARKERS for w in words):
        return False
    if all(w in STOPWORDS for w in words):
        return False
    if any(_SPECY.match(w) for w in words):
        return False
    if any(len(w) < 2 for w in words):
        return False

    if any(w in PRODUCT_HINTS for w in words):
        return True
    if strict:
        return False
    # No explicit hint: require a multi-word phrase made of content words,
    # which is the shape of brand+model names ("dyson airwrap", "steam deck").
    content = [w for w in words if w not in STOPWORDS]
    return len(content) >= 2


def mine_phrases(
    texts: Iterable[str],
    *,
    max_terms: int = 25,
    min_count: int = 2,
    ngram_sizes: tuple[int, ...] = (2, 3),
) -> list[tuple[str, int]]:
    """Extract candidate product phrases from free text.

    Args:
        texts: raw titles/snippets.
        max_terms: how many phrases to return.
        min_count: minimum occurrences to be considered a signal.
        ngram_sizes: n-gram widths to consider.

    Returns:
        ``(phrase, count)`` pairs, most frequent first, de-overlapped so a
        bigram fully contained in a kept trigram is dropped.
    """
    counter: Counter[str] = Counter()
    for text in texts:
        words = [w for w in clean_text(text).split() if len(w) > 1]
        if not words:
            continue
        for size in ngram_sizes:
            for i in range(len(words) - size + 1):
                gram = words[i : i + size]
                # Skip n-grams that start or end on a stopword; those are
                # sentence fragments ("of the air", "best air fryer for").
                if gram[0] in STOPWORDS or gram[-1] in STOPWORDS:
                    continue
                phrase = " ".join(gram)
                if is_probably_product(phrase):
                    counter[phrase] += 1

    ranked = [(p, c) for p, c in counter.most_common() if c >= min_count]

    kept: list[tuple[str, int]] = []
    for phrase, count in ranked:
        # Longer phrase already kept and containing this one? Skip the shorter.
        if any(phrase in other and phrase != other for other, _ in kept):
            continue
        kept.append((phrase, count))
        if len(kept) >= max_terms:
            break
    return kept


def parse_keyword_list(raw: str | None) -> list[str]:
    """Parse a ``--keywords`` string into a clean, de-duplicated list."""
    if not raw:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for part in re.split(r"[,;\n]", raw):
        keyword = _WS_RE.sub(" ", part.strip())
        if not keyword:
            continue
        key = topic_key(keyword)
        if key in seen:
            continue
        seen.add(key)
        out.append(keyword)
    return out
