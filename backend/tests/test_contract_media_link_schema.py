"""签署媒体链接的 url 校验口径（2026-12-08）。

背景：直传视频时前端登记的 url 是内部预览地址 `/api/v1/files/{id}/preview`，
但原来的校验只放行 `http(s)://` 和 `\\server\share`，导致：

    点「上传视频」→ 文件已经传到 NAS → 登记被 422 挡掉
    → 用户看到一句「填 http(s) 分享链接…」→ 实际等于传不上去

这组用例把三种合法形态钉住，同时确认放开 `/api/` 没有顺带放行任意相对路径。
"""

import pytest
from pydantic import ValidationError

from app.modules.contract.schema import MediaLinkCreate


def make(url: str) -> MediaLinkCreate:
    return MediaLinkCreate(title="签署录像", url=url)


@pytest.mark.parametrize(
    "url",
    [
        "/api/v1/files/46/preview",           # 直传视频登记的内部地址
        "https://ug.link/djwc666/share/x.mp4",  # 网盘分享链接
        "http://192.168.111.164/video.mp4",
        r"\\192.168.111.164\AI视频库\CRM-合同附件\x.mp4",  # SMB 共享路径
    ],
)
def test_accepts_supported_forms(url):
    assert make(url).url == url


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "/etc/passwd",        # 以 / 开头但不是 /api/，不能顺手放行
        "file:///tmp/x.mp4",
        "api/v1/files/1/preview",  # 少了前导斜杠，不会被浏览器当同源地址
    ],
)
def test_rejects_other_forms(url):
    with pytest.raises(ValidationError):
        make(url)


def test_rejects_blank():
    with pytest.raises(ValidationError):
        make("   ")
