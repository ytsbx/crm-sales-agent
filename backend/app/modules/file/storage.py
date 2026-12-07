"""存储适配器：本地磁盘实现。"""

import hashlib
import shutil
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from fastapi import UploadFile
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.errors import AppError, ErrorCode


#: 视频键的统一前缀。object_key 里带 `nas/` 的走视频专用根，其余走主根。
#:
#: 为什么不给 files 表加列来区分：object_key 是唯一贯穿「写—读—删—复制」的字段，
#: 让它自己说明归属，就不必要求每个调用点都把 provider 一路传下来；
#: 老数据全部没有前缀，天然被解释成「本地」，历史文件不用迁移、不用回填。
NAS_PREFIX = "nas/"

#: 按后缀兜底的视频类型。MIME 由客户端给，可能为空或谎报，
#: 所以后缀也要认一遍 —— 宁可多认几个视频，也别把视频写进服务器本地盘。
VIDEO_SUFFIXES = {
    ".mp4",
    ".mov",
    ".m4v",
    ".webm",
    ".avi",
    ".mkv",
    ".flv",
    ".wmv",
    ".mpg",
    ".mpeg",
    ".3gp",
}


def _resolve_root(value: str) -> Path:
    root = Path(value)
    if not root.is_absolute():
        root = Path(__file__).resolve().parents[3] / root
    return root


def file_root() -> Path:
    root = _resolve_root(settings.file_root)
    root.mkdir(parents=True, exist_ok=True)
    return root


def nas_enabled() -> bool:
    """视频分流是否启用。留空就是不启用，行为和改造前完全一致。"""
    return bool((settings.video_file_root or "").strip())


def video_root() -> Path:
    """视频专用根目录；未配置时退回主根，保证任何部署都不会因为缺配置而写不进去。"""
    if not nas_enabled():
        return file_root()
    root = _resolve_root(settings.video_file_root)
    root.mkdir(parents=True, exist_ok=True)
    return root


def provider_of(object_key: str) -> str:
    """这条记录实际落在哪个存储后端。"""
    return "nas" if object_key.startswith(NAS_PREFIX) else "local"


def _split_key(object_key: str) -> tuple[Path, str]:
    """把 object_key 拆成 (根目录, 根内相对键)。"""
    if object_key.startswith(NAS_PREFIX):
        return video_root(), object_key[len(NAS_PREFIX) :]
    return file_root(), object_key


def absolute_path(object_key: str) -> Path:
    """把 object_key 解析成磁盘路径，并确保它**真的**落在对应存储根目录内。

    为什么不是字符串 `startswith`（2026-10-06 修，§8.6）：根目录取
    `/tmp/crm-proof-files` 时，键 `../crm-proof-files-other/secret.txt` 会解析成
    `/tmp/crm-proof-files-other/secret.txt` —— 字符串确实以根目录开头，于是**同前缀的
    兄弟目录**被当成了根目录内。字符串前缀不是目录归属，只有解析成真实路径、
    按父子关系比（`Path.is_relative_to`）才是。
    `resolve()` 同时把符号链接展开，所以"根目录内的链接指向根外"也一并被拒。

    双根之后仍然只比**各自那一个根**：`nas/` 前缀剥掉后再落到视频根里做同样的父子校验，
    不能拿主根去校验视频键，否则 `nas/` 目录本身会被判成越界。
    """
    root, rel = _split_key(object_key)
    root = root.resolve()
    path = (root / rel).resolve() if rel else root
    # `path == root` 也要拒：那个"路径"是目录本身，不是文件（对目录 unlink/read 都是错的）。
    if not rel or path == root or not path.is_relative_to(root):
        # 防目录穿越：object_key 只能落在存储根目录内的**文件**上
        raise AppError(ErrorCode.PARAM_ERROR, "非法的文件路径")
    return path


def is_video_upload(file: UploadFile) -> bool:
    """这次上传是不是视频。

    MIME 和后缀任意一个命中就算：客户端漏填 content_type 很常见，
    而把视频误写进服务器本地盘正是这次要解决的问题。
    """
    if (file.content_type or "").lower().startswith("video/"):
        return True
    return Path(file.filename or "").suffix.lower() in VIDEO_SUFFIXES



def _discard_partial(target: Path) -> None:
    """删掉本次刚写下的半成品文件。

    只按本次的 object_key 精确删，不扫目录、不按前缀删：清理一旦"顺手多删"，
    迟早把历史原件（已签合同、系统生成稿）一起带走。删不掉也不能盖掉原始报错——
    调用方正要抛的那个异常（读取中断/超限）才是要定位的问题。
    """
    try:
        target.unlink(missing_ok=True)
    except OSError:
        pass


async def save_upload(file: UploadFile) -> tuple[str, int, str]:
    """保存上传文件，返回 (object_key, size, checksum)。

    任何异常路径（读取中断、超限、写盘失败）都必须清掉本次的半成品：
    原来只有"超限"这一条删了文件，弱网断连留下的半份会一直躺在盘上，
    事后既分不清它是垃圾还是原件，下载时才发现内容不全。
    """
    limit = settings.max_upload_mb * 1024 * 1024
    today = datetime.now(UTC).strftime("%Y/%m")
    suffix = Path(file.filename or "").suffix[:16]
    # 视频加 `nas/` 前缀 → 落到视频专用根；其余文件保持原样，仍进服务器本地盘。
    # 前缀必须在**生成键的那一刻**决定：落盘和入库用的是同一个 object_key，
    # 一旦这里和 absolute_path 的解析规则对不上，文件就会写到一个地方、从另一个地方读。
    prefix = NAS_PREFIX if nas_enabled() and is_video_upload(file) else ""
    object_key = f"{prefix}{today}/{uuid4().hex}{suffix}"
    target = absolute_path(object_key)
    target.parent.mkdir(parents=True, exist_ok=True)

    digest = hashlib.sha256()
    size = 0
    try:
        # 删除放在 `with` **外面**：文件句柄没关就 unlink，在 Windows 上会失败
        # （共享冲突），那样半文件反而留在盘上。
        with target.open("wb") as buffer:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > limit:
                    raise AppError(
                        ErrorCode.PARAM_ERROR,
                        f"文件超过 {settings.max_upload_mb} MB 限制",
                    )
                digest.update(chunk)
                await run_in_threadpool(buffer.write, chunk)
    except BaseException:
        _discard_partial(target)
        raise
    return object_key, size, digest.hexdigest()


async def save_bytes(data: bytes, suffix: str = ".pdf") -> tuple[str, int, str]:
    """保存系统自己产出的一段字节（合同生成稿、报表 PDF 等）。

    与 `save_upload` 的分工：那个走流式读上传、带体积上限，是「用户传进来的」；
    这里是「系统生成的」，体积可控，一次写盘并把 sha256 一并算出来。

    校验值必须落库：它是事后证明"这份原件没被换过 / 和当初一模一样"的唯一依据。
    合同这类对外文件，光有文件不够，得能自证。
    """
    today = datetime.now(UTC).strftime("%Y/%m")
    object_key = f"{today}/{uuid4().hex}{suffix[:16]}"
    target = absolute_path(object_key)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        target.write_bytes(data)
    except BaseException:
        # 与 save_upload 同一条纪律：写盘失败留下的是半份原件，比没有更坏
        # （下载得到一份截断的合同，看起来却像真的）。
        _discard_partial(target)
        raise
    return object_key, len(data), hashlib.sha256(data).hexdigest()


def delete_object(object_key: str) -> None:
    absolute_path(object_key).unlink(missing_ok=True)


def copy_to(source_key: str, target_path: Path) -> None:
    shutil.copyfile(absolute_path(source_key), target_path)
