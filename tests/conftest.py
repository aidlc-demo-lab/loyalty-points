"""测试夹具：每个用例前重置内存库，提供 TestClient 与鉴权头辅助。"""
import os

# 固定使用内存库，避免测试在工作区落地文件。
os.environ.setdefault("LOYALTY_DB_PATH", ":memory:")

import pytest
from fastapi.testclient import TestClient

from app.db import reset_db
from app.main import app


@pytest.fixture(autouse=True)
def _clean_db():
    """每个测试前清空并重建所有表，保证用例互不干扰。"""
    reset_db()
    yield


@pytest.fixture
def client():
    return TestClient(app)
