"""站内和企微共用的通知摘要。历史记录和告警去重依据不变。"""
from .model import Notification


_SYNC_FAILURES = {
    "出货台账同步": "部分出库单可能尚未计入业绩，请联系技术人员重新同步。",
    "分销商档案同步": "分销商资料可能不是最新的，请联系技术人员重新同步。",
    "供销已付金额同步": "部分供销订单的已付金额可能未更新，请联系技术人员重新同步。",
}


def sync_failure_message(stage: str) -> str:
    return _SYNC_FAILURES.get(stage, "数据可能有延迟，请联系技术人员检查同步情况。")


def notification_text(row: Notification) -> tuple[str, str | None]:
    title, content = row.title, row.content
    if row.business_type == "oa_template":
        label = title.removesuffix("模板字段已变更")
        if "提交已暂停" in (content or ""):
            return f"{label}提交已暂停", "请联系技术人员更新表单，恢复后再提交。"
        if "新模板里找不到 CRM 需要的字段" in (content or ""):
            return f"{label}表单已更新", "部分信息可能无法自动填入，请联系技术人员核对表单。"
        return f"{label}表单已更新", "请在下次提交前核对表单内容。"

    if row.type == "system_alert" or row.business_type == "jst_shipment":
        for stage, message in _SYNC_FAILURES.items():
            if title.startswith(stage + "失败"):
                return title, message
        if title == "聚水潭分销补查连续失败":
            return title, "连续两次未能补齐分销数据，请检查聚水潭登录状态。"
        if title == "聚水潭网页补查已暂停":
            return title, "请管理员重新登录聚水潭，恢复补查。其他同步仍在运行。"
        if row.business_type == "performance_sync" and title.endswith("失败"):
            return title, "业绩数据可能有延迟，系统将在一分钟内重试。"
        if row.business_type == "jst_product_sync" and title.endswith("连续失败"):
            return title, "已连续三次未完成，系统将自动重试，恢复后会再次通知。"
    return title, content
