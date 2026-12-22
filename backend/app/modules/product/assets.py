"""产品视频。沿用文件中心授权及存储，同一文件可关联多个规格。"""
import asyncio
import logging
from datetime import datetime, UTC
from pydantic import BaseModel, StrictBool
import io
import re
import tempfile
import zipfile
from pathlib import Path

from fastapi import APIRouter, Depends, Form, Query, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from PIL import Image
from sqlalchemy import select, func, case, union_all, delete, update
from app.modules.library.shared_model import Binding, Category, Edition, Material, Share
from starlette.concurrency import run_in_threadpool

from app.core.audit import write_audit
from app.core.config import settings
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, ensure_permission, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.response import ok
from app.modules.file import storage, service
from app.modules.file.model import FileRecord, BusinessFile
from app.modules.user.model import User
from .model import Sku, Product

router = APIRouter(prefix="/product-assets")
TYPES = ("产品展示", "安装教程", "使用说明", "营销素材", "其他")
VIDEO = {".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm"}


def links():
    return (select(FileRecord.id).select_from(FileRecord)
            .join(BusinessFile, BusinessFile.file_id == FileRecord.id)
            .join(Sku, (BusinessFile.business_id == Sku.id) & (BusinessFile.business_type == "sku"))
            .join(Product, Product.id == Sku.product_id)
            .where(Product.deleted_at.is_(None), Sku.deleted_at.is_(None),
                   FileRecord.mime_type.in_(VIDEO.values())))


def clean(value):
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', '-', value).strip(' .')[:64]


def jpeg(data):
    try:
        with Image.open(io.BytesIO(data), formats=["JPEG"]) as image:
            if image.width * image.height > 2000000:
                raise ValueError()
            image.thumbnail((640, 400))
            out = io.BytesIO()
            image.convert('RGB').save(out, 'JPEG', quality=84)
            return out.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise AppError(ErrorCode.PARAM_ERROR, "封面读取失败，请重新选择视频", 422) from exc


@router.post("")
async def upload(request: Request, file: UploadFile, sku_ids: list[int] = Form(...),
                 kind: str = Form(...), cover: UploadFile | None = None,
                 user: CurrentUser = Depends(require_permission("file:manage")), db=Depends(get_db)):
    for permission in ("product:manage", "product:view", "file:view"):
        ensure_permission(user, permission)
    ids = list(dict.fromkeys(sku_ids))
    ext = Path(file.filename or "").suffix.lower()
    limit = min(200, settings.max_upload_mb)
    if file.size is None or file.size > limit * 1024**2:
        raise AppError(ErrorCode.PARAM_ERROR, f"单个视频不能超过 {limit} MB", 422)
    head = await file.read(32)
    await file.seek(0)
    kind = kind.strip()
    if not kind or len(kind) > 40 or kind in {"全部", "全部视频类型"} or not kind.isprintable():
        raise AppError(ErrorCode.PARAM_ERROR, "请填写有效的视频类型，最多 40 个字", 422)
    if (not 1 <= len(ids) <= 100 or ext not in VIDEO
            or (head[:4] != bytes.fromhex("1a45dfa3") if ext == ".webm" else head[4:8] != b"ftyp")):
        raise AppError(ErrorCode.PARAM_ERROR, "请核对规格、视频类型和文件格式", 422)
    poster = await run_in_threadpool(jpeg, await cover.read(1024 * 1024)) if cover else None
    stmt = (select(Sku, Product.name).join(Product, Product.id == Sku.product_id)
            .where(Sku.id.in_(ids), Sku.available_for_sale(), Product.deleted_at.is_(None)))
    def check(rows):
        choices = {s.id: (s.crm_code, s.name or name) for s, name in rows if s.crm_code}
        if len(choices) != len(ids):
            raise AppError(ErrorCode.PARAM_ERROR, "部分规格不可用或缺少商品编码，请重新选择", 422)
        return choices
    check((await db.execute(stmt)).all())
    key, size, checksum = await storage.save_upload(file)
    try:
        choices = check((await db.execute(stmt.order_by(Product.id, Sku.id).with_for_update()
                                          .execution_options(populate_existing=True))).all())
        code, name = choices[ids[0]]
        label = clean(code) + (f"等{len(ids)}款" if len(ids) > 1 else "")
        record = FileRecord(storage_provider=storage.provider_of(key), object_key=key,
                            file_name=label + ext, mime_type=VIDEO[ext], size=size,
                            checksum=checksum, uploaded_by=user.id)
        db.add(record)
        await db.flush()
        record.file_name = f"{label}_{clean(name)}_{clean(kind) or '视频'}_{record.id}{ext}"
        if poster:
            await run_in_threadpool(storage.save_video_cover, key, poster)
        for sku_id in ids:
            db.add(BusinessFile(file_id=record.id, business_id=sku_id, business_type="sku",
                                category="product_video", remark=kind))
        await write_audit(db, operator_id=user.id, action="upload", business_type="file",
                          business_id=record.id, after={"file_name": record.file_name, "sku_ids": ids},
                          ip=client_ip(request))
        result = {"id": record.id, "name": record.file_name}
        await db.commit()
        return ok(result)
    except (Exception, asyncio.CancelledError):
        await service.discard_unregistered_upload(db, key)
        raise


def shared_videos():
    # Negative IDs identify library editions without duplicating files or bindings.
    return (select(Edition).join(Material, Material.id == Edition.material_id)
            .join(Category, Category.id == Material.category_id)
            .join(Binding, Binding.material_id == Material.id)
            .join(Product, Product.id == Binding.product_id)
            .outerjoin(Sku, (Sku.id == Binding.sku_id) & (Sku.product_id == Product.id))
            .where(Material.deleted_at.is_(None), Edition.version == Material.version,
                   Product.deleted_at.is_(None), Edition.mime_type.in_(VIDEO.values()),
                   (Binding.sku_id == 0) | (Sku.id.is_not(None) & Sku.deleted_at.is_(None))))


def native_kind():
    # Generic file attachment remarks are not video tags.
    return case((BusinessFile.category == "product_video",
                 func.coalesce(func.nullif(BusinessFile.remark, ""), "其他")),
                (BusinessFile.remark.in_(TYPES), BusinessFile.remark), else_="其他")


def shared_kind():
    return case((Category.name == '安装视频', '安装教程'),
                (Category.name == '产品视频', '产品展示'),
                else_=Category.name)


@router.get("")
async def listing(keyword: str = "", category: str = "", kind: str = "", product_id: int | None = None,
                  page: int = Query(1, ge=1), user: CurrentUser = Depends(require_permission("file:view")),
                  db=Depends(get_db)):
    ensure_permission(user, "product:view")
    native = links().with_only_columns(FileRecord.id.label("key"), FileRecord.created_at.label("stamp"))
    shared = shared_videos().with_only_columns((-Edition.id).label("key"), Edition.created_at.label("stamp"))
    type_names = links().with_only_columns(native_kind()).union(
        shared_videos().with_only_columns(shared_kind()))
    kinds = [*TYPES, *sorted(set((await db.execute(type_names)).scalars()) - set(TYPES))]
    conditions = []
    if product_id:
        conditions.append(Product.id == product_id)
    if category:
        conditions.append(Product.product_category_code == category)
    if kind:
        native = native.where(native_kind() == kind)
        shared = shared.where(shared_kind() == kind)
    if keyword.strip():
        term = "%" + keyword.strip() + "%"
        matches = Sku.name.ilike(term) | Sku.sku_code.ilike(term) | Product.name.ilike(term)
        native = native.where(matches | FileRecord.file_name.ilike(term))
        shared = shared.where(matches | Edition.file_name.ilike(term) | Material.title.ilike(term))
    videos = union_all(native.where(*conditions).distinct(), shared.where(*conditions).distinct()).subquery()
    total = (await db.execute(select(func.count()).select_from(videos))).scalar_one()
    ids = list((await db.execute(select(videos.c.key).order_by(videos.c.stamp.desc(), videos.c.key.desc())
                                 .offset((page - 1)*12).limit(12))).scalars())
    rows = await db.execute(links().where(FileRecord.id.in_(ids))
        .outerjoin(User, User.id == FileRecord.uploaded_by)
        .with_only_columns(FileRecord, BusinessFile, Sku, User.name, Product.name, native_kind())
        .order_by(FileRecord.id.desc(), BusinessFile.id))
    items = {}
    for f, link, sku, uploader, product_name, label in rows:
        item = items.setdefault(f.id, dict(id=f.id, name=f.file_name, size=f.size,
            kind=label, uploader=uploader,
            created_at=f.created_at, skus=[], cover=link.category == "product_video"))
        item["skus"].append(dict(id=sku.id, code=sku.crm_code, name=sku.name, product_name=product_name, product_id=sku.product_id))
    shared_rows = await db.execute(shared_videos().where((-Edition.id).in_(ids))
        .outerjoin(User, User.id == Edition.uploaded_by)
        .with_only_columns(Edition, Material.title, Product, Sku, User.name, shared_kind())
        .order_by(Binding.id))
    for e, title, product, sku, uploader, label in shared_rows:
        item = items.setdefault(-e.id, dict(id=-e.id, name=title, filename=e.file_name,
            material=e.material_id, version=e.version, size=e.size, kind=label, uploader=uploader,
            created_at=e.created_at, skus=[], cover=False))
        item["skus"].append(dict(id=sku.id if sku else -product.id, product_id=product.id,
            product_name=product.name, code=sku.crm_code if sku else product.name + "（整个款式）", name=sku.name if sku else product.name))
    return ok(dict(kinds=kinds, items=[items[i] for i in ids if i in items], total=total, limit=min(200, settings.max_upload_mb)))


@router.get("/{file_id}/cover")
async def cover_image(file_id: int, user: CurrentUser = Depends(require_permission("file:view")), db=Depends(get_db)):
    ensure_permission(user, "product:view")
    key = (await db.execute(links().where(FileRecord.id == file_id)
                            .with_only_columns(FileRecord.object_key).limit(1))).scalar_one_or_none()
    if key:
        path = storage.absolute_path(key + ".cover.jpg")
        if path.is_file():
            return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control":"private"})
    raise AppError(ErrorCode.NOT_FOUND, "暂无封面", 404)


def archive(files):
    temp = tempfile.TemporaryFile()
    try:
        with zipfile.ZipFile(temp, "w") as z:
            for path, name in files:
                z.write(path, name)
        temp.seek(0)
        return temp
    except BaseException:
        temp.close()
        raise


@router.post("/download")
async def download(ids: list[int], user: CurrentUser = Depends(require_permission("file:view")), db=Depends(get_db)):
    from app.modules.bizdoc.service import ensure_quote_file_cost_complete
    ensure_permission(user, "product:view")
    if not 1 <= len(ids) <= 50:
        raise AppError(ErrorCode.PARAM_ERROR, "一次请选择 1 至 50 个视频", 422)
    files = (await db.execute(select(FileRecord).where(FileRecord.id.in_(links().where(
        FileRecord.id.in_(ids)))))).scalars().all()
    editions = (await db.execute(shared_videos().where((-Edition.id).in_(ids)).distinct())).scalars().all()
    if len(files) + len(editions) != len(set(ids)):
        raise AppError(ErrorCode.NOT_FOUND, "部分视频不可用，请刷新", 404)
    if sum(f.size for f in [*files, *editions]) > 500 * 1024**2:
        raise AppError(ErrorCode.PARAM_ERROR, "超过 500 MB，请分批下载", 422)
    paths = []
    for f in files:
        await ensure_quote_file_cost_complete(db, f.id)
        path = storage.absolute_path(f.object_key)
        if not path.is_file():
            raise AppError(ErrorCode.NOT_FOUND, "视频文件不存在", 404)
        ext = next(k for k,v in VIDEO.items() if v == f.mime_type)
        name = re.sub(rf"_{f.id}$", "", Path(f.file_name).stem)
        paths.append((path, re.sub(r'[\\/:*?"<>|\x00-\x1f]', '-', name).strip(' .') + f"_{f.id}{ext}"))
    for e in editions:
        path = storage.absolute_path(e.object_key)
        if not path.is_file():
            raise AppError(ErrorCode.NOT_FOUND, "视频文件不存在", 404)
        ext = next(k for k, v in VIDEO.items() if v == e.mime_type)
        paths.append((path, f"资料_{clean(Path(e.file_name).stem)}_{e.id}{ext}"))
    temp = await run_in_threadpool(archive, paths)
    def chunks():
        with temp:
            while chunk := temp.read(1024 * 1024):
                yield chunk
    return StreamingResponse(chunks(), media_type="application/zip", headers={"Cache-Control":"no-store"})

class RemoveVideo(BaseModel):
    id: int
    targets: list[tuple[int, int]]


def check_targets(data: RemoveVideo, current):
    if not data.targets:
        raise AppError(ErrorCode.PARAM_ERROR, "请确认删除这条视频", 422)
    if sorted(data.targets) != sorted(current):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "商品关联已变化，请刷新后重新确认", 409)


class RemoveVideos(BaseModel):
    confirm: StrictBool
    items: list[RemoveVideo]


async def stage_removal(data, request, user, db):
    asset_id = data.id
    missing = AppError(ErrorCode.NOT_FOUND, "视频已更新或移除，请刷新后重试", 404)
    if asset_id < 0:
        material = await db.scalar(select(Material).join(Edition, Edition.material_id == Material.id)
            .where(Edition.id == -asset_id, Material.deleted_at.is_(None),
                   Edition.version == Material.version, Edition.mime_type.in_(VIDEO.values()))
            .with_for_update(of=Material))
        if material is None:
            raise missing
        bindings = (await db.scalars(select(Binding).where(Binding.material_id == material.id))).all()
        check_targets(data, [(b.product_id, b.sku_id) for b in bindings])
        await db.execute(delete(Binding).where(Binding.material_id == material.id))

        material.deleted_at = datetime.now(UTC)
        await db.execute(update(Share).where(Share.material_id == material.id).values(revoked=True))
        await write_audit(db, operator_id=user.id, action="delete", business_type="library_shared",
                          business_id=material.id, before={"edition": -asset_id, "targets": data.targets},
                          ip=client_ip(request))
        return None

    record = await db.scalar(select(FileRecord).where(FileRecord.id == asset_id,
                             FileRecord.mime_type.in_(VIDEO.values())).with_for_update())
    if not record:
        raise missing
    refs = (await db.scalars(select(BusinessFile).where(BusinessFile.file_id == asset_id))).all()
    if not refs:
        raise missing
    if any(ref.business_type != "sku" for ref in refs):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "其他业务仍在引用这条视频，不能删除", 422)
    product_ids = dict((await db.execute(select(Sku.id, Sku.product_id)
                       .where(Sku.id.in_([r.business_id for r in refs])))).all())
    check_targets(data, [(product_ids.get(r.business_id, 0), r.business_id) for r in refs])
    usage = await service.inspect_file_usage(db, asset_id)
    if usage.protected or usage.other_holders:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "视频受保护或仍有业务引用，不能删除", 422)
    key = record.object_key
    await write_audit(db, operator_id=user.id, action="delete", business_type="file",
                      business_id=asset_id, before={"file_name": record.file_name, "targets": data.targets},
                      ip=client_ip(request))
    await db.execute(delete(BusinessFile).where(BusinessFile.file_id == asset_id))
    await db.execute(delete(FileRecord).where(FileRecord.id == asset_id))
    return key


@router.post("/remove")
async def remove_videos(data: RemoveVideos, request: Request,
                        user: CurrentUser = Depends(require_permission("file:view")), db=Depends(get_db)):
    ensure_permission(user, "product:view")
    if "admin" not in user.roles:
        raise AppError(ErrorCode.DATA_SCOPE_DENIED, "仅管理员可删除视频", 403)
    if not data.confirm or not data.items or len(set(i.id for i in data.items)) != len(data.items):
        raise AppError(ErrorCode.PARAM_ERROR, "请检查勾选的视频并确认删除", 422)
    keys = []
    try:
        for item in sorted(data.items, key=lambda i: i.id):
            key = await stage_removal(item, request, user, db)
            if key:
                keys.append((item.id, key))
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    for asset_id, key in keys:
        try:
            await run_in_threadpool(storage.delete_object, key)
        except Exception:
            logging.getLogger(__name__).warning("视频 %s 存储清理失败", asset_id, exc_info=True)
    return ok(dict(count=len(data.items)))
