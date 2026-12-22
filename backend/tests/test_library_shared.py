from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from conftest import make_user, SyncSessionAsAsync
from app.core.audit import AuditLog
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import AppError
from app.modules.file import storage
from app.modules.library.shared import router, Material, Share, Category, Binding, Edition
from app.modules.library.shared_model import Manager
from app.modules.product.model import Product, Sku
from app.modules.user.model import User

pytestmark = pytest.mark.anyio
ADMIN = make_user(1, roles=["admin"])
SALES = make_user(2, permissions=["product:view"])
OTHER = make_user(3, permissions=["order:view"])


@pytest.fixture
async def setup(db_session, tmp_path, monkeypatch):
    db = db_session
    monkeypatch.setattr(storage.settings, "file_root", str(tmp_path))
    shared = tmp_path.resolve() / "shared"
    shared.mkdir()
    monkeypatch.setattr(storage.settings, "shared_file_root", str(shared))
    monkeypatch.setattr(storage, "_on_network_disk", lambda fd: True)
    monkeypatch.setattr(storage, "_pinned_root", lambda fd: shared)
    for model in (Category, Material, Share, Binding, Edition, Manager, AuditLog, Product, Sku, User):
        model.__table__.create(db.get_bind(), checkfirst=True)
    db.add_all([Category(name="报告"), Product(id=1, name="水泵"),
                Sku(id=1, product_id=1, sku_code="P"),
                User(id=2, name="销售", username="tester", password_hash="test")])
    db.commit()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: SyncSessionAsAsync(db)
    def login(user):
        app.dependency_overrides[get_current_user] = lambda: user
    login(ADMIN)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/library/shared/") as c:
        yield c, login, db


async def upload(c, content=b"test", **kw):
    return await c.post("upload", data=dict(title="报告", category="1", **kw),
                        files={"file": ("证书.pdf", content, "application/pdf")})


async def test_share_latest_only(setup):
    c, login, db = setup
    assert (await upload(c)).status_code == 200
    login(SALES)
    link = "public/" + (await c.post("1/share")).json()["data"]["token"]
    login(None)
    assert (await c.get(link + "?mode=preview")).content == b"test"
    assert "object_key" not in (await c.get(link)).text
    login(ADMIN)
    assert (await upload(c, b"new", mid=1, base=1)).status_code == 200
    with pytest.raises(AppError):
        await upload(c, b"stale", mid=1, base=1)
    assert (await c.get("1/versions/1")).content == b"test"
    login(None)
    result = await c.get(link + "?mode=download&version=1")
    assert result.content == b"new" and "attachment" in result.headers["content-disposition"]
    login(OTHER)
    assert not (await c.get("shares")).json()["data"]
    with pytest.raises(AppError):
        await c.post("shares/1/revoke")
    login(SALES)
    s, = (await c.get("shares")).json()["data"]
    assert s["visits"] == s["downloads"] == 1
    await c.post("shares/1/revoke")
    for mode in ("info", "download", "preview"):
        with pytest.raises(AppError):
            await c.get(link + "?mode=" + mode)


async def test_scope_and_restore(setup):
    c, login, db = setup
    assert (await c.get("managers")).status_code == 404
    login(SALES)
    await upload(c, product=1, sku=1)
    assert (await c.get("http://test/library/shared")).json()["data"]["rows"][0]["links"][0]["code"] == "P"
    with pytest.raises(AppError):
        await c.post("1/bind?product=1&sku=2&enabled=true")
    with pytest.raises(AppError):
        await c.post("1/trash?restore=false&confirm=true")
    link = "public/" + (await c.post("1/share")).json()["data"]["token"]
    await c.post("1/bind?product=1&sku=1&enabled=false")
    db.add(Manager(user_id=2))
    db.commit()
    with pytest.raises(AppError):
        await c.post("1/trash?restore=false&confirm=true")
    assert db.get(Material, 1).deleted_at is None
    login(ADMIN)
    with pytest.raises(AppError):
        await c.post("1/trash?restore=false")
    await c.post("1/trash?restore=false&confirm=true")
    await c.post("1/trash?restore=true")
    with pytest.raises(AppError):
        await c.get(link)
    assert (await c.post("categories", json={"id": 1, "name": "新分类"})).status_code == 200


async def test_expiry_and_video(setup):
    c, login, db = setup
    await c.post("upload", data=dict(title="视频", category="1"),
                 files={"file": ("demo.mp4", b"0123456789", "video/mp4")})
    link = "public/" + (await c.post("1/share?days=1")).json()["data"]["token"]
    r = await c.get(link + "?mode=preview", headers={"Range": "bytes=2-5"})
    assert r.status_code == 206 and r.content == b"2345"
    db.get(Share, 1).expires_at = datetime.now(UTC) - timedelta(days=1)
    db.commit()
    with pytest.raises(AppError):
        await c.get(link + "?mode=download")


async def test_customer_link_resolution_and_category_editing(setup):
    c, login, db = setup
    result = await c.post("categories", json={"name": "产品图册"})
    cid = result.json()["data"]
    await c.post("categories", json={"id": cid, "name": "安装视频"})
    assert db.get(Category, cid).name == "安装视频"
    await upload(c)
    data = (await c.post("1/share")).json()["data"]
    assert (await c.post("resolve", json=data)).json()["data"] == 1
    assert db.get(Share, 1).visits == 0
    await c.post("shares/1/revoke")
    with pytest.raises(AppError):
        await c.post("resolve", json=data)
    login(SALES)
    assert (await c.post("managers/2?enabled=true")).status_code == 404


async def test_download_only_and_link_isolation(setup):
    c, login, db = setup
    await upload(c)
    await c.post("upload", data=dict(title="说明", category="1"),
                 files={"file": ("demo.docx", b"document", "application/octet-stream")})
    token = (await c.post("2/share")).json()["data"]["token"]
    login(None)
    with pytest.raises(AppError):
        await c.get("public/" + token + "?mode=preview")
    result = await c.get("public/" + token + "?mode=download&mid=1")
    assert result.content == b"document"
    assert "no-store" in result.headers["cache-control"]
    with pytest.raises(AppError):
        await c.get("public/1")


async def test_unified_recycle_search_scope_and_restore(setup):
    from app.modules.library.router import list_recycle_templates
    from app.modules.contract.model import ContractTemplate
    from app.modules.file.model import FileRecord, BusinessFile

    c, login, db = setup
    for model in (ContractTemplate, FileRecord, BusinessFile):
        model.__table__.create(db.get_bind(), checkfirst=True)
    old = datetime.now(UTC) - timedelta(days=1)
    db.add(ContractTemplate(id=1, doc_type="training", name="内部培训", body="",
                            created_at=old, deleted_at=old))
    db.commit()
    await upload(c)
    await c.post("1/trash?restore=false&confirm=true")
    assert not (await c.get("http://test/library/shared")).json()["data"]["rows"]

    async def listing(user, page=1, keyword=None):
        return (await list_recycle_templates(keyword, page, 1, user, SyncSessionAsAsync(db)))["data"]

    first = await listing(ADMIN)
    assert first["total"] == 2 and first["items"][0]["doc_type"] == "shared"
    assert (await listing(ADMIN, 2))["items"][0]["doc_type"] == "training"
    assert (await listing(ADMIN, keyword="报告"))["total"] == 1
    assert (await listing(OTHER))["items"][0]["doc_type"] == "training"
    assert (await listing(SALES))["total"] == 0
    login(SALES)
    with pytest.raises(AppError):
        await c.post("1/trash?restore=true")
    login(ADMIN)
    await c.post("1/trash?restore=true")
    assert (await listing(SALES))["total"] == 0
    assert (await listing(ADMIN))["total"] == 1
    assert (await c.get("1/versions/1")).content == b"test"

@pytest.mark.parametrize("viewer", [SALES, OTHER])
async def test_viewers_manage_shared_labels_and_versions(setup, viewer):
    c, login, db = setup
    login(viewer)
    result = await c.post("categories", json={"name": "  售后教程  "})
    cid = result.json()["data"]
    assert db.get(Category, cid).name == "售后教程"
    for name in (" ", "全部", "售后教程"):
        with pytest.raises(AppError):
            await c.post("categories", json={"name": name})
    await c.post("categories", json={"id": cid, "name": "改名"})
    assert (await upload(c)).status_code == 200
    assert (await upload(c, b"next", mid=1, base=1)).status_code == 200
    assert db.query(AuditLog).filter_by(operator_id=viewer.id, action="library_upload").count() == 2
    assert not (await c.get("http://test/library/shared")).json()["data"]["can_delete"]
    login(ADMIN)
    assert {"name": "改名", "id": cid} in (await c.get("http://test/library/shared")).json()["data"]["categories"]

    login(viewer)
    await c.delete(f"categories/{cid}")
    assert db.get(Category, cid) is None


async def test_delete_only_after_relabel(setup):
    c, login, db = setup
    await upload(c)
    link = "public/" + (await c.post("1/share")).json()["data"]["token"]
    cid = (await c.post("categories", json={"name":"说明书"})).json()["data"]
    login(SALES)
    with pytest.raises(AppError):
        await c.delete("categories/1")
    assert (await c.post(f"1/category/{cid}")).status_code == 200
    login(ADMIN)
    assert (await c.get(link + "?mode=download")).content == b"test"
    assert db.get(Material, 1).version == 1
    await c.delete("categories/1")
    await c.post("1/trash?restore=false&confirm=true")
    with pytest.raises(AppError):
        await c.delete(f"categories/{cid}")


@pytest.mark.parametrize("filename", ["视频.mp4", "图册.pdf", "图片.png", "文档.docx", "资料.zip"])
async def test_shared_upload_limit(filename):
    from io import BytesIO
    from fastapi import UploadFile
    from app.modules.library.shared import upload as save
    from unittest.mock import AsyncMock

    db = AsyncMock()
    db.get.side_effect = RuntimeError("size accepted")
    for extra, expected, msg in [(0, RuntimeError, "size accepted"), (1, AppError, "200 MB")]:
        file = UploadFile(BytesIO(), filename=filename, size=200*1024**2 + extra)
        with pytest.raises(expected, match=msg):
            await save(db, ADMIN, file, title="资料", category=1)
