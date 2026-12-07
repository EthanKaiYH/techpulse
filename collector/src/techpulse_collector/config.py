"""Configuration read from environment variables.

- TECHPULSE_DB_PATH        (required) absolute SQLite file path, shared with Go.
- TECHPULSE_GITHUB_BUDGET  (optional) max GitHub HTTP requests per round, default 30.
                           --smoke caps the round at 8.
- TECHPULSE_GITHUB_TOKEN   (optional) GitHub token for the collector only.
- TECHPULSE_LISTEN_ADDR    (optional) Go API listen address, default 127.0.0.1:8091.
- TECHPULSE_LLM_API_KEY    (optional) enables Chinese description translation.
- TECHPULSE_LLM_BASE_URL   (optional) OpenAI-compatible base URL, default DeepSeek.
- TECHPULSE_LLM_MODEL      (optional) chat model name, default deepseek-chat.
- TECHPULSE_LLM_BUDGET     (optional) max LLM calls per round, default 50.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_GITHUB_BUDGET = 30
SMOKE_GITHUB_BUDGET_CAP = 8
DEFAULT_HN_CONCURRENCY = 5
DEFAULT_LLM_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_LLM_MODEL = "deepseek-chat"
DEFAULT_LLM_BUDGET = 50


class ConfigError(Exception):
    pass


@dataclass
class Settings:
    db_path: Path
    github_budget: int = DEFAULT_GITHUB_BUDGET
    github_token: str | None = None
    listen_addr: str = "127.0.0.1:8091"
    hn_concurrency: int = DEFAULT_HN_CONCURRENCY
    llm_api_key: str | None = None
    llm_base_url: str = DEFAULT_LLM_BASE_URL
    llm_model: str = DEFAULT_LLM_MODEL
    llm_budget: int = DEFAULT_LLM_BUDGET
    smoke: bool = False
    extra_item_id: int | None = field(default=None)
    smtp_host: str = "smtp.163.com"
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_password: str = ""
    digest_to: str = ""
    digest_cc: str = ""
    digest_llm_budget: int = 60
    digest_github_budget: int = 30

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None, **overrides) -> "Settings":
        env = dict(os.environ if env is None else env)
        raw = env.get("TECHPULSE_DB_PATH", "").strip()
        if not raw:
            raise ConfigError(
                "TECHPULSE_DB_PATH 未设置：需要一个 SQLite 数据库文件的绝对路径"
            )
        db_path = Path(raw)
        if not db_path.is_absolute():
            db_path = Path.cwd() / db_path

        raw_budget = env.get("TECHPULSE_GITHUB_BUDGET", "").strip()
        budget = DEFAULT_GITHUB_BUDGET
        if raw_budget:
            try:
                budget = int(raw_budget)
            except ValueError as exc:
                raise ConfigError(
                    f"TECHPULSE_GITHUB_BUDGET 必须是整数，当前值：{raw_budget!r}"
                ) from exc
            if budget < 0:
                raise ConfigError("TECHPULSE_GITHUB_BUDGET 不能为负数")

        token = env.get("TECHPULSE_GITHUB_TOKEN", "").strip() or None

        llm_budget = DEFAULT_LLM_BUDGET
        raw_llm_budget = env.get("TECHPULSE_LLM_BUDGET", "").strip()
        if raw_llm_budget:
            try:
                llm_budget = int(raw_llm_budget)
            except ValueError as exc:
                raise ConfigError(
                    f"TECHPULSE_LLM_BUDGET 必须是整数，当前值：{raw_llm_budget!r}"
                ) from exc

        s = cls(
            db_path=db_path,
            github_budget=budget,
            github_token=token,
            listen_addr=env.get("TECHPULSE_LISTEN_ADDR", "").strip()
            or "127.0.0.1:8091",
            llm_api_key=env.get("TECHPULSE_LLM_API_KEY", "").strip() or None,
            llm_base_url=env.get("TECHPULSE_LLM_BASE_URL", "").strip()
            or DEFAULT_LLM_BASE_URL,
            llm_model=env.get("TECHPULSE_LLM_MODEL", "").strip()
            or DEFAULT_LLM_MODEL,
            llm_budget=llm_budget,
            **overrides,
        )
        if s.smoke:
            s.github_budget = min(s.github_budget, SMOKE_GITHUB_BUDGET_CAP)
        return s

    def load_digest_env(self, env: dict[str, str] | None = None) -> None:
        env = os.environ if env is None else env
        for field_name in ("smtp_host", "smtp_user", "smtp_password", "digest_to", "digest_cc"):
            key = "TECHPULSE_" + field_name.upper()
            setattr(self, field_name, env.get(key, getattr(self, field_name)).strip())
        for field_name in ("smtp_port", "digest_llm_budget", "digest_github_budget"):
            key = "TECHPULSE_" + field_name.upper()
            try:
                value = int(env.get(key, str(getattr(self, field_name))))
            except ValueError as exc:
                raise ConfigError(f"{key} 必须是整数") from exc
            if value < 0 or (field_name == "smtp_port" and not 1 <= value <= 65535):
                raise ConfigError(f"{key} 超出范围")
            setattr(self, field_name, value)
