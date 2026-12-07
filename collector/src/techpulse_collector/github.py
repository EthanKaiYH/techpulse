"""GitHub REST API 客户端：串行、限预算、区分限流/权限/404/超时/5xx。

- 每轮预算包含首次请求和重试；每个 HTTP 请求（含重定向跟随与重试）都计数。
- 限流（429 / 余量为 0 的 403 / 带 Retry-After 的 403 / 响应体 message 明确提示
  二级限流的 403）：返回 rate_limited 并给出冷却截止；调用方必须持久化
  github_not_before 并停止本轮后续 GitHub 请求。
- 鉴权或权限类 403/401 单独归类为 forbidden。
- 网络错误与 5xx 每资源最多 3 次尝试，之间做有界退避；预算不足时停止重试。
- 重定向只跟随 api.github.com 的受信任目标。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

DEFAULT_BASE_URL = "https://api.github.com"
DEFAULT_TIMEOUT = 15.0
MAX_ATTEMPTS_PER_RESOURCE = 3
MAX_REDIRECTS = 3
MIN_SECONDARY_COOLDOWN = 60
BACKOFF_BASE_SECONDS = 2
# 仅响应体明确提示的二级限流：GitHub 官方 message 固定包含该短语。
# 见 https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api
SECONDARY_RATE_LIMIT_MARKER = "secondary rate limit"


@dataclass
class RepoResult:
    key: str  # 请求的 owner/repo（小写）
    outcome: str  # ok | not_found | rate_limited | forbidden | unavailable | error | deferred
    data: dict | None = None  # outcome=ok 时的 API 响应
    until: int | None = None  # rate_limited：冷却截止（unix 秒）
    error_type: str | None = None
    message: str | None = None
    http_status: int | None = None


class GitHubClient:
    def __init__(
        self,
        token: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        transport: httpx.BaseTransport | None = None,
        budget: int | None = None,
        now_fn=time.time,
        sleep_fn=time.sleep,
    ):
        headers = {
            "User-Agent": "techpulse-collector/0.2",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.Client(
            base_url=base_url,
            timeout=timeout,
            transport=transport,
            headers=headers,
            follow_redirects=False,
        )
        # 重定向只信任同一 API 主机（生产即 api.github.com）
        self._trusted_redirect_host = (
            urlparse(base_url).netloc.lower() or "api.github.com"
        )
        self.budget = budget
        self.requests_used = 0
        # 本轮观测到的限流冷却截止（含成功响应余量归零的情形）
        self.rate_limited_until: int | None = None
        self._now_fn = now_fn
        self._sleep_fn = sleep_fn

    def close(self) -> None:
        self._client.close()

    @property
    def remaining_budget(self) -> int | None:
        if self.budget is None:
            return None
        return max(0, self.budget - self.requests_used)

    # ---- 低层请求 ----

    def _spend(self) -> bool:
        """占用一次请求预算。"""
        if self.budget is not None and self.requests_used >= self.budget:
            return False
        self.requests_used += 1
        return True

    @staticmethod
    def _header_int(resp: httpx.Response, name: str) -> int | None:
        raw = resp.headers.get(name)
        if raw is None:
            return None
        try:
            return int(float(raw))
        except ValueError:
            return None

    @staticmethod
    def _body_message(resp: httpx.Response) -> str | None:
        """安全提取 JSON 响应体的 message 字段；解析失败或非字典返回 None。"""
        try:
            data = resp.json()
        except ValueError:
            return None
        if isinstance(data, dict) and isinstance(data.get("message"), str):
            return data["message"]
        return None

    def _single_exchange(self, key: str) -> RepoResult | None:
        """执行一次「请求 + 受信任重定向」链。返回终态 RepoResult；
        返回 None 表示可重试的暂时性错误（网络/5xx），错误信息放在
        self._last_transient。"""
        path = f"/repos/{key}"
        for _ in range(MAX_REDIRECTS + 1):
            if not self._spend():
                self._last_transient = ("budget_exhausted", "预算耗尽，停止请求")
                return RepoResult(key=key, outcome="deferred", error_type="budget_exhausted")
            try:
                resp = self._client.get(path)
            except httpx.TimeoutException as exc:
                self._last_transient = ("timeout", type(exc).__name__)
                return None
            except httpx.HTTPError as exc:
                self._last_transient = ("network", type(exc).__name__)
                return None

            # 重定向：只跟随受信任目标
            if resp.status_code in (301, 302, 307, 308):
                location = resp.headers.get("Location", "")
                host = urlparse(location).netloc.lower()
                if host != self._trusted_redirect_host:
                    return RepoResult(
                        key=key,
                        outcome="error",
                        error_type="untrusted_redirect",
                        message=f"重定向目标不受信任：{host or '(空)'}",
                        http_status=resp.status_code,
                    )
                if location.startswith("//"):
                    location = "https:" + location
                path = location
                continue

            remaining = self._header_int(resp, "x-ratelimit-remaining")
            reset = self._header_int(resp, "x-ratelimit-reset")
            retry_after = self._header_int(resp, "retry-after")

            if resp.status_code == 200:
                # 成功但余量归零：记录冷却，本轮不再发后续请求
                if remaining == 0 and reset:
                    self._note_cooldown(reset)
                try:
                    data = resp.json()
                except ValueError:
                    return RepoResult(
                        key=key, outcome="error", error_type="parse",
                        message="200 响应解析失败", http_status=200,
                    )
                return RepoResult(key=key, outcome="ok", data=data, http_status=200)

            if resp.status_code == 404 or resp.status_code == 410:
                return RepoResult(
                    key=key, outcome="not_found",
                    error_type="not_found", http_status=resp.status_code,
                )

            if resp.status_code == 429:
                until = None
                if retry_after:
                    until = self._now_fn() + retry_after
                elif reset:
                    until = reset
                if until is None:
                    until = self._now_fn() + MIN_SECONDARY_COOLDOWN
                self._note_cooldown(until)
                return RepoResult(
                    key=key, outcome="rate_limited", until=until,
                    error_type="rate_limited", http_status=429,
                )

            if resp.status_code == 403 or resp.status_code == 401:
                if remaining == 0 or retry_after is not None:
                    # 主限流或二级限流
                    if retry_after:
                        until = max(
                            self._now_fn() + retry_after,
                            self._now_fn() + MIN_SECONDARY_COOLDOWN,
                        )
                    elif reset:
                        until = reset
                    else:
                        until = self._now_fn() + MIN_SECONDARY_COOLDOWN
                    self._note_cooldown(until)
                    return RepoResult(
                        key=key, outcome="rate_limited", until=until,
                        error_type="rate_limited", http_status=resp.status_code,
                    )
                if resp.status_code == 403:
                    body_msg = self._body_message(resp)
                    if body_msg and SECONDARY_RATE_LIMIT_MARKER in body_msg.lower():
                        # 响应体明确提示二级限流：主配额仍有余量、无 Retry-After，
                        # 官方规则下无可靠等待时间，按至少 60 秒冷却处理
                        until = self._now_fn() + MIN_SECONDARY_COOLDOWN
                        self._note_cooldown(until)
                        return RepoResult(
                            key=key, outcome="rate_limited", until=until,
                            error_type="rate_limited", http_status=403,
                            message="响应体提示二级限流（主配额有余量且无 Retry-After）",
                        )
                return RepoResult(
                    key=key, outcome="forbidden",
                    error_type="forbidden",
                    message=f"HTTP {resp.status_code}：鉴权或权限类拒绝",
                    http_status=resp.status_code,
                )

            if 500 <= resp.status_code < 600:
                self._last_transient = (
                    "http_5xx",
                    f"HTTP {resp.status_code}",
                )
                return None

            return RepoResult(
                key=key, outcome="error", error_type="http_error",
                message=f"HTTP {resp.status_code}", http_status=resp.status_code,
            )
        return RepoResult(
            key=key, outcome="error", error_type="too_many_redirects",
            message=f"超过 {MAX_REDIRECTS} 次重定向", http_status=None,
        )

    def _note_cooldown(self, until: int) -> None:
        if self.rate_limited_until is None or until > self.rate_limited_until:
            self.rate_limited_until = int(until)

    # ---- 对外接口 ----

    def get_repo(self, key: str) -> RepoResult:
        """GET /repos/{owner}/{repo}。串行调用方保证同时只有一个请求在途。"""
        self._last_transient: tuple[str, str] | None = None
        attempts = 0
        while attempts < MAX_ATTEMPTS_PER_RESOURCE:
            result = self._single_exchange(key)
            attempts += 1
            if result is not None:
                return result
            transient = getattr(self, "_last_transient", None)
            if transient and transient[0] == "budget_exhausted":
                return RepoResult(
                    key=key, outcome="deferred",
                    error_type="budget_exhausted", message=transient[1],
                )
            if attempts < MAX_ATTEMPTS_PER_RESOURCE:
                # 预算足够才做退避重试
                if self.budget is None or self.requests_used < self.budget:
                    self._sleep_fn(min(BACKOFF_BASE_SECONDS**attempts, 8))
        transient = getattr(self, "_last_transient", None) or ("unknown", "未知错误")
        return RepoResult(
            key=key,
            outcome="unavailable",
            error_type=transient[0],
            message=f"{MAX_ATTEMPTS_PER_RESOURCE} 次尝试后仍失败（{transient[1]}）",
        )
