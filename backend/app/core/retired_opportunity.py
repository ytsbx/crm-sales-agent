"""商机已退出新业务流程。历史表和只读查询保留。"""
from fastapi import Request
from app.core.errors import AppError, ErrorCode


async def readonly_legacy_opportunity(request: Request) -> None:
    if request.method not in {'GET', 'HEAD', 'OPTIONS'}:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, '商机流程已停用，请从客户档案创建报价、询价或样品申请', 410)
