"""GitHub 客户端离线测试：限流、权限、404、5xx 重试、超时、预算、重定向、时钟可控。"""

from __future__ import annotations

import httpx
import pytest

from techpulse_collector.github import (
    BACKOFF_BASE_SECONDS,
    GitHubClient,
    MAX_ATTEMPTS_PER_RESOURCE,
)

NOW = 1_764_000_000  # 固定“当前时间”


def repo_payload(repo_id=101, full_name="Foo/Bar", stars=10, forks=2):
    return {
        "id": repo_id,
        "full_name": full_name,
        "html_url": f"https://github.com/{full_name}",
        "language": "Rust",
        "description": "desc & <tag>",
        "topics": ["demo"],
        "stargazers_count": stars,
        "forks_count": forks,
        "private": False,
    }


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


def make_client(handler, budget=None, clock=None):
    clock = clock or Clock()
    sleeps: list[float] = []
    client = GitHubClient(
        base_url="https://api.test",
        transport=httpx.MockTransport(handler),
        budget=budget,
        now_fn=clock,
        sleep_fn=sleeps.append,
    )
    return client, clock, sleeps


def test_ok_parses_payload():
    def handler(request):
        assert request.url.path == "/repos/foo/bar"
        assert request.headers["User-Agent"].startswith("techpulse-collector")
        return httpx.Response(200, json=repo_payload())

    client, _, _ = make_client(handler)
    try:
        result = client.get_repo("foo/bar")
    finally:
        client.close()
    assert result.outcome == "ok"
    assert result.data["id"] == 101
    assert result.data["full_name"] == "Foo/Bar"
    assert client.requests_used == 1


def test_not_found():
    def handler(request):
        return httpx.Response(404, json={"message": "Not Found"})

    client, _, _ = make_client(handler)
    try:
        result = client.get_repo("foo/missing")
    finally:
        client.close()
    assert result.outcome == "not_found"
    assert result.http_status == 404
    assert client.requests_used == 1  # 404 不重试


def test_rate_limited_429_with_retry_after():
    def handler(request):
        return httpx.Response(429, headers={"Retry-After": "120"})

    client, clock, _ = make_client(handler)
    try:
        result = client.get_repo("foo/bar")
    finally:
        client.close()
    assert result.outcome == "rate_limited"
    assert result.until == NOW + 120
    assert client.rate_limited_until == NOW + 120


def test_rate_limited_403_primary():
    """403 + x-ratelimit-remaining:0 → 主限流，冷却取 x-ratelimit-reset。"""

    def handler(request):
        return httpx.Response(
            403,
            headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(NOW + 3600)},
        )

    client, _, _ = make_client(handler)
    try:
        result = client.get_repo("foo/bar")
    finally:
        client.close()
    assert result.outcome == "rate_limited"
    assert result.until == NOW + 3600


def test_rate_limited_403_secondary():
    """403 + Retry-After（二级限流），至少冷却 60 秒。"""

    def handler(request):
        return httpx.Response(403, headers={"Retry-After": "5"})

    client, _, _ = make_client(handler)
    try:
        result = client.get_repo("foo/bar")
    finally:
        client.close()
    assert result.outcome == "rate_limited"
    assert result.until >= NOW + 60  # Retry-After 5s 不足，取 60s 下限


def test_rate_limited_403_secondary_by_body_message():
    """403 + 主配额余量>0 + 无 Retry-After，响应体 message 明确提示二级限流
    → 按限流处理，无可靠等待时间时冷却至少 60 秒。"""

    def handler(request):
        return httpx.Response(
            403,
            headers={"x-ratelimit-remaining": "42"},
            json={
                "message": "You have exceeded a secondary rate limit. "
                "Please wait a few minutes before you try again."
            },
        )

    client, _, _ = make_client(handler)
    try:
        result = client.get_repo("foo/bar")
    finally:
        client.close()
    assert result.outcome == "rate_limited"
    assert result.until == NOW + 60
    assert client.rate_limited_until == NOW + 60
    assert result.error_type == "rate_limited"


def test_rate_limited_403_secondary_body_case_insensitive():
    """message 大小写不敏感匹配二级限流标记。"""

    def handler(request):
        return httpx.Response(
            403,
            headers={"x-ratelimit-remaining": "10"},
            json={"message": "Secondary Rate Limit triggered. Try again later."},
        )

    client, _, _ = make_client(handler)
    try:
        result = client.get_repo("foo/bar")
    finally:
        client.close()
    assert result.outcome == "rate_limited"
    assert result.until >= NOW + 60


def test_forbidden_403_with_other_body_message():
    """403 + 余量>0 + 无 Retry-After，message 未明确提示二级限流 → 仍按权限拒绝。"""

    def handler(request):
        return httpx.Response(
            403,
            headers={"x-ratelimit-remaining": "42"},
            json={"message": "Resource not accessible by personal access token"},
        )

    client, _, _ = make_client(handler)
    try:
        result = client.get_repo("foo/bar")
    finally:
        client.close()
    assert result.outcome == "forbidden"
    assert client.rate_limited_until is None


def test_forbidden_403_with_unparseable_body():
    """403 + 余量>0，响应体不是 JSON → 不猜限流，按权限拒绝。"""

    def handler(request):
        return httpx.Response(
            403, headers={"x-ratelimit-remaining": "42"}, content=b"<html>blocked</html>"
        )

    client, _, _ = make_client(handler)
    try:
        result = client.get_repo("foo/bar")
    finally:
        client.close()
    assert result.outcome == "forbidden"
    assert client.rate_limited_until is None


def test_forbidden_auth_403():
    def handler(request):
        return httpx.Response(
            403, headers={"x-ratelimit-remaining": "50"}, json={"message": "blocked"}
        )

    client, _, _ = make_client(handler)
    try:
        result = client.get_repo("foo/bar")
    finally:
        client.close()
    assert result.outcome == "forbidden"
    assert client.rate_limited_until is None


def test_forbidden_401():
    def handler(request):
        return httpx.Response(401)

    client, _, _ = make_client(handler)
    try:
        assert client.get_repo("foo/bar").outcome == "forbidden"
    finally:
        client.close()


def test_5xx_retries_then_success():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(502)
        return httpx.Response(200, json=repo_payload())

    client, _, sleeps = make_client(handler)
    try:
        result = client.get_repo("foo/bar")
    finally:
        client.close()
    assert result.outcome == "ok"
    assert client.requests_used == 3
    # 有界退避：2s、4s
    assert sleeps == [BACKOFF_BASE_SECONDS, BACKOFF_BASE_SECONDS**2]


def test_5xx_retries_exhausted():
    def handler(request):
        return httpx.Response(500)

    client, _, _ = make_client(handler)
    try:
        result = client.get_repo("foo/bar")
    finally:
        client.close()
    assert result.outcome == "unavailable"
    assert result.error_type == "http_5xx"
    assert client.requests_used == MAX_ATTEMPTS_PER_RESOURCE


def test_timeout_retries_exhausted():
    def handler(request):
        raise httpx.ConnectTimeout("slow", request=request)

    client, _, _ = make_client(handler)
    try:
        result = client.get_repo("foo/bar")
    finally:
        client.close()
    assert result.outcome == "unavailable"
    assert result.error_type == "timeout"
    assert client.requests_used == MAX_ATTEMPTS_PER_RESOURCE


def test_budget_exhausted_before_request():
    def handler(request):  # pragma: no cover 不应到达
        raise AssertionError("预算耗尽后不应发请求")

    client, _, _ = make_client(handler, budget=0)
    try:
        result = client.get_repo("foo/bar")
    finally:
        client.close()
    assert result.outcome == "deferred"
    assert client.requests_used == 0


def test_budget_exhausted_mid_retries():
    def handler(request):
        return httpx.Response(500)

    client, _, _ = make_client(handler, budget=2)
    try:
        result = client.get_repo("foo/bar")
    finally:
        client.close()
    assert result.outcome == "deferred"
    assert client.requests_used == 2  # 预算内两次尝试耗尽


def test_budget_stops_second_resource():
    """预算 1：第一个资源成功后，第二个资源不发起请求。"""

    def handler(request):
        return httpx.Response(200, json=repo_payload())

    client, _, _ = make_client(handler, budget=1)
    try:
        r1 = client.get_repo("foo/bar")
        r2 = client.get_repo("baz/qux")
    finally:
        client.close()
    assert r1.outcome == "ok"
    assert r2.outcome == "deferred"
    assert client.requests_used == 1


def test_success_with_remaining_zero_sets_cooldown():
    def handler(request):
        return httpx.Response(
            200,
            json=repo_payload(),
            headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(NOW + 1800)},
        )

    client, _, _ = make_client(handler)
    try:
        result = client.get_repo("foo/bar")
    finally:
        client.close()
    assert result.outcome == "ok"  # 本次成功仍有效
    assert client.rate_limited_until == NOW + 1800


def test_trusted_redirect_followed():
    def handler(request):
        if request.url.path == "/repos/foo/bar":
            return httpx.Response(
                301, headers={"Location": "https://api.test/repos/foo/bar2"}
            )
        if request.url.path == "/repos/foo/bar2":
            return httpx.Response(200, json=repo_payload(full_name="Foo/Bar2"))
        raise AssertionError(request.url.path)

    client, _, _ = make_client(handler)
    try:
        result = client.get_repo("foo/bar")
    finally:
        client.close()
    assert result.outcome == "ok"
    assert result.data["full_name"] == "Foo/Bar2"
    assert client.requests_used == 2


def test_untrusted_redirect_rejected():
    def handler(request):
        return httpx.Response(302, headers={"Location": "https://evil.test/repos/x"})

    client, _, _ = make_client(handler)
    try:
        result = client.get_repo("foo/bar")
    finally:
        client.close()
    assert result.outcome == "error"
    assert result.error_type == "untrusted_redirect"


def test_token_header():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, json=repo_payload())

    clock = Clock()
    sleeps = []
    client = GitHubClient(
        base_url="https://api.test",
        transport=httpx.MockTransport(handler),
        token="secret-token",
        now_fn=clock,
        sleep_fn=sleeps.append,
    )
    try:
        client.get_repo("foo/bar")
    finally:
        client.close()
    assert seen["auth"] == "Bearer secret-token"
