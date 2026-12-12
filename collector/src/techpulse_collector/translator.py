"""简介中文翻译：OpenAI 兼容 chat 接口，逐仓库补 description_zh。

- 独立于 GitHub 预算；LLM 预算 TECHPULSE_LLM_BUDGET（默认 50 次/轮）。
- 未配置 key 或预算耗尽时跳过；单条失败记录后继续，不影响采集轮次状态。
- 翻译结果入库缓存：已翻译的仓库不再重复请求。
"""

from __future__ import annotations

import time

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import GithubRepo

TRANSLATE_SYSTEM_PROMPT = (
    "你是技术文档翻译。把 GitHub 仓库描述翻译成简体中文："
    "保留专有名词、库名、产品名原文；语言自然简洁；只输出译文，不要任何解释或引号。"
)


class LLMClient:
    """OpenAI 兼容 chat completions 最小客户端（httpx 同步）。"""

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        *,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("LLM API key 未配置")
        self.model = model
        self.total_tokens = None
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
            transport=transport,
        )

    def chat(self, prompt: str) -> str:
        return self._chat(TRANSLATE_SYSTEM_PROMPT, prompt)

    def chat_json(self, system: str, prompt: str) -> dict:
        import json

        payload = json.loads(self._chat(system, prompt, response_format={"type": "json_object"}))
        if not isinstance(payload, dict):
            raise ValueError("LLM 响应必须是 JSON 对象")
        return payload

    def _chat(self, system: str, prompt: str, **options) -> str:
        resp = self._client.post(
            "/chat/completions",
            json={
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.2,
                **options,
            },
        )
        resp.raise_for_status()
        data = resp.json()
        usage = data.get("usage")
        tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
        if isinstance(tokens, int) and tokens >= 0:
            self.total_tokens = (self.total_tokens or 0) + tokens
        content = data["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            raise ValueError("LLM 响应缺少文本内容")
        text = content.strip()
        if not text:
            raise ValueError("LLM 返回空译文")
        return text

    def close(self) -> None:
        self._client.close()


def translate_phase(
    session: Session,
    llm: LLMClient,
    budget: int,
    *,
    sleep_fn=time.sleep,
    pause_seconds: float = 0.2,
) -> dict:
    """对未翻译仓库逐个调用 LLM 补 description_zh。

    返回统计：translated / failed / remaining（预算外未处理数）。
    """
    rows = session.execute(
        select(GithubRepo).where(
            GithubRepo.description_zh.is_(None),
            GithubRepo.description.is_not(None),
            func.trim(GithubRepo.description) != "",
        )
    ).scalars().all()

    translated = failed = 0
    remaining = 0
    for i, repo in enumerate(rows):
        if i >= budget:
            remaining += 1
            continue
        try:
            repo.description_zh = llm.chat(repo.description or "")
            session.commit()
            translated += 1
        except Exception as exc:  # noqa: BLE001 单条失败记录后继续
            session.rollback()
            failed += 1
            print(f"translate failed repo={repo.id}: {type(exc).__name__}: {exc}")
        if i + 1 < min(len(rows), budget):
            sleep_fn(pause_seconds)
    return {
        "translated": translated,
        "failed": failed,
        "remaining": remaining,
        "pending": len(rows),
    }
