"""OpenTwitter capability for the unified MCP.

Two combined tools covering Twitter/X profile/search/KOL/follower/deleted
lookup and tweet detail/quotes/retweeters through the 6551 OpenTwitter REST
endpoints, plus ``twitter_websearch`` for 6551/X topic discovery.
"""
from __future__ import annotations

import logging
from typing import Any

from vendors.envelope import SIX551_TOKEN_MISSING, err, ok, six551_post, six551_token

logger = logging.getLogger(__name__)

_TWITTER_SEARCH_PATH = "/open/twitter_search"
_MAX_TWEETS = 50
_MAX_TWITTER_ROWS = 100

# The 6551 ``/open/websearch`` surface is not available on every token, and
# when it is missing it fails the same way for every query. Retrying it on each
# call bought a guaranteed-dead round trip before the fallback that actually
# answers — measurably the largest single source of wasted latency in this
# capability. One probe per process decides it; ``None`` means "not tried yet".
_WEBSEARCH_SURFACE_OK: bool | None = None

_USER_MODES = frozenset(
    {
        "profile",
        "user_tweets",
        "kol_followers",
        "follower_events",
        "deleted_tweets",
        "search",
        "search_advanced",
    }
)
_TWEET_MODES = frozenset({"detail", "quotes", "retweeters"})


def _bounded_limit(limit: int) -> int:
    return max(1, min(int(limit), _MAX_TWITTER_ROWS))


def _clean_username(username: str) -> str:
    return str(username or "").strip().lstrip("@")


def _data(payload: Any, default: Any = None) -> Any:
    if isinstance(payload, dict) and "data" in payload:
        return payload.get("data")
    return payload if payload is not None else default


async def _twitter_post(tool: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
    token = six551_token()
    if not token:
        return err(tool, SIX551_TOKEN_MISSING)
    try:
        payload = await six551_post(path, body, token)
    except Exception as exc:  # noqa: BLE001
        return err(tool, str(exc), exc=exc)
    return ok(tool, _data(payload))


def _normalize_tweet(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(item.get("id") or ""),
        "text": str(item.get("text") or "").strip(),
        "user": str(item.get("userScreenName") or item.get("screenName") or ""),
        "user_followers": item.get("userFollowers") or item.get("followersCount"),
        "created_at": str(item.get("createdAt") or ""),
        "likes": item.get("favoriteCount"),
        "retweets": item.get("retweetCount"),
        "replies": item.get("replyCount"),
        "views": item.get("viewCount"),
        "hashtags": item.get("hashtags") or [],
    }


def _normalize_tweets(value: Any) -> list[dict[str, Any]]:
    raw = value.get("data") if isinstance(value, dict) else value
    return [
        tweet
        for tweet in (_normalize_tweet(item) for item in (raw or []) if isinstance(item, dict))
        if tweet["text"]
    ]


def _twitter_search_body(
    *,
    keywords: str = "",
    from_user: str = "",
    to_user: str = "",
    mention_user: str = "",
    hashtag: str = "",
    exclude_replies: bool = False,
    exclude_retweets: bool = False,
    min_likes: int = 0,
    min_retweets: int = 0,
    min_replies: int = 0,
    since_date: str = "",
    until_date: str = "",
    lang: str = "",
    product: str = "Top",
    limit: int = 20,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "maxResults": _bounded_limit(limit),
        "product": product if product in {"Top", "Latest"} else "Top",
    }
    optional_strings = {
        "keywords": str(keywords or "").strip()[:200],
        "fromUser": _clean_username(from_user),
        "toUser": _clean_username(to_user),
        "mentionUser": _clean_username(mention_user),
        "hashtag": str(hashtag or "").strip().lstrip("#"),
        "sinceDate": str(since_date or "").strip(),
        "untilDate": str(until_date or "").strip(),
        "lang": str(lang or "").strip(),
    }
    body.update({key: value for key, value in optional_strings.items() if value})
    if exclude_replies:
        body["excludeReplies"] = True
    if exclude_retweets:
        body["excludeRetweets"] = True
    if int(min_likes or 0) > 0:
        body["minLikes"] = int(min_likes)
    if int(min_retweets or 0) > 0:
        body["minRetweets"] = int(min_retweets)
    if int(min_replies or 0) > 0:
        body["minReplies"] = int(min_replies)
    return body


async def _search_twitter(
    tool: str,
    *,
    keywords: str = "",
    from_user: str = "",
    to_user: str = "",
    mention_user: str = "",
    hashtag: str = "",
    exclude_replies: bool = False,
    exclude_retweets: bool = False,
    min_likes: int = 0,
    min_retweets: int = 0,
    min_replies: int = 0,
    since_date: str = "",
    until_date: str = "",
    lang: str = "",
    product: str = "Top",
    limit: int = 20,
    advanced: bool = False,
) -> dict[str, Any]:
    token = six551_token()
    if not token:
        return err(tool, SIX551_TOKEN_MISSING)

    if advanced:
        if not any((keywords, from_user, to_user, mention_user, hashtag)):
            return err(
                tool,
                "one of keywords, from_user, to_user, mention_user, or hashtag is required",
            )
        search_limit = limit
    else:
        if not (keywords or from_user or hashtag):
            return err(tool, "one of keywords, from_user, or hashtag is required")
        search_limit = min(limit, _MAX_TWEETS)

    body = _twitter_search_body(
        keywords=keywords,
        from_user=from_user,
        to_user=to_user if advanced else "",
        mention_user=mention_user if advanced else "",
        hashtag=hashtag,
        exclude_replies=exclude_replies if advanced else False,
        exclude_retweets=exclude_retweets if advanced else False,
        min_likes=min_likes,
        min_retweets=min_retweets if advanced else 0,
        min_replies=min_replies if advanced else 0,
        since_date=since_date if advanced else "",
        until_date=until_date if advanced else "",
        lang=lang if advanced else "",
        product=product,
        limit=search_limit,
    )
    try:
        payload = await six551_post(_TWITTER_SEARCH_PATH, body, token)
    except Exception as exc:  # noqa: BLE001
        return err(tool, str(exc), exc=exc)
    return ok(tool, _normalize_tweets(payload))


def _normalize_follower_events(value: Any) -> list[dict[str, Any]]:
    raw = value.get("data") if isinstance(value, dict) else value
    if isinstance(raw, dict):
        raw = raw.get("data") or raw.get("list") or raw.get("items") or [raw]
    rows: list[dict[str, Any]] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        account = str(
            item.get("twAccount")
            or item.get("screenName")
            or item.get("userScreenName")
            or item.get("username")
            or ""
        ).strip()
        rows.append(
            {
                "user": account,
                "name": str(item.get("twUserName") or item.get("name") or "").strip(),
                "description": str(item.get("description") or "").strip(),
                "followers": item.get("followerCount") or item.get("followersCount"),
                "following": item.get("friendCount") or item.get("friendsCount"),
                "profile_url": str(item.get("profileUrl") or "").strip() or None,
                "created_at": str(item.get("createdAt") or ""),
                "text": str(item.get("description") or item.get("twUserLabel") or "").strip(),
            }
        )
    return rows


async def get_twitter_user(
    *,
    mode: str = "profile",
    username: str = "",
    keywords: str = "",
    from_user: str = "",
    to_user: str = "",
    mention_user: str = "",
    hashtag: str = "",
    exclude_replies: bool = False,
    exclude_retweets: bool = False,
    min_likes: int = 0,
    min_retweets: int = 0,
    min_replies: int = 0,
    since_date: str = "",
    until_date: str = "",
    lang: str = "",
    product: str = "Top",
    limit: int = 20,
    is_follow: bool = True,
) -> dict[str, Any]:
    """Profile, KOL/follower events, deleted tweets, or tweet search in one call."""
    tool = "get_twitter_user"
    clean_mode = str(mode or "profile").strip().lower() or "profile"
    if clean_mode not in _USER_MODES:
        return err(
            tool,
            f"mode must be one of: {', '.join(sorted(_USER_MODES))}",
        )

    if clean_mode == "profile":
        clean = _clean_username(username)
        if not clean:
            return err(tool, "username is required for mode=profile")
        return await _twitter_post(tool, "/open/twitter_user_info", {"username": clean})

    if clean_mode == "user_tweets":
        clean = _clean_username(username or from_user)
        if not clean:
            return err(tool, "username is required for mode=user_tweets")
        body: dict[str, Any] = {
            "username": clean,
            "maxResults": _bounded_limit(limit),
            "product": product if product in {"Top", "Latest"} else "Latest",
        }
        result = await _twitter_post(tool, "/open/twitter_user_tweets", body)
        if result.get("success"):
            result["data"] = _normalize_tweets(result.get("data"))
        return result

    if clean_mode == "kol_followers":
        clean = _clean_username(username)
        if not clean:
            return err(tool, "username is required for mode=kol_followers")
        return await _twitter_post(
            tool, "/open/twitter_kol_followers", {"username": clean}
        )

    if clean_mode == "follower_events":
        clean = _clean_username(username)
        if not clean:
            return err(tool, "username is required for mode=follower_events")
        result = await _twitter_post(
            tool,
            "/open/twitter_follower_events",
            {
                "username": clean,
                "isFollow": bool(is_follow),
                "maxResults": _bounded_limit(limit),
            },
        )
        if result.get("success"):
            result["data"] = _normalize_follower_events(result.get("data"))
        return result

    if clean_mode == "deleted_tweets":
        clean = _clean_username(username)
        if not clean:
            return err(tool, "username is required for mode=deleted_tweets")
        result = await _twitter_post(
            tool,
            "/open/twitter_deleted_tweets",
            {"username": clean, "maxResults": _bounded_limit(limit)},
        )
        if result.get("success"):
            result["data"] = _normalize_tweets(result.get("data"))
        return result

    # search / search_advanced — prefer from_user over username when both set
    search_from = from_user or username
    return await _search_twitter(
        tool,
        keywords=keywords,
        from_user=search_from,
        to_user=to_user,
        mention_user=mention_user,
        hashtag=hashtag,
        exclude_replies=exclude_replies,
        exclude_retweets=exclude_retweets,
        min_likes=min_likes,
        min_retweets=min_retweets,
        min_replies=min_replies,
        since_date=since_date,
        until_date=until_date,
        lang=lang,
        product=product,
        limit=limit,
        advanced=(clean_mode == "search_advanced"),
    )


async def twitter_websearch(
    *,
    query: str = "",
    q: str = "",
    keywords: str = "",
    limit: int = 10,
) -> dict[str, Any]:
    """6551/X topic search; falls back to Twitter keyword search."""
    tool = "twitter_websearch"
    clean = str(query or q or keywords or "").strip()
    if not clean:
        return err(tool, "query is required")

    token = six551_token()
    if not token:
        return err(tool, SIX551_TOKEN_MISSING)

    global _WEBSEARCH_SURFACE_OK

    async def _keyword_fallback(reason: str) -> dict[str, Any]:
        result = await _search_twitter(
            tool,
            keywords=clean,
            product="Top",
            limit=limit,
            advanced=False,
        )
        # The two paths return different shapes. Say which one this is, so a
        # consumer is never left guessing whether it holds websearch hits or
        # tweets.
        if isinstance(result, dict) and result.get("success"):
            result["note"] = f"websearch surface unavailable ({reason}); results are X keyword search"
        return result

    if _WEBSEARCH_SURFACE_OK is False:
        return await _keyword_fallback("disabled for this process after an earlier failure")

    body = {"q": clean, "query": clean, "limit": _bounded_limit(limit)}
    try:
        payload = await six551_post("/open/websearch", body, token)
        _WEBSEARCH_SURFACE_OK = True
        return ok(tool, _data(payload))
    except Exception as exc:
        # Some tokens expose websearch under a different product surface; Twitter
        # keyword search still answers "what's being said about X" on Markets.
        #
        # But this used to be a bare `except Exception`, which meant a 401 or a
        # 500 on /open/websearch was indistinguishable from "this token doesn't
        # have that surface" — the caller silently got tweets instead, and a
        # misconfigured token looked like a working tool forever. Auth and server
        # faults are reported; only a routing-shaped failure falls back.
        #
        # The status used to be read off ``exc.response``, which a sanitized
        # Six551Error does not have — so it was always None and every branch
        # here was unreachable. It now travels on the exception itself.
        status = getattr(exc, "status_code", None)
        if status is None:
            status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (401, 403) or (isinstance(status, int) and status >= 500):
            return err(tool, f"6551 websearch unavailable (HTTP {status}): {exc}", exc=exc)
        # A routing- or request-shaped failure (404, 400) is a property of the
        # token's product surface, not of this query: it will fail identically
        # next time. Latch it off so later calls skip straight to the fallback.
        _WEBSEARCH_SURFACE_OK = False
        logger.info("twitter_websearch falling back to X keyword search: %s", exc)
        return await _keyword_fallback(f"HTTP {status}" if status else "request failed")


async def get_twitter_tweet_by_id(
    *,
    mode: str = "detail",
    tweet_id: str = "",
    tw_id: str = "",
    limit: int = 20,
    cursor: str = "",
) -> dict[str, Any]:
    """Tweet detail, quote tweets, or retweeters for one tweet ID."""
    tool = "get_twitter_tweet_by_id"
    clean_mode = str(mode or "detail").strip().lower() or "detail"
    if clean_mode not in _TWEET_MODES:
        return err(
            tool,
            f"mode must be one of: {', '.join(sorted(_TWEET_MODES))}",
        )

    clean = str(tweet_id or tw_id or "").strip()
    if not clean:
        return err(tool, "tweet_id is required")

    if clean_mode == "detail":
        return await _twitter_post(tool, "/open/twitter_tweet_by_id", {"twId": clean})

    if clean_mode == "quotes":
        result = await _twitter_post(
            tool,
            "/open/twitter_quote_tweets_by_id",
            {"id": clean, "maxResults": _bounded_limit(limit)},
        )
        if result.get("success"):
            result["data"] = _normalize_tweets(result.get("data"))
        return result

    # retweeters
    body: dict[str, Any] = {"id": clean}
    clean_cursor = str(cursor or "").strip()
    if clean_cursor:
        body["cursor"] = clean_cursor
    return await _twitter_post(tool, "/open/twitter_retweet_users_by_id", body)

