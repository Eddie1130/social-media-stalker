"""Version-pinned gallery-dl bridge. stdout is a private JSON protocol, never a log."""

import contextlib
import copy
import json
import logging
import os
import re
import sys
import time
from types import SimpleNamespace
from urllib.parse import urlparse


POST_REQUEST_GAP_MS = max(0, int(os.getenv("TIKTOK_CATALOG_POST_REQUEST_GAP_SECONDS", "0"))) * 1000


class ProviderError(RuntimeError):
    pass


def profile_stat_count(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,16}", value):
        value = int(value)
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def official_counts(user_info):
    legacy = user_info.get("stats")
    precise = user_info.get("statsV2")
    legacy = legacy if isinstance(legacy, dict) else {}
    precise = precise if isinstance(precise, dict) else {}
    counts = {}
    for source, target in (("videoCount", "posts"), ("diggCount", "likes"),
                           ("followerCount", "followers"), ("followingCount", "following"),
                           ("heartCount", "hearts")):
        exact = profile_stat_count(precise.get(source))
        value = exact if exact is not None else profile_stat_count(legacy.get(source))
        if value is None:
            continue
        if target == "hearts":
            counts.setdefault("extra", {})["hearts"] = value
        else:
            counts[target] = value
        if target == "followers":
            counts.setdefault("extra", {})["approximateFollowers"] = exact is None and value >= 10_000
    if counts:
        return {**counts, "observedAt": time.time_ns() // 1_000_000, "source": "profile_query"}
    return None


def identifier(value):
    value = str(value or "")
    if not re.fullmatch(r"\d{1,30}", value):
        raise ProviderError("TIKTOK_ID_INVALID")
    return value


def media_url(value):
    if isinstance(value, dict):
        value = next(iter(value.get("urlList") or value.get("url_list") or []), None)
    if not isinstance(value, str):
        raise ProviderError("TIKTOK_MEDIA_URL_MISSING")
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or not any(
            host == d or host.endswith("." + d)
            for d in (
                "tiktok.com",
                "tiktokcdn.com",
                "tiktokcdn-us.com",
                "tiktokcdn-eu.com",
                "tiktokv.com",
                "tiktokv.us",
                "byteoversea.com",
                "ibytedtos.com",
                "ibyteimg.com",
                "muscdn.com",
                "byteimg.com",
            )
        )
    ):
        raise ProviderError("TIKTOK_MEDIA_HOST_REJECTED")
    return value


def normalize(item, extractor):
    item = copy.deepcopy(item)
    author = item.get("author") or {}
    if not isinstance(author, dict):
        raise ProviderError("TIKTOK_AUTHOR_INVALID")
    result = {
        "id": identifier(item.get("id")),
        "authorId": identifier(author.get("id")),
        "author": str(author.get("uniqueId") or ""),
        "caption": str(item.get("desc") or ""),
        "publishedAt": int(item.get("createTime") or 0) * 1000,
        "assets": [],
    }
    images = (item.get("imagePost") or {}).get("images")
    if images:
        for image in images:
            result["assets"].append(
                {"url": media_url(image.get("imageURL")), "type": "photo"}
            )
    elif item.get("video"):
        urls = extractor._extract_video_urls(item["video"])
        if not urls:
            raise ProviderError("TIKTOK_VIDEO_URL_MISSING")
        candidates = []
        for url in urls:
            try:
                checked = media_url(url)
            except ProviderError:
                continue
            if checked not in candidates:
                candidates.append(checked)
        if not candidates:
            raise ProviderError("TIKTOK_VIDEO_URL_MISSING")
        result["assets"].append(
            {"url": candidates[0], "urls": candidates, "type": "video"}
        )
    else:
        raise ProviderError("TIKTOK_ITEM_UNSUPPORTED")
    if len(result["assets"]) > 100:
        raise ProviderError("TIKTOK_ASSET_COUNT_INVALID")
    for asset in result["assets"]:
        if getattr(extractor, "catalog_headers", None):
            asset["headers"] = extractor.catalog_headers
    return result


def normalize_page(rows, extractor):
    """A bad media descriptor must not discard its identifiable neighbours."""
    result = []
    for row in rows:
        iid = identifier(row.get("id"))
        try:
            item = normalize(row, extractor)
        except (
            ProviderError,
            KeyError,
            TypeError,
            ValueError,
            AttributeError,
        ) as error:
            reason = (
                str(error)
                if isinstance(error, ProviderError)
                else "TIKTOK_ITEM_PARSE_FAILED"
            )
            author = row.get("author") if isinstance(row.get("author"), dict) else {}
            item = {
                "id": iid,
                "authorId": str(author.get("id") or ""),
                "author": str(author.get("uniqueId") or ""),
                "caption": row.get("desc") if isinstance(row.get("desc"), str) else "",
                "publishedAt": 0,
                "assets": [],
                "unresolvedReason": reason,
                # Private recovery state only; never written to the public archive/Telegram.
                "raw": copy.deepcopy(row),
            }
        result.append(item)
    return result


def checked_cursor(value):
    if type(value) not in (int, str) or not re.fullmatch(r"[0-9]{1,30}", str(value)):
        raise ProviderError("TIKTOK_CURSOR_INVALID")
    # The extractor sends an integer, so leading zeros cannot advance the page.
    return str(int(value))


def checked_page(data, kind, cursor, *, trial=False):
    if not isinstance(data, dict) or (
        "statusCode" not in data and "status_code" not in data
    ):
        raise ProviderError("TIKTOK_RESPONSE_INVALID")
    if trial and any(str(data[key]) != "0" for key in ("statusCode", "status_code") if key in data):
        raise ProviderError("TIKTOK_RESPONSE_REJECTED")
    status_value = data.get("statusCode")
    if status_value is None:
        status_value = data.get("status_code")
    if str(status_value) != "0":
        raise ProviderError("TIKTOK_RESPONSE_REJECTED")
    key = "HasMoreAfter" if kind == "story" else "hasMore"
    if (
        key not in data
        or not isinstance(data[key], (bool, int))
        or data[key] not in (0, 1)
    ):
        raise ProviderError("TIKTOK_PAGINATION_INVALID")
    rows = data.get("itemList")
    # Observed TikTok empty-Story contract: no itemList, explicit zero count,
    # successful status and neither forward nor backward pagination.
    if (
        kind == "story"
        and "itemList" not in data
        and str(data.get("TotalCount")) == "0"
        and data.get("HasMoreAfter") is False
        and data.get("HasMoreBefore") is False
        and str(data.get("statusCode")) == "0"
        and str(data.get("status_code")) == "0"
    ):
        rows = []
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ProviderError("TIKTOK_ITEMS_INVALID")
    if trial and kind == "story" and cursor == "0" and not rows:
        before = data.get("HasMoreBefore", False)
        if (str(data.get("TotalCount", 0)) != "0"
                or type(before) not in (bool, int) or before != 0):
            raise ProviderError("TIKTOK_RESPONSE_REJECTED")
    more = bool(data[key])
    next_cursor = data.get("MaxCursor" if kind == "story" else "cursor")
    if kind == "repost":
        next_cursor = int(checked_cursor(cursor)) + len(rows)
    if more:
        if not rows or next_cursor is None:
            raise ProviderError("TIKTOK_PAGINATION_STALLED")
        next_cursor = checked_cursor(next_cursor)
        if next_cursor == checked_cursor(cursor):
            raise ProviderError("TIKTOK_PAGINATION_STALLED")
    return rows, str(next_cursor or 0), more


def _check_http_response(response, url):
    # gallery-dl 1.32.19 returns NullResponse for a failed send with fatal=...
    if response.status_code == 900:
        raise ProviderError("TIKTOK_NETWORK_FAILED")
    if 300 <= response.status_code < 400:
        location = urlparse(response.headers.get("Location", ""))
        if location.path.startswith(("/login", "/verify", "/captcha", "/checkpoint")):
            raise ProviderError("TIKTOK_AUTH_REQUIRED")
    if response.history or response.url != url or 300 <= response.status_code < 400:
        raise ProviderError("TIKTOK_REDIRECT_REJECTED")
    body = response.text[:16384].lower()
    if not body.lstrip().startswith("{") and (
        "wafchallengeid" in body or "<title>please wait" in body
    ):
        raise ProviderError("TIKTOK_WAF_CHALLENGE")
    if response.status_code in (401, 403):
        raise ProviderError("TIKTOK_AUTH_REQUIRED")
    if response.status_code != 200 or not response.text.strip():
        return
    is_api = urlparse(url).path.startswith("/api/")
    # Captions and profile descriptions are user input, never challenge signals.
    if body.lstrip().startswith("{"):
        try:
            payload = json.loads(response.text)
        except ValueError:
            raise ProviderError("TIKTOK_RESPONSE_INVALID") from None
        body = " ".join(str(payload.get(key, "")) for key in (
            "statusMsg", "status_msg", "message", "error",
        )).lower()
    elif not is_api:
        marker = '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
        _, found, tail = response.text.partition(marker)
        if found:
            encoded, closing, _ = tail.partition("</script>")
            try:
                scope = json.loads(encoded)["__DEFAULT_SCOPE__"]
            except (ValueError, KeyError, TypeError):
                raise ProviderError("TIKTOK_RESPONSE_INVALID") from None
            keys = {"webapp.video-detail"} if "/video/" in url else {
                "webapp.user-detail", "webapp.app-context",
            }
            if closing and isinstance(scope, dict) and keys <= scope.keys():
                return
            raise ProviderError("TIKTOK_RESPONSE_INVALID")
    if any(token in body for token in (
        "verify to continue", "complete the puzzle", "verify you are human",
        "drag the slider", "captcha-verify-container", "captcha_required",
        "checkpoint_required", "two_factor_required", "login_required",
    )):
        raise ProviderError("TIKTOK_CAPTCHA_REQUIRED")
    if not is_api or not response.text.lstrip().startswith("{"):
        raise ProviderError("TIKTOK_RESPONSE_INVALID")


def _trial_user_detail(extractor, url, *, profile):
    # The pinned helper accepts missing/falsy status and some nonzero responses.
    # Validate before normalizing so absent text never becomes a profile edit.
    scope = extractor._extract_rehydration_data(
        url, has_keys=["webapp.user-detail", "webapp.app-context"]
    )
    detail = scope.get("webapp.user-detail") if isinstance(scope, dict) else None
    status = detail.get("statusCode") if isinstance(detail, dict) else None
    if type(status) is not int or status != 0 or str(detail.get("status_code", 0)) != "0":
        raise ProviderError("TIKTOK_PROVIDER_PROFILE_INVALID")
    info = detail.get("userInfo")
    user = info.get("user") if isinstance(info, dict) else None
    required = ("uniqueId", "nickname", "signature") if profile else ("uniqueId",)
    if not isinstance(user, dict) or any(not isinstance(user.get(key), str) for key in required):
        raise ProviderError("TIKTOK_PROVIDER_PROFILE_INVALID")
    return detail


def _validate_trial_rows(rows, kind, uid, name):
    # Normalization tolerates unresolved media for the legacy recovery queue.
    # Trial pages must be complete before the scheduler advances a cursor.
    for row in rows:
        if "imagePost" in row:
            album = row["imagePost"]
            if not isinstance(album, dict) or not isinstance(album.get("images"), list) or not album["images"]:
                raise ProviderError("TIKTOK_PROVIDER_PAGE_INVALID")
        created = row.get("createTime")
        author = row.get("author")
        if (type(created) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", str(created))
                or not isinstance(author, dict) or not isinstance(author.get("uniqueId"), str)
                or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.]{0,23}", author["uniqueId"])
                or author["uniqueId"].endswith(".")):
            raise ProviderError("TIKTOK_PROVIDER_PAGE_INVALID")
        if kind != "repost" and (str(author.get("id")) != uid or author["uniqueId"].lower() != name):
            raise ProviderError("TIKTOK_PROVIDER_PAGE_INVALID")


def fetch_page(request, transport=None, *, attempt=None, profile_trial=False, list_trial=False):
    from gallery_dl import config, extractor, output
    from gallery_dl.extractor import tiktok

    name, kind = request["username"], request["kind"]
    if (
        not re.fullmatch(r"[a-z0-9_][a-z0-9_.]{0,23}", name)
        or name.endswith(".")
        or kind not in ("post", "repost", "story", "profile", "like", "followers", "following")
    ):
        raise ProviderError("TIKTOK_REQUEST_INVALID")
    raw_cursor = checked_cursor(request.get("cursor", "0"))
    if list_trial and (transport is None or kind not in ("post", "story", "repost")
                       or request.get("itemId") is not None):
        raise ProviderError("TIKTOK_REQUEST_INVALID")
    trial = attempt is not None or list_trial or profile_trial
    if attempt is not None:
        if transport is not None or not isinstance(request["cookies"], dict):
            raise ProviderError("TIKTOK_FETCH_IDENTITY_INVALID")
        anonymous = not request["cookies"]
        attempt.check_identity(anonymous)
        if not anonymous and not any(request["cookies"].get(k) for k in ("sessionid", "sessionid_ss")):
            raise ProviderError("TIKTOK_AUTH_REQUIRED")
    if trial:
        if request.get("itemId") is not None:
            allowed_paths = [f"/@{name}/video/{identifier(request['itemId'])}"]
        else:
            allowed_paths = [f"/@{name}", f"/api/{kind}/item_list/"]
    config.clear()
    config.set(("extractor", "tiktok"), "cookies", request["cookies"])
    config.set(("extractor",), "cookies-update", False)
    config.set(("extractor",), "timeout", 20)
    config.set(("extractor",), "retries", 0 if trial else 1)
    ex = extractor.find(f"https://www.tiktok.com/@{name}/posts")
    # gallery-dl normally installs this adapter through its CLI Job. Its raw
    # diagnostics can contain private request data, so keep this logger silent.
    ex.log = output.LoggerAdapter(
        logging.Logger("tiktok-catalog", level=logging.CRITICAL + 1),
        SimpleNamespace(_logger_extra={}),
    )
    ex.initialize()
    if trial:
        # gallery-dl may attempt a challenge even with zero retries.
        def reject_challenge(_html):
            raise ProviderError("TIKTOK_WAF_CHALLENGE")

        ex._solve_challenge = reject_challenge
    ex.rehydration_data_cache = {}
    original = ex.request
    user_agent = (
        transport.page.evaluate("navigator.userAgent")
        if transport
        else ex.session.headers.get("User-Agent", "Mozilla/5.0")
    )
    ex.catalog_headers = {
        "User-Agent": user_agent,
        "Referer": "https://www.tiktok.com/",
    }

    post_list_requested = False

    def readonly(url, *args, **kwargs):
        nonlocal post_list_requested
        parsed = urlparse(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "www.tiktok.com"
            or kwargs.get("method", "GET").upper() != "GET"
        ):
            raise ProviderError("TIKTOK_READ_GUARD_REJECTED")
        if not (
            parsed.path.startswith("/@")
            or parsed.path
            in (
                "/api/post/item_list/",
                "/api/repost/item_list/",
                "/api/story/item_list/",
                "/api/favorite/item_list/",
            )
        ):
            raise ProviderError("TIKTOK_READ_GUARD_REJECTED")
        if POST_REQUEST_GAP_MS and parsed.path == "/api/post/item_list/":
            if post_list_requested:
                # gallery-dl can retry invalid JSON before the scheduler is notified.
                raise ProviderError("TIKTOK_RESPONSE_INVALID")
            post_list_requested = True
        kwargs["allow_redirects"] = False
        if trial:
            if (args or parsed.netloc != "www.tiktok.com" or parsed.params or parsed.fragment
                    or not allowed_paths or parsed.path != allowed_paths[0]):
                raise ProviderError("TIKTOK_READ_GUARD_REJECTED")
            allowed_paths.pop(0)
        if attempt is not None:
            # Return 429 to our scheduler instead of gallery-dl's internal handler.
            kwargs.update(retries=0, fatal=...)
            attempt.before_request(anonymous)
        response = (
            transport.request(url) if transport else original(url, *args, **kwargs)
        )
        if response.status_code == 429:
            error=ProviderError("TIKTOK_RATE_LIMITED")
            try:error.retry_after=max(1,min(604800,int(float(getattr(response,"headers",{}).get("Retry-After") or 60))))
            except (ValueError,TypeError):error.retry_after=60
            raise error
        if trial:
            _check_http_response(response, url)
        if response.status_code != 200:
            raise ProviderError("TIKTOK_HTTP_REJECTED")
        if not response.text.strip():
            error = ProviderError("TIKTOK_EMPTY_RESPONSE")
            trace = getattr(response, "post_trace", None)
            if trace:
                error.post_trace = dict(trace, stage="provider_empty", providerChars=len(response.text))
            raise error
        return response

    ex.request = readonly
    if request.get("itemId"):
        iid = identifier(request["itemId"])
        detail = ex._extract_rehydration_data(
            f"https://www.tiktok.com/@{name}/video/{iid}"
        )["webapp.video-detail"]
        if str(detail.get("statusCode")) != "0":
            raise ProviderError("TIKTOK_ITEM_UNAVAILABLE")
        item = normalize(detail["itemInfo"]["itemStruct"], ex)
        if item["id"] != iid:
            raise ProviderError("TIKTOK_ITEM_IDENTITY_INVALID")
        return {"version": 1, "items": [item]}
    profile_url = f"https://www.tiktok.com/@{name}"
    if trial:
        detail = _trial_user_detail(ex, profile_url, profile=kind == "profile")
    else:
        detail = ex._extract_rehydration_data_user(profile_url)
    user_info = detail["userInfo"]
    profile = user_info["user"]
    if trial and str(profile.get("uniqueId", "")).lower() != name:
        raise ProviderError("TIKTOK_PROVIDER_IDENTITY_INVALID")
    uid = identifier(profile.get("id"))
    sec_uid = profile.get("secUid")
    if not isinstance(sec_uid, str) or not sec_uid:
        raise ProviderError("TIKTOK_SECUID_MISSING")
    result = {
        "version": 1,
        "userId": uid,
        "username": name,
        "kind": kind,
        "items": [],
        "cursor": "0",
        "hasMore": False,
    }
    if kind in ("followers", "following"):
        if __package__:
            from .catalog_relationships import fetch_relationship_scan
        else:
            from catalog_relationships import fetch_relationship_scan
        if not transport:
            raise ProviderError("TIKTOK_RELATIONSHIP_BROWSER_REQUIRED")
        if str(profile.get("uniqueId", "")).lower() != name:
            raise ProviderError("TIKTOK_RELATIONSHIP_TARGET_CHANGED")
        return fetch_relationship_scan(transport, profile, detail["userInfo"], kind)
    if kind in ("profile", "post", "like") and str(profile.get("uniqueId", "")).lower() == name:
        observed = official_counts(user_info)
        if observed:
            result["officialCounts"] = observed
    if kind == "profile":
        avatar = media_url(
            profile.get("avatarLarger")
            or profile.get("avatarMedium")
            or profile.get("avatarThumb")
        )
        result["profile"] = {
            "id": uid,
            "username": profile.get("uniqueId", name),
            "nickname": str(profile.get("nickname") or ""),
            "bio": str(profile.get("signature") or ""),
            "avatarKey": urlparse(avatar).path,
        }
        result["avatar"] = avatar
        return result
    classes = {
        "post": tiktok.TiktokPostItemListRequest,
        "repost": tiktok.TiktokRepostItemListRequest,
        "story": tiktok.TiktokStoryItemListRequest,
        "like": tiktok.TiktokFavoriteItemListRequest,
    }
    req = classes[kind]() if kind == "story" else classes[kind](None)
    query = {"count": "20"}
    if kind == "story":
        query.update(authorId=uid, loadBackward="false")
    else:
        query.update(
            secUid=sec_uid, post_item_list_request_type="0", needPinnedItemIds="false"
        )
    cursor_type = req.cursor_type(query)
    cursor = cursor_type()
    cursor.cursor = int(raw_cursor)
    data, _ = req._request_data(ex, cursor, query)
    rows, next_cursor, more = checked_page(data, kind, raw_cursor, trial=trial)
    if trial:
        _validate_trial_rows(rows, kind, uid, name)
    items = normalize_page(rows, ex)
    if trial and any(item.get("unresolvedReason") for item in items):
        raise ProviderError("TIKTOK_PROVIDER_PAGE_INVALID")
    result.update(items=items, cursor=next_cursor, hasMore=more)
    if kind == "like":
        if type(profile.get("openFavorite")) is bool:
            result["publicLikes"] = profile["openFavorite"]
        elif rows:
            result["publicLikes"] = True
    return result


def main():
    logging.disable(logging.CRITICAL)
    try:
        request = json.load(sys.stdin)
        with contextlib.redirect_stdout(sys.stderr):
            if request.get("browser"):
                from catalog_browser import BrowserTransport

                transport = BrowserTransport(request["username"], request["cookies"])
                try:
                    result = fetch_page(request, transport)
                finally:
                    transport.close()
            else:
                result = fetch_page(request)
        json.dump(result, sys.stdout)
    except Exception as error:
        reason = (
            str(error)
            if re.fullmatch(r"TIKTOK_[A-Z0-9_]+", str(error))
            else "TIKTOK_PROVIDER_FAILED"
        )
        json.dump({"error": reason}, sys.stdout)
        sys.exit(1)


if __name__ == "__main__":
    main()
