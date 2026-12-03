"""新品洞察入参校验（第五批 §6.2：字段校验与 null 清空语义）。

这个文件针对三个已确认的缺陷：

1. **清空不了**：更新里写的是 `if value is not None: setattr(...)`，于是传 `null`
   想清空价格假设时被直接跳过、旧值原样留着，**界面上看着清空了、库里还有**。
   正确做法是按"这个字段这次有没有传"判断，而不是按"值是不是空"——
   传 `null` 是"我要清空"，没传才是"别动它"。路由层用
   `model_dump(exclude_unset=True)` 区分这两件事，这里只负责把字段定义齐。

2. **空白标题能过**：`min_length=1` 只数长度，`"   "`（三个空格）长度是 3，
   照样通过。改成 strip 后非空。

3. **长度与库里不一致**：更新的 `source` / `target_customer` 没有长度上限，
   而库里是 64 / 128 —— 超长一直要到写库那一刻才炸，报的是数据库错误。
   另外价格假设没有非负校验，负数能存进去。

`extra="forbid"`：这是**窄接口**（字段就是洞察自己的那几个），前端多传字段
一律报错，而不是静默丢掉——静默丢掉会让前端以为改成功了、其实库没动，
跟第 1 条是同一类事故。
"""

import re
from decimal import Decimal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from app.core.patch_schema import PatchModel



#: 参考图允许的协议。**只放行 http/https**（2026-10-14 审查修）。
#:
#: 为什么必须在**后端**也拦：`images` 是自由文本（一行一个地址），
#: 前端把它渲染成 `<a href={url}>`，而 **浏览器不会拦 href 的协议** ——
#: 存进 `javascript:…` 后，任何人点一下链接，脚本就在 CRM **自己的源**下执行
#: （能读登录态、能以受害者身份发请求）。前端已加渲染侧过滤，
#: 但接口与导入都能绕过前端，所以入口也要拒。项目此前修过一处同类
#: 存储型注入（`faddf9c`），这是同一类：用户可控字符串进了 URL 位置。
_SAFE_URL_SCHEMES = ("http", "https")

#: 上传中心文件的引用形式（2026-12-03：参考图从"贴链接"改成"直接放图片"）。
#:
#: 为什么不是 http 地址：附件预览接口要 Authorization 头，`<img src>` 带不了，
#: 所以图片只能以文件 id 的形式存下来，前端取 blob 再渲染。
#: 这里**只放行 `file:<纯数字>`**，仍然不允许任意协议 —— 存进去的字符串
#: 永远只有两种解释，`javascript:` / `data:` 依旧被拒。
_FILE_TOKEN = re.compile(r"^file:[1-9]\d{0,18}$")


def _reject_unsafe_urls(values: list[str] | None) -> list[str] | None:
    """参考图里的每一条都必须是 http/https 绝对地址，否则整体拒绝并点名。"""
    if values is None:
        return None
    # B21-12：条数与单条长度上限，防 JSON 列被大量/超长 URL 膨胀
    if len(values) > 10:
        raise ValueError(f"参考图最多 10 条（当前 {len(values)}）")
    too_long = [i + 1 for i, raw in enumerate(values) if len((raw or "").strip()) > 500]
    if too_long:
        raise ValueError(f"参考图单条地址最长 500 字符，第 {'、'.join(map(str, too_long[:3]))} 条超长")
    bad: list[str] = []
    for raw in values:
        text = (raw or "").strip()
        if not text:
            continue
        if _FILE_TOKEN.match(text):
            continue
        parsed = urlsplit(text)
        if parsed.scheme.lower() not in _SAFE_URL_SCHEMES or not parsed.netloc:
            bad.append(text[:60])
    if bad:
        raise ValueError(
            "参考图只能是上传的图片或 http(s) 地址，这几条不合法："
            + "、".join(bad[:3])
            + (f" 等 {len(bad)} 条" if len(bad) > 3 else "")
        )
    return values


def _strip_title(value: str | None) -> str | None:
    """标题必须 strip 后非空。None 表示"这次没传"，原样放行。"""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("标题不能是空白")
    return cleaned


class InsightCreate(BaseModel):
    request_key: str | None = Field(default=None, max_length=128)
    model_config = ConfigDict(extra="forbid")

    title: str = Field(max_length=200)
    source: str | None = Field(default=None, max_length=64)
    target_customer: str | None = Field(default=None, max_length=128)
    direction: str | None = None
    selling_points: str | None = None
    # 价格假设：负数没有意义，而且后续换算会把它当真实数据用
    price_assumption: Decimal | None = Field(
        default=None, ge=0, max_digits=16, decimal_places=2
    )
    conclusion: str | None = None
    # 参考图 URL 列表（第五批 §6.1(6)：这个字段模型里一直有，但四个环节都没打通）
    images: list[str] | None = None

    @field_validator("images")
    @classmethod
    def _check_images(cls, value: list[str] | None) -> list[str] | None:
        return _reject_unsafe_urls(value)
    owner_id: int | None = None

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, value: str) -> str:
        cleaned = _strip_title(value)
        assert cleaned is not None  # title 是必填，不会是 None
        return cleaned


class InsightUpdate(PatchModel):
    """更新：**传了就改（含传 null = 清空），没传就不动**。

    路由层必须用 `model_dump(exclude_unset=True)`，否则分不出"没传"和"传 null"。
    """

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=200)
    source: str | None = Field(default=None, max_length=64)
    target_customer: str | None = Field(default=None, max_length=128)
    direction: str | None = None
    selling_points: str | None = None
    price_assumption: Decimal | None = Field(
        default=None, ge=0, max_digits=16, decimal_places=2
    )
    conclusion: str | None = None
    images: list[str] | None = None

    @field_validator("images")
    @classmethod
    def _check_images(cls, value: list[str] | None) -> list[str] | None:
        return _reject_unsafe_urls(value)
    owner_id: int | None = None

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, value: str | None) -> str | None:
        return _strip_title(value)


class InsightSubmit(BaseModel):
    """提交评审。`request_key` 只用于弱网重试的幂等（不带键时行为不变）。"""

    model_config = ConfigDict(extra="forbid")

    request_key: str | None = Field(default=None, max_length=64)


class InsightReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approve: bool
    note: str | None = Field(default=None, max_length=255)
    request_key: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _reject_needs_note(self) -> "InsightReview":
        # 否决必须说明理由：否则提出者只知道"没过"，不知道该改什么，
        # 而且事后没人说得清为什么否掉——这类结论是有人要担责的。
        if not self.approve and not (self.note or "").strip():
            raise ValueError("否决时必须写明评审意见")
        return self


class InsightConvert(BaseModel):
    """转换入参（第五批 §6.1(3)，口径已确认）。

    - **填了客户** → 走正常的客户询价（校验客户/商机/联系人是否同一笔业务、
      是否在操作者范围内，与 `/custom-inquiries` 同一套）；
    - **没填客户** → 转成**内部开发需求**：明确标识来源，保留独立权限，
      不冒充"客户已经提出采购需求"。
    """

    model_config = ConfigDict(extra="forbid")

    customer_id: int | None = None
    opportunity_id: int | None = None
    contact_id: int | None = None
    quantity: Decimal | None = Field(
        default=None, gt=0, max_digits=16, decimal_places=3
    )
    target_price: Decimal | None = Field(
        default=None, ge=0, max_digits=16, decimal_places=2
    )
    remark: str | None = Field(default=None, max_length=500)
    request_key: str | None = Field(default=None, max_length=64)
