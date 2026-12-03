"""Group sibling Polymarket markets into one card per event, for display.

An event such as "Who will win the 2028 election?" holds one market per
candidate; listed flat, the list repeats the same question a dozen times. The
chat's grouped card shows the event once with a label per sub-market: the part
of each question that differs ("Newsom", "Vance").

Ported from the Polymarket desk (commit 5fbbc26, ``app/polymarket/market_tools``).
Pure: every input is an argument.
"""
from __future__ import annotations

import re
from typing import Any

from vendors.polymarket.urls import polymarket_market_url


def market_key(market: dict[str, Any]) -> str:
    return str(
        market.get("id")
        or market.get("conditionId")
        or market.get("slug")
        or market.get("url")
        or market.get("question")
        or ""
    ).strip()


def dedupe_markets(markets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for market in markets:
        key = market_key(market)
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        unique.append(market)
    return unique


def _polymarket_url(market: dict[str, Any]) -> str:
    url = str(market.get("url") or "").strip()
    if url.startswith(("http://", "https://")):
        return url
    event_slug = str(market.get("eventSlug") or market.get("event_slug") or "").strip()
    slug = str(market.get("slug") or market.get("market_slug") or "").strip()
    condition_id = str(market.get("conditionId") or market.get("condition_id") or "").strip()
    return polymarket_market_url(slug=slug, event_slug=event_slug, condition_id=condition_id)


def ensure_market_url(market: dict[str, Any]) -> dict[str, Any]:
    if not str(market.get("url") or "").startswith(("http://", "https://")):
        url = _polymarket_url(market)
        if url:
            market["url"] = url
    return market


def _humanize_event_slug(slug: str) -> str:
    text = re.sub(r"[-_]+", " ", str(slug or "").strip()).strip()
    if not text:
        return "Related markets"
    return re.sub(r"\s+", " ", text).title()


def _event_title(market: dict[str, Any], event_slug: str) -> str:
    event_text = str(market.get("eventText") or "").strip()
    if event_text and event_slug and event_slug in event_text:
        title = event_text.split(event_slug, 1)[0].strip()
        if title:
            return title
    title = str(market.get("eventTitle") or market.get("event_title") or "").strip()
    if title:
        return title
    return _humanize_event_slug(event_slug)


def _event_key(market: dict[str, Any]) -> str:
    event_slug = str(market.get("eventSlug") or market.get("event_slug") or "").strip()
    return f"event:{event_slug.lower()}" if event_slug else ""


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip())


def _strip_punctuation(text: str) -> str:
    return _normalize(text).strip(" :|-–—.?…")


def _words(question: str) -> list[str]:
    return _normalize(question).split()


def _token_key(token: str) -> str:
    return re.sub(r"[,?…]+$", "", str(token or "").lower())


def _common_suffix_words(questions: list[str]) -> int:
    token_lists = [_words(q) for q in questions if _normalize(q)]
    if len(token_lists) < 2:
        return len(token_lists[0]) if token_lists else 0
    shortest = min(len(tokens) for tokens in token_lists)
    common = 0
    for i in range(1, shortest + 1):
        word = _token_key(token_lists[0][-i])
        if all(_token_key(tokens[-i]) == word for tokens in token_lists[1:]):
            common = i
        else:
            break
    return common


def _common_prefix_words(questions: list[str]) -> int:
    token_lists = [_words(q) for q in questions if _normalize(q)]
    if len(token_lists) < 2:
        return len(token_lists[0]) if token_lists else 0
    shortest = min(len(tokens) for tokens in token_lists)
    common = 0
    for i in range(shortest):
        word = token_lists[0][i].lower()
        if all(tokens[i].lower() == word for tokens in token_lists[1:]):
            common = i + 1
        else:
            break
    return common


def _clean_label(text: str) -> str:
    return re.sub(r"^the\s+", "", _strip_punctuation(text), flags=re.IGNORECASE)


def _numeric_label(label: str) -> bool:
    return bool(re.fullmatch(r"[\d,$+-]+", re.sub(r"\s+", "", str(label or ""))))


def _labels_with_suffix_anchor(questions: list[str], labels: list[str], suffix_len: int) -> list[str]:
    """"$100,000" reads better as "$100,000 BTC" when the shared tail starts "BTC"."""
    if suffix_len <= 0:
        return labels
    token_lists = [_words(q) for q in questions]
    anchor_index = len(token_lists[0]) - suffix_len
    if anchor_index < 0:
        return labels
    anchor = _token_key(token_lists[0][anchor_index])
    if not all(
        len(tokens) > anchor_index and _token_key(tokens[anchor_index]) == anchor
        for tokens in token_lists[1:]
    ):
        return labels
    anchor_text = token_lists[0][anchor_index]
    extended: list[str] = []
    for label in labels:
        if not _numeric_label(label) or anchor_text.lower() in label.lower().split():
            extended.append(label)
        else:
            extended.append(f"{label} {anchor_text}".strip())
    return extended


def _labels_from_affixes(questions: list[str]) -> tuple[list[str], str] | None:
    """Strip the shared prefix and suffix so each label is what varies."""
    normalized = [_normalize(q) for q in questions if _normalize(q)]
    if len(normalized) < 2:
        return None
    suffix_len = _common_suffix_words(normalized)
    shortest = min(len(_words(q)) for q in normalized)
    if suffix_len <= 0 or suffix_len >= shortest:
        return None
    heads: list[str] = []
    suffix_tokens: list[str] = []
    for question in normalized:
        tokens = _words(question)
        suffix_tokens = tokens[-suffix_len:]
        heads.append(" ".join(tokens[:-suffix_len]))
    prefix_len = _common_prefix_words(heads)
    shortest_head = min(len(_words(head)) for head in heads)
    if prefix_len <= 0 or prefix_len >= shortest_head:
        return None
    prefix = " ".join(_words(heads[0])[:prefix_len])
    labels = [_clean_label(" ".join(_words(head)[prefix_len:])) for head in heads]
    labels = _labels_with_suffix_anchor(normalized, labels, suffix_len)
    if not all(labels) or len(set(labels)) == 1:
        return None
    if any(label == question for label, question in zip(labels, normalized, strict=False)):
        return None
    return labels, f"{prefix} __ {' '.join(suffix_tokens)}".strip()


def _label_from_template(question: str, template: str) -> str | None:
    if "__" not in template:
        return None
    q_tokens = _words(question)
    captured: list[str] = []
    qi = 0
    for template_token in _words(template):
        if template_token == "__":
            if qi >= len(q_tokens):
                return None
            captured.append(q_tokens[qi])
            qi += 1
            continue
        if qi >= len(q_tokens) or _token_key(q_tokens[qi]) != _token_key(template_token):
            return None
        qi += 1
    return _clean_label(" ".join(captured)) or None


def _labels_from_template(questions: list[str], template: str) -> list[str] | None:
    if "__" not in template:
        return None
    labels = [_label_from_template(question, template) for question in questions]
    if not labels or not all(labels) or len(set(labels)) == 1:
        return None
    return [label for label in labels if label]


def _labels_after_prefix(questions: list[str], prefix_len: int) -> list[str]:
    return [
        _strip_punctuation(" ".join(_words(question)[prefix_len:])) or _normalize(question)
        for question in questions
    ]


def _widen_prefix_split(questions: list[str], prefix_len: int, *, min_prefix_words: int) -> int:
    """Keep shared context in the labels when only one word would differ."""
    while prefix_len > min_prefix_words:
        remainders = [_words(q)[prefix_len:] for q in questions]
        if not remainders or not all(remainders):
            break
        if all(len(tokens) >= 2 for tokens in remainders):
            break
        if all(len(tokens) == 1 for tokens in remainders):
            prefix_len -= 1
            continue
        break
    return prefix_len


def _suffix_after_prefix(question: str, prefix: str) -> str:
    q_norm = _normalize(question)
    p_norm = _normalize(prefix).rstrip()
    if not p_norm:
        return _strip_punctuation(q_norm) or q_norm
    remainder = _words(q_norm)[len(_words(p_norm)):]
    if remainder:
        label = _strip_punctuation(" ".join(remainder))
        if label:
            return label
    if q_norm.lower().startswith(p_norm.lower()):
        return _strip_punctuation(q_norm[len(p_norm):]) or q_norm
    return q_norm


def _card_title(prefix: str, questions: list[str]) -> str:
    title = _strip_punctuation(prefix)
    if not title:
        return "Related markets"
    if questions and all(str(q).rstrip().endswith("?") for q in questions) and not title.endswith("?"):
        title = f"{title}...?"
    return title


def _submarket_label(market: dict[str, Any], event_title: str) -> str:
    question = str(market.get("question") or "Untitled market").strip()
    if not event_title:
        return question
    if "__" in event_title:
        label = _label_from_template(question, event_title)
        if label:
            return label
    label = _suffix_after_prefix(question, event_title)
    return label if label and label != _normalize(question) else question


def group_display(sub_markets: list[dict[str, Any]], event_title: str) -> tuple[str, list[str]]:
    """The card title and one label per sub-market: what varies across them."""
    questions = [str(market.get("question") or "").strip() for market in sub_markets]
    if not questions:
        return event_title or "Related markets", []
    card_title = event_title or _normalize(questions[0])

    affixes = _labels_from_affixes(questions)
    if affixes is not None:
        labels, hint = affixes
        if hint and not event_title:
            card_title = _card_title(hint, questions)
        return card_title, labels

    if event_title and "__" in event_title:
        template_labels = _labels_from_template(questions, event_title)
        if template_labels:
            return card_title, template_labels

    prefix_len = _common_prefix_words(questions)
    shortest = min(len(_words(q)) for q in questions)
    min_prefix_words = max(3, int(shortest * 0.35))
    if prefix_len >= min_prefix_words:
        prefix_len = _widen_prefix_split(questions, prefix_len, min_prefix_words=min_prefix_words)
        prefix = " ".join(_words(questions[0])[:prefix_len])
        labels = _labels_after_prefix(questions, prefix_len)
        if all(label and label != _normalize(q) for label, q in zip(labels, questions, strict=False)):
            return _card_title(prefix, questions), labels

    return card_title, [_submarket_label(market, event_title) for market in sub_markets]


def _yes_price(market: dict[str, Any]) -> float | None:
    prices = market.get("outcomePrices") or []
    if isinstance(prices, list) and prices:
        try:
            return float(prices[0])
        except (TypeError, ValueError):
            return None
    return None


def market_volume(market: dict[str, Any]) -> float:
    """24-hour volume, falling back to longer windows for a quiet market."""
    for key in ("volume24hr", "volume", "volume1wk", "volume1mo", "liquidity"):
        try:
            value = float(market.get(key) or 0)
        except (TypeError, ValueError):
            value = 0.0
        if value > 0:
            return value
    return 0.0


def _price_move(market: dict[str, Any]) -> float:
    try:
        return abs(float(market.get("oneDayPriceChange") or 0))
    except (TypeError, ValueError):
        return 0.0


def _sort_submarkets(markets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        markets,
        key=lambda m: (-market_volume(m), -_price_move(m), str(m.get("question") or "").lower()),
    )


def _group_card(markets: list[dict[str, Any]]) -> dict[str, Any]:
    sub_markets = [ensure_market_url(dict(market)) for market in _sort_submarkets(markets)]
    leader = dict(sub_markets[0])
    event_slug = str(leader.get("eventSlug") or leader.get("event_slug") or "").strip()
    card_title, labels = group_display(sub_markets, _event_title(leader, event_slug))
    leader.update(
        {
            "question": card_title,
            "eventText": card_title,
            "marketGroup": True,
            "marketCount": len(sub_markets),
            "subMarkets": sub_markets,
            "outcomes": labels,
            "outcomePrices": [_yes_price(market) for market in sub_markets],
            "subMarketVolumes": [market_volume(market) for market in sub_markets],
            "volume24hr": sum(float(m.get("volume24hr") or 0) for m in sub_markets),
            "volume": sum(float(m.get("volume") or 0) for m in sub_markets),
            "liquidity": sum(float(m.get("liquidity") or 0) for m in sub_markets),
            "openInterest": sum(float(m.get("openInterest") or 0) for m in sub_markets),
        }
    )
    return leader


def group_markets_for_display(markets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One card per event, in the order the events first appear."""
    groups: dict[str, list[dict[str, Any]]] = {}
    order: list[tuple[str, Any]] = []
    for market in markets:
        key = _event_key(market)
        if not key:
            order.append(("single", market))
            continue
        if key not in groups:
            groups[key] = []
            order.append(("group", key))
        groups[key].append(market)

    display: list[dict[str, Any]] = []
    for kind, value in order:
        if kind == "single":
            display.append(ensure_market_url(dict(value)))
            continue
        grouped = dedupe_markets(groups[value])
        if len(grouped) == 1:
            display.append(ensure_market_url(dict(grouped[0])))
        elif grouped:
            display.append(_group_card(grouped))
    return display
