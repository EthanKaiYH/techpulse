"""HN 官方 Firebase API 客户端。

- 列表：GET /topstories.json、/newstories.json（New 取完整列表）
- 详情：GET /item/{id}.json（缺失返回 null）
- 单次请求失败抛 HnError；重试节奏由 pipeline 决定（落库后下轮续跑）。
- transport 可注入 httpx.MockTransport，供离线测试使用。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import httpx

DEFAULT_BASE_URL = "https://hacker-news.firebaseio.com/v0"
DEFAULT_TIMEOUT = 10.0


class HnError(Exception):
    """HN 请求失败（网络 / HTTP / 解析）。"""

    def __init__(self, error_type: str, message: str):
        super().__init__(f"{error_type}: {message}")
        self.error_type = error_type
        self.message = message


class HnClient:
    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        transport: httpx.BaseTransport | None = None,
    ):
        self._client = httpx.Client(
            base_url=base_url, timeout=timeout, transport=transport
        )

    def close(self) -> None:
        self._client.close()

    def _get_json(self, path: str):
        try:
            resp = self._client.get(path)
        except httpx.TimeoutException as exc:
            raise HnError("timeout", str(type(exc).__name__)) from exc
        except httpx.HTTPError as exc:
            raise HnError("network", str(type(exc).__name__)) from exc
        if resp.status_code != 200:
            raise HnError("http_error", f"HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError as exc:
            raise HnError("parse", "响应不是合法 JSON") from exc

    def list_ids(self, which: str) -> list[int]:
        """which = "top" | "new"；返回接口给的完整 ID 列表（裁剪由调用方做）。"""
        if which not in ("top", "new"):
            raise ValueError(f"未知列表：{which}")
        data = self._get_json(f"{which}stories.json")
        if not isinstance(data, list):
            raise HnError("parse", f"{which}stories 返回的不是列表")
        return [int(x) for x in data]

    def item(self, item_id: int) -> dict | None:
        """详情；item 不存在时接口返回 null → 这里返回 None。"""
        data = self._get_json(f"item/{int(item_id)}.json")
        if data is None:
            return None
        if not isinstance(data, dict):
            raise HnError("parse", f"item {item_id} 返回类型异常")
        return data

    def fetch_items(
        self, item_ids: list[int], concurrency: int = 5
    ) -> tuple[dict[int, dict | None], dict[int, HnError]]:
        """并发取详情（默认并发 5）。返回 (成功/None 的结果, 失败映射)。"""
        items: dict[int, dict | None] = {}
        errors: dict[int, HnError] = {}
        if not item_ids:
            return items, errors
        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
            futures = {pool.submit(self.item, i): i for i in item_ids}
            for future, item_id in futures.items():
                try:
                    items[item_id] = future.result()
                except HnError as exc:
                    errors[item_id] = exc
        return items, errors
