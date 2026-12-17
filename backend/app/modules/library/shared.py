"""共享资料只接收独立上传。客户凭随机链接读取当前版本，不能按内部文件编号读取。"""
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_urlsafe
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core.database import get_db
from app.core.deps import CurrentUser, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.response import ok
from app.modules.file import storage
from app.modules.file.router import preview_media_type
from app.modules.product.model import Product, Sku
from app.modules.user.model import User
from .shared_model import Binding, Category, Edition, Manager, Material, Share

router = APIRouter(prefix="/library/shared")
DB = Annotated[AsyncSession, Depends(get_db)]
Reader = Annotated[CurrentUser, Depends(require_permission("product:view", "order:view"))]
PREVIEWS = {"application/pdf", "image/png", "image/jpeg", "image/webp", "image/gif",
            "video/mp4", "video/webm", "video/quicktime"}
SAFE = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff", "X-Robots-Tag": "noindex, nofollow"}


def check(valid, message="参数不正确"):
    if not valid:
        raise AppError(ErrorCode.PARAM_ERROR, message, 422)


def found(obj):
    if obj is None:
        raise AppError(ErrorCode.NOT_FOUND, "资料不存在或链接已失效", 404)
    return obj


def allowed(value):
    if not value:
        raise AppError(ErrorCode.DATA_SCOPE_DENIED, "没有维护权限", 403)


async def manages(db, user):
    return "admin" in user.roles or await db.get(Manager, user.id) is not None


async def editor(db: DB, user: Reader):
    allowed(await manages(db, user))
    return user


Editor = Annotated[CurrentUser, Depends(editor)]


async def finish(db, user, action, mid=None, **data):
    await write_audit(db, operator_id=user.id, action=action, business_type="library_shared",
                      business_id=mid, after=data)
    await db.commit()


async def locked(db, mid):
    return found(await db.scalar(select(Material).where(
        Material.id == mid, Material.deleted_at.is_(None)).with_for_update()))


def info(e):
    mime = preview_media_type(e)
    return dict(version=e.version, name=e.file_name, size=e.size,
                mime=mime if mime in PREVIEWS else None, created=e.created_at)


def deliver(e, download):
    path = storage.absolute_path(e.object_key)
    found(path if path.is_file() else None)
    mime = info(e)["mime"]
    check(download or mime, "该格式请下载查看")
    return FileResponse(path, filename=e.file_name, headers=SAFE,
                        media_type="application/octet-stream" if download else mime,
                        content_disposition_type="attachment" if download else "inline")


@router.get("")
async def catalog(db: DB, user: Reader):
    admin = "admin" in user.roles
    manager = await manages(db, user)
    categories = (await db.scalars(select(Category).order_by(Category.id))).all()
    grouped = {}
    for e in await db.scalars(select(Edition).join(Material, Material.id == Edition.material_id)
                              .where(Material.deleted_at.is_(None)).order_by(Edition.version.desc())):
        grouped.setdefault(e.material_id, []).append(info(e))
    links = {}
    if user.has("product:view") or admin:
        for b, name, code in await db.execute(select(Binding, Product.name, Sku.sku_code)
                .join(Product, Product.id == Binding.product_id)
                .outerjoin(Sku, Sku.id == Binding.sku_id)):
            links.setdefault(b.material_id, []).append(dict(product=b.product_id, sku=b.sku_id,
                                                             label=name, code=code))
    rows = []
    for m in await db.scalars(select(Material).where(Material.deleted_at.is_(None))
                              .order_by(Material.updated_at.desc(), Material.id.desc())):
        rows.append(dict(id=m.id, title=m.title, category=m.category_id,
                         editions=grouped.get(m.id, []), links=links.get(m.id, [])))
    return ok(dict(rows=rows, categories=[dict(id=c.id, name=c.name) for c in categories],
                   manager=manager))


class CategoryForm(BaseModel):
    id: int | None = None
    name: str = Field(max_length=40)


@router.post("/categories")
async def category(data: CategoryForm, db: DB, user: Reader):
    name = data.name.strip()
    check(name and name != "全部" and not await db.scalar(select(Category.id).where(Category.name == name)),
          "请输入未使用的分类名称")
    c = found(await db.get(Category, data.id)) if data.id is not None else Category()
    previous = c.name
    c.name = name
    db.add(c)
    await db.flush()
    category_id = c.id
    await finish(db, user, "library_category", category=category_id, previous=previous, name=name)
    return ok(category_id)


@router.delete("/categories/{cid}")
async def remove_label(cid: int, db: DB, user: Reader):
    c = found(await db.scalar(select(Category).where(Category.id == cid).with_for_update()))
    check(not await db.scalar(select(Material.id).where(Material.category_id == cid,
                                                        Material.deleted_at.is_(None))),
          "标签下还有资料，请先更换标签")
    check(not await db.scalar(select(Material.id).where(Material.category_id == cid)),
          "回收站内仍有资料使用这个标签，请先恢复并更换标签")
    name = c.name
    await db.execute(delete(Category).where(Category.id == cid))
    await finish(db, user, "library_label_delete", category=cid, name=name)
    return ok(None)


@router.post("/{mid}/category/{cid}")
async def change_label(mid: int, cid: int, db: DB, user: Editor):
    found(await db.get(Category, cid, with_for_update={"read": True}))
    m = await locked(db, mid)
    previous = m.category_id
    m.category_id = cid
    await finish(db, user, "library_relabel", mid, previous=previous, category=cid)
    return ok(None)


@router.get("/managers")
async def managers(db: DB, user: Editor):
    allowed("admin" in user.roles)
    result = await db.execute(select(User.id, User.name, Manager.user_id)
                              .outerjoin(Manager, Manager.user_id == User.id)
                              .where(User.status == "active").order_by(User.name))
    return ok([dict(id=i, name=n, enabled=bool(v)) for i, n, v in result])


@router.post("/managers/{uid}")
async def designate(uid: int, enabled: bool, db: DB, user: Editor):
    allowed("admin" in user.roles)
    found(await db.get(User, uid))
    if enabled:
        if not await db.get(Manager, uid):
            db.add(Manager(user_id=uid))
    else:
        await db.execute(delete(Manager).where(Manager.user_id == uid))
    await finish(db, user, "library_manager", uid=uid, enabled=enabled)
    return ok(None)


async def target(db, user, product, sku):
    allowed("admin" in user.roles or user.has("product:view"))
    found(await db.scalar(select(Product.id).where(Product.id == product, Product.deleted_at.is_(None))))
    if sku:
        found(await db.scalar(select(Sku.id).where(Sku.product_id == product, Sku.id == sku,
                                                   Sku.deleted_at.is_(None))))


@router.post("/upload")
async def upload(db: DB, user: Editor, file: UploadFile, title: str = Form(max_length=160),
                 category: int = Form(), mid: int | None = Form(None), base: int = Form(0),
                 product: int = Form(0), sku: int = Form(0)):
    name = (file.filename or "").strip()
    check(title.strip() and 0 < len(name) <= 255 and not any(ord(c) < 32 for c in name)
          and "/" not in name and "\\" not in name, "请填写资料名并选择有效文件")
    check(Path(name).suffix.lower() in {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif",
          ".mp4", ".webm", ".mov", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip"},
          "请选择视频、图片、PDF、Office 文档或 ZIP")
    check(file.size != 0 and len(file.content_type or "") <= 128, "文件为空或类型无效")
    found(await db.get(Category, category, with_for_update={"read": True}))
    check(not sku or product)
    if product:
        check(mid is None)
        await target(db, user, product, sku)
    m = await locked(db, mid) if mid is not None else Material(version=0)
    check(m.version == base, "版本已更新，请刷新后重试")
    m.version += 1
    m.title, m.category_id = title.strip(), category
    db.add(m)
    await db.flush()
    if product:
        db.add(Binding(material_id=m.id, product_id=product, sku_id=sku))
    key, size, _ = await storage.save_upload(file, shared=True)
    db.add(Edition(material_id=m.id, version=m.version, file_name=name, object_key=key,
                   mime_type=file.content_type or "", size=size, uploaded_by=user.id,
                   created_at=datetime.now(UTC)))
    result = dict(id=m.id, version=m.version)
    await finish(db, user, "library_upload", m.id, version=m.version)
    return ok(result)


@router.post("/{mid}/bind")
async def bind(mid: int, product: int, sku: int, enabled: bool, db: DB, user: Editor):
    await target(db, user, product, sku)
    await locked(db, mid)
    match = (Binding.product_id == product, Binding.sku_id == sku, Binding.material_id == mid)
    if not enabled:
        await db.execute(delete(Binding).where(*match))
    elif not await db.scalar(select(Binding.id).where(*match)):
        db.add(Binding(product_id=product, sku_id=sku, material_id=mid))
    await finish(db, user, "library_bind", mid, product=product, sku=sku, enabled=enabled)
    return ok(None)


@router.post("/{mid}/trash")
async def trash(mid: int, restore: bool, db: DB, user: Editor):
    m = found(await db.scalar(select(Material).where(Material.id == mid).with_for_update()))
    if restore:
        m.deleted_at = None
    else:
        check(not await db.scalar(select(Binding.id).where(Binding.material_id == mid)),
              "请先解除产品关联，再移入回收站")
        m.deleted_at = datetime.now(UTC)
        await db.execute(update(Share).where(Share.material_id == mid).values(revoked=True))
    await finish(db, user, "library_trash", mid, restore=restore)
    return ok(None)


@router.get("/{mid}/versions/{version}")
async def read(mid: int, version: int, db: DB, user: Reader, download: bool = False):
    e = found(await db.scalar(select(Edition).join(Material, Material.id == Edition.material_id)
              .where(Material.id == mid, Material.deleted_at.is_(None), Edition.version == version)))
    response = deliver(e, download)
    if download:
        await finish(db, user, "library_download", mid, version=version)
    return response


@router.post("/{mid}/share")
async def share(mid: int, db: DB, user: Reader, days: int = 0):
    check(0 <= days <= 3650)
    await locked(db, mid)
    now = datetime.now(UTC)
    token = token_urlsafe(32)
    s = Share(material_id=mid, owner_id=user.id, token=token, created_at=now,
              expires_at=now + timedelta(days=days) if days else None,
              revoked=False, visits=0, downloads=0)
    db.add(s)
    await db.flush()
    await finish(db, user, "library_share", mid, share=s.id, days=days)
    return ok(dict(token=token))


@router.get("/shares")
async def shares(db: DB, user: Reader):
    stmt = select(Share, Material.title, User.name).join(
        Material, Material.id == Share.material_id).outerjoin(User, User.id == Share.owner_id)
    if not await manages(db, user):
        stmt = stmt.where(Share.owner_id == user.id)
    return ok([dict(id=s.id, title=title, owner=name, expires=s.expires_at, created=s.created_at,
                    token=s.token if not s.revoked else None, visits=s.visits, downloads=s.downloads)
               for s, title, name in await db.execute(stmt.order_by(Share.id.desc()))])


@router.post("/shares/{sid}/revoke")
async def revoke(sid: int, db: DB, user: Reader):
    s = found(await db.get(Share, sid))
    allowed(s.owner_id == user.id or await manages(db, user))
    s.revoked = True
    await finish(db, user, "library_revoke", s.material_id, share=sid)
    return ok(None)


def valid_link(token):
    return (Share.token == token, Share.revoked.is_(False), Material.deleted_at.is_(None),
            or_(Share.expires_at.is_(None), Share.expires_at > datetime.now(UTC)))


class LinkForm(BaseModel):
    token: str = Field(pattern=r"^[a-zA-Z0-9_-]{43}$")


@router.post("/resolve")
async def resolve(data: LinkForm, db: DB, user: Editor):
    mid = await db.scalar(select(Share.material_id).join(Material, Material.id == Share.material_id)
                          .where(*valid_link(data.token)))
    return ok(found(mid))


@router.get("/public/{token}")
async def public(token: str, db: DB, response: Response, mode: str = "info"):
    share, m, e = found((await db.execute(
        select(Share, Material, Edition).select_from(Share)
        .join(Material, Material.id == Share.material_id)
        .join(Edition, (Edition.material_id == Material.id) & (Edition.version == Material.version))
        .where(*valid_link(token)))).first())
    if mode == "info":
        response.headers.update(SAFE)
        result = ok(dict(title=m.title, **info(e)))
        await db.execute(update(Share).where(Share.id == share.id).values(visits=Share.visits + 1))
        await db.commit()
        return result
    check(mode in ("download", "preview"))
    result = deliver(e, mode == "download")
    if mode == "download":
        await db.execute(update(Share).where(Share.id == share.id).values(downloads=Share.downloads + 1))
        await db.commit()
    return result
