"""培训资料库请求体。"""

from pydantic import BaseModel, Field, field_validator


class LibraryMaterialCreate(BaseModel):
    """上传一份培训资料。

    文件先走通用 `/files/upload`，这里只登记标题和文件 id；不接收正文，
    避免同一份课件出现“文件一份、正文一份”两个真相。
    """

    title: str = Field(min_length=1, max_length=128)
    file_id: int = Field(gt=0)

    @field_validator("title")
    @classmethod
    def title_not_blank(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("请填写资料名称")
        return text
