"""在一次性 PostgreSQL 库中运行真实 ASGI 路由。每个请求可提交，整套结束回滚。"""
import os
from contextlib import asynccontextmanager
from tempfile import TemporaryDirectory
from urllib.parse import urlparse
from uuid import uuid4

import httpx
from _test_support import require_isolated_db


@asynccontextmanager
async def isolated_api():
    require_isolated_db()
    if urlparse(os.environ["DATABASE_URL"]).hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise SystemExit("验收只允许本机一次性库")
    if not __debug__:
        raise SystemExit("验收必须开启断言")
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.core.config import settings
    from app.core.database import engine, get_db
    from app.main import app

    assert settings.wecom_push_off and settings.dingtalk_push_off and not settings.scheduler_enabled
    with TemporaryDirectory() as root:
        original = settings.file_root
        previous = app.dependency_overrides.copy()
        async with engine.connect() as connection:
            tx = await connection.begin()

            async def db():
                async with AsyncSession(bind=connection, expire_on_commit=False,
                                        join_transaction_mode="create_savepoint") as session:
                    yield session

            try:
                settings.file_root = root
                app.dependency_overrides[get_db] = db
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                             base_url="http://localhost/api/v1/") as client:
                    api = Api(client)
                    login = await api.post("auth/login", username="admin", password="admin123")
                    client.headers["Authorization"] = "Bearer " + login["access_token"]
                    api.customer = (await api.post("customers", name="验收-" + uuid4().hex))["id"]
                    yield api, connection
            finally:
                app.dependency_overrides = previous
                settings.file_root = original
                await tx.rollback()


class Api:
    def __init__(self, client):
        self.client = client

    async def post(self, path, **body):
        return data(await self.client.post(path, json=body))

    async def get(self, path, **params):
        return data(await self.client.get(path, params=params))

    async def upload(self):
        import io
        from docx import Document
        document = Document()
        document.add_paragraph("隔离验收原件 " + uuid4().hex)
        buf = io.BytesIO()
        document.save(buf)
        content = buf.getvalue()
        file = data(await self.client.post("files/upload", files={"file": ("合同.docx", content,
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document")}))
        return file["id"], content

    async def contract(self, **fields):
        file_id, content = await self.upload()
        body = dict(customer_id=self.customer, original_file_id=file_id, title="验收合同",
                    source_type="customer_drafted", request_key=str(uuid4()), **fields)
        doc = await self.post("contract-documents", **body)
        assert doc["original_file_id"] == file_id
        return doc, body, content


def data(response):
    assert response.status_code == 200, (response.request.url, response.status_code, response.text[:300])
    result = response.json()
    assert result["code"] == 0, result
    return result["data"]
