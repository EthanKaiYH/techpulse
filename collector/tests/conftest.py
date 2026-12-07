"""pytest 共享夹具。数据库文件统一放在 tmp_path 下，且路径含空格（基线要求覆盖）。"""

from __future__ import annotations

import pytest

from techpulse_collector.config import Settings
from techpulse_collector.storage import init_db


@pytest.fixture
def make_db(tmp_path):
    """在 tmp_path 下建一个带空格路径的新库，返回 db 路径。"""

    def _make(dataset: str = "live", name: str = "test db.db") -> "object":
        db_path = tmp_path / name
        init_db(db_path, dataset)
        return db_path

    return _make


@pytest.fixture
def make_settings(tmp_path):
    def _make(name: str = "test db.db", **overrides) -> Settings:
        return Settings(db_path=tmp_path / name, **overrides)

    return _make
