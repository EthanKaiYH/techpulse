"""translator 离线测试：httpx MockTransport，不依赖网络。"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select, update

from techpulse_collector.models import GithubRepo
from techpulse_collector.storage import make_engine, make_session_factory
from techpulse_collector.translator import LLMClient, translate_phase


@pytest.fixture
def session(make_db):
    db_path = make_db("live")
    factory = make_session_factory(make_engine(db_path))
    with factory() as s:
        yield s


def seed_repo(session, repo_id: int, description: str | None) -> None:
    session.add(
        GithubRepo(
            id=repo_id,
            canonical_name=f"t/r{repo_id}",
            display_name=f"t/r{repo_id}",
            html_url=f"https://github.com/t/r{repo_id}",
            description=description,
            available=1,
        )
    )
    session.flush()


def make_llm(handler, model="test-model"):
    transport = httpx.MockTransport(handler)
    return LLMClient(
        api_key="test-key",
        base_url="https://llm.test/v1",
        model=model,
        transport=transport,
    )


def chat_response(text: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": text}}]},
        request=httpx.Request("POST", "https://llm.test/v1/chat/completions"),
    )


def test_translate_success_updates_rows(session):
    seed_repo(session, 1, description="A fast web framework")
    seed_repo(session, 2, description="A CLI tool for data")
    session.commit()

    seen_models = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json

        body = request.read()
        assert b"/chat/completions" in request.url.path.encode()
        seen_models.append(_json.loads(body)["model"])
        text = "一个快速的 Web 框架" if b"framework" in body else "一个数据处理 CLI 工具"
        return chat_response(text)

    stats = translate_phase(session, make_llm(handler), budget=10)

    assert stats["translated"] == 2
    assert stats["failed"] == 0
    assert stats["remaining"] == 0
    rows = session.execute(select(GithubRepo).order_by(GithubRepo.id)).scalars().all()
    assert rows[0].description_zh == "一个快速的 Web 框架"
    assert rows[1].description_zh == "一个数据处理 CLI 工具"
    assert seen_models == ["test-model", "test-model"]


def test_translate_skips_empty_and_translated(session):
    seed_repo(session, 1, description="Real description")
    seed_repo(session, 2, description=None)
    seed_repo(session, 3, description="   ")
    seed_repo(session, 4, description="Already translated")
    session.execute(
        update(GithubRepo).where(GithubRepo.id == 4).values(description_zh="已有中文")
    )
    session.commit()

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return chat_response("真实描述的中文")

    stats = translate_phase(session, make_llm(handler), budget=10)

    assert stats["pending"] == 1
    assert stats["translated"] == 1
    assert len(calls) == 1
    row4 = session.get(GithubRepo, 4)
    assert row4.description_zh == "已有中文"  # 未被覆盖


def test_translate_failure_continues(session):
    seed_repo(session, 1, description="Broken one")
    seed_repo(session, 2, description="Good one")
    session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        if b"Broken" in body:
            return httpx.Response(500, request=request)
        return chat_response("好的中文")

    stats = translate_phase(session, make_llm(handler), budget=10)

    assert stats["translated"] == 1
    assert stats["failed"] == 1
    assert session.get(GithubRepo, 1).description_zh is None
    assert session.get(GithubRepo, 2).description_zh == "好的中文"


def test_translate_budget_cap(session):
    for i in range(1, 4):
        seed_repo(session, i, description=f"repo {i}")
    session.commit()

    stats = translate_phase(
        session, make_llm(lambda req: chat_response("中文")), budget=2
    )

    assert stats["translated"] == 2
    assert stats["remaining"] == 1
    # 第三条保持未翻译，下轮续跑
    assert session.get(GithubRepo, 3).description_zh is None


def test_llm_client_requires_key():
    with pytest.raises(ValueError):
        LLMClient(api_key="", base_url="https://llm.test", model="m")


def test_llm_response_whitespace_stripped(session):
    seed_repo(session, 1, description="Spacing")
    session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        return chat_response('  "带引号的译文"  \n')

    stats = translate_phase(session, make_llm(handler), budget=5)
    assert stats["translated"] == 1
    assert session.get(GithubRepo, 1).description_zh == '"带引号的译文"'
