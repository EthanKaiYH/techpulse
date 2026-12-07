"""HN 客户端离线测试：列表、详情、null item、并发取详情、错误分类。"""

from __future__ import annotations

import httpx
import pytest

from techpulse_collector.hn import HnClient, HnError


def make_client(items: dict, top: list[int], new: list[int], fail_ids=(), fail_status=500):
    """构造一个 MockTransport 驱动的 HnClient。

    fail_ids 中的 item 请求返回 fail_status，模拟单条详情失败。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v0/topstories.json":
            return httpx.Response(200, json=top)
        if path == "/v0/newstories.json":
            return httpx.Response(200, json=new)
        if path.startswith("/v0/item/"):
            raw = path.rsplit("/", 1)[1].removesuffix(".json")
            item_id = int(raw)
            if item_id in fail_ids:
                return httpx.Response(fail_status)
            data = items.get(item_id)
            if data is None:
                # HN 对缺失 item 返回字面量 null
                return httpx.Response(
                    200, content=b"null", headers={"content-type": "application/json"}
                )
            return httpx.Response(200, json=data)
        return httpx.Response(404)

    return HnClient(base_url="https://hn.test/v0", transport=httpx.MockTransport(handler))


def story(item_id: int, **overrides) -> dict:
    base = {
        "id": item_id,
        "type": "story",
        "by": "alice",
        "time": 1_764_000_000,
        "title": f"Story {item_id}",
        "url": "https://example.com/a",
        "text": None,
        "score": 10,
        "descendants": 2,
    }
    base.update(overrides)
    return base


def test_list_ids_top_and_new():
    c = make_client({}, top=[3, 1], new=[1, 2, 3])
    try:
        assert c.list_ids("top") == [3, 1]
        assert c.list_ids("new") == [1, 2, 3]
        with pytest.raises(ValueError):
            c.list_ids("best")
    finally:
        c.close()


def test_item_missing_returns_none():
    c = make_client({}, top=[], new=[])
    try:
        assert c.item(999) is None
    finally:
        c.close()


def test_item_error_classification():
    c = make_client({}, top=[], new=[], fail_ids={5})
    try:
        with pytest.raises(HnError) as ei:
            c.item(5)
        assert ei.value.error_type == "http_error"
    finally:
        c.close()


def test_network_error():
    def handler(request):
        raise httpx.ConnectError("boom", request=request)

    c = HnClient(base_url="https://hn.test/v0", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(HnError) as ei:
            c.list_ids("top")
        assert ei.value.error_type == "network"
    finally:
        c.close()


def test_timeout_error():
    def handler(request):
        raise httpx.ConnectTimeout("slow", request=request)

    c = HnClient(base_url="https://hn.test/v0", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(HnError) as ei:
            c.item(1)
        assert ei.value.error_type == "timeout"
    finally:
        c.close()


def test_fetch_items_concurrent_mixed():
    items = {1: story(1), 2: story(2, title="has <b>html</b>", text="<i>x</i>")}
    c = make_client(items, top=[], new=[], fail_ids={3})
    try:
        got, errors = c.fetch_items([1, 2, 3], concurrency=5)
        assert got[1]["id"] == 1
        assert got[2]["text"] == "<i>x</i>"
        assert got.keys() >= {1, 2}
        assert 3 in errors
        assert isinstance(errors[3], HnError)
    finally:
        c.close()


def test_fetch_items_empty():
    c = make_client({}, top=[], new=[])
    try:
        got, errors = c.fetch_items([], concurrency=5)
        assert got == {} and errors == {}
    finally:
        c.close()
