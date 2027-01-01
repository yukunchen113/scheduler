import threading
import time
from unittest.mock import patch

import httpx
import pytest
from notion_client import Client
from notion_client.errors import APIErrorCode, APIResponseError

from plex.notion_api.page import RateLimitedNotionClient


def _make_api_error(
    status: int, code: str, retry_after: str = None
) -> APIResponseError:
    headers = {}
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    req = httpx.Request("GET", "https://api.notion.com/v1/blocks/test")
    resp = httpx.Response(status, headers=headers, request=req, text="rate limited")
    return APIResponseError(resp, "You have been rate limited.", code)


def test_rate_limited_client_retries_429_with_retry_after():
    client = RateLimitedNotionClient(
        auth="test-token",
        min_request_interval=0.01,
        max_retries=3,
        base_backoff=0.01,
    )
    calls = {"count": 0}

    def fake_request(self, path, method, query=None, body=None, auth=None):
        calls["count"] += 1
        if calls["count"] == 1:
            raise _make_api_error(429, APIErrorCode.RateLimited, retry_after="0.05")
        return {"ok": True}

    with patch.object(Client, "request", fake_request):
        start = time.monotonic()
        res = client.request("blocks/123", "GET")
        elapsed = time.monotonic() - start

    assert res == {"ok": True}
    assert calls["count"] == 2
    assert elapsed >= 0.04


def test_rate_limited_client_retries_429_without_retry_after():
    client = RateLimitedNotionClient(
        auth="test-token",
        min_request_interval=0.01,
        max_retries=2,
        base_backoff=0.02,
    )
    calls = {"count": 0}

    def fake_request(self, path, method, query=None, body=None, auth=None):
        calls["count"] += 1
        if calls["count"] <= 2:
            raise _make_api_error(429, APIErrorCode.RateLimited)
        return {"ok": True}

    with patch.object(Client, "request", fake_request):
        res = client.request("blocks/123", "GET")

    assert res == {"ok": True}
    assert calls["count"] == 3


def test_rate_limited_client_raises_after_max_retries():
    client = RateLimitedNotionClient(
        auth="test-token",
        min_request_interval=0.005,
        max_retries=2,
        base_backoff=0.005,
    )
    calls = {"count": 0}

    def fake_request(self, path, method, query=None, body=None, auth=None):
        calls["count"] += 1
        raise _make_api_error(429, APIErrorCode.RateLimited, retry_after="0.005")

    with patch.object(Client, "request", fake_request):
        with pytest.raises(APIResponseError):
            client.request("blocks/123", "GET")

    assert calls["count"] == 3  # 1 initial + 2 retries


def test_rate_limited_client_does_not_retry_non_429():
    client = RateLimitedNotionClient(
        auth="test-token",
        min_request_interval=0.005,
        max_retries=3,
        base_backoff=0.005,
    )
    calls = {"count": 0}

    def fake_request(self, path, method, query=None, body=None, auth=None):
        calls["count"] += 1
        raise _make_api_error(401, APIErrorCode.Unauthorized)

    with patch.object(Client, "request", fake_request):
        with pytest.raises(APIResponseError):
            client.request("blocks/123", "GET")

    assert calls["count"] == 1


def test_rate_limited_client_paces_concurrent_threads():
    client = RateLimitedNotionClient(
        auth="test-token",
        min_request_interval=0.03,
        max_retries=1,
        base_backoff=0.01,
    )
    timestamps = []
    ts_lock = threading.Lock()

    def fake_request(self, path, method, query=None, body=None, auth=None):
        with ts_lock:
            timestamps.append(time.monotonic())
        return {"ok": True}

    def worker():
        client.request("blocks/123", "GET")

    with patch.object(Client, "request", fake_request):
        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    assert len(timestamps) == 4
    timestamps.sort()
    # 4 requests paced at 0.03s apart -> at least ~0.08s total span
    assert (timestamps[-1] - timestamps[0]) >= 0.08
