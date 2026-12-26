"""进程内定时任务调度器（APScheduler AsyncIOScheduler）。


设计取舍：
- 用 AsyncIOScheduler 把任务挂到应用自己的事件循环上，任务里直接用
  应用的 SessionLocal——不要在 sync job 里 asyncio.run 另起事件循环，
  那会踩"连接池绑定主循环"的坑（10 号文档第八节 / check 脚本注释都有记录）；
- 任务函数就是 settings/service 里那两个实现本身（不写第二份实现），
  operator_id 传 None、source 传 SCHEDULER，审计里能看出"这是系统自动跑的"；
- 多实例部署时只能让一台跑：scheduler_enabled=False 整体关掉（部署脚本/环境变量控制）。

加新周期任务的姿势：写一个 async job 函数 → start_scheduler 里 add_job 一行。
"""

import logging
from datetime import UTC, datetime

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.audit import write_audit
from app.modules.settings import service as settings_service

logger = logging.getLogger("crm.scheduler")

scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")


async def run_auto_tasks_job() -> None:
    """每日扫描分步提交，单项失败时继续处理其他提醒。"""
    from app.modules.contract import service as contract_service
    from app.modules.contract.support import remind_countersigns
    from app.modules.notification import service as notification_service
    from app.modules.quote import service as quote_service
    from app.modules.task.scanning import lock_task_scan

    failed_steps: list[str] = []

    async def run_step(name, action, /, *, lock_scan=False, **kwargs):
        try:
            async with SessionLocal() as session:
                if lock_scan:
                    await lock_task_scan(session)
                result = await action(session, **kwargs)
                await session.commit()
                return result
        except Exception:
            failed_steps.append(name)
            logger.exception("每日自动任务步骤失败：%s", name)
            return None

    result = await run_step("生成自动任务", settings_service.run_auto_tasks, operator_id=None, source="SCHEDULER")
    if result and result.get("failed_rule_count"):
        logger.warning("自动任务规则配置错误，已跳过：%s", result.get("rule_errors"))

    countersigns = await run_step("合同回签提醒", remind_countersigns, lock_scan=True)
    expired = await run_step("月结到期提醒", contract_service.notify_expiring_monthly, lock_scan=True)
    expired_quotes = await run_step("报价到期提醒", quote_service.notify_expired_quotes)
    due_followups = await run_step("约定跟进提醒", settings_service.notify_due_followups)
    await run_step(
        "每日扫描审计", write_audit,
        operator_id=None, source="SCHEDULER", action="run_followup_deadlines",
        business_type="task_rule", business_id=None,
        after={"expired_quotes_count": expired_quotes, "due_followups_count": due_followups,
               "monthly_expiring_count": expired, "countersign_due_count": countersigns,
               "failed_steps": list(failed_steps)},
    )
    await run_step("通知投递", notification_service.dispatch_pending)
    logger.info(
        "定时自动任务结束：生成 %s 条任务（约定跟进豁免 %s 个客户），"
        "合同回签提醒 %s 条，月结到期提醒 %s 条，报价到期提醒 %s 条，约定跟进到期提醒 %s 条，失败步骤：%s",
        result.get("created_count") if result is not None else None,
        result.get("agreed_skipped_count") if result is not None else None,
        countersigns, expired, expired_quotes, due_followups, failed_steps,
    )


async def run_notification_retry_job() -> None:
    """每 N 分钟：补发待投递的即时企微通知，并按策略重试到期的失败通知。

    日报级待投递通知由日报任务处理。已跳过或重试到达上限的行走人工补投。
    """
    from app.modules.notification import service as notification_service

    async with SessionLocal() as session:
        result = await notification_service.dispatch_pending(
            session, include_failed=True, limit=100
        )
    if result["attempted"]:
        logger.info(
            "通知失败重投完成：尝试 %s、成功 %s、仍失败 %s",
            result["attempted"],
            result["sent"],
            result["failed"],
        )


async def run_notification_digest_job() -> None:
    """每天一次：把 digest 级通知按收件人合成一条日报发出去（验收 24）。

    与"通知失败重投"的分工：重投管即时通道的失败补发，这里只管攒着的日报。
    没配分级策略时库里不会有 digest 行，这个任务就是一次空查询。
    """
    from app.modules.notification import service as notification_service

    result = await notification_service.send_digest()
    if result["messages"]:
        logger.info(
            "通知日报已投递：%s 人 %s 条消息，覆盖 %s 条事件（成功 %s / 未投递 %s / 失败 %s）",
            result["users"],
            result["messages"],
            result["items"],
            result["sent"],
            result["skipped"],
            result["failed"],
        )


async def run_oa_sync_job() -> None:
    """每 N 分钟：把还在审批中的 OA 实例状态拉回来（场景11 的结果回收）。

    没有实例在审批中时就是一次空查询；单个实例查询失败只记在那一行上，
    不影响其它实例，下一轮还会再试——轮询天然自愈。
    """
    from app.modules.dingtalk import service as dingtalk_service

    async with SessionLocal() as session:
        result = await dingtalk_service.sync_pending_instances(session)
        await session.commit()
    logger.info(
        "OA 审批状态同步完成：检查 %s 条，状态变更 %s 条", result["checked"], result["changed"]
    )


def _register_oa_sync_job() -> None:
    scheduler.add_job(
        run_oa_sync_job,
        "interval",
        minutes=settings.scheduler_oa_sync_minutes,
        id="oa_sync",
        name="OA 审批状态同步（周期）",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
        next_run_time=datetime.now(UTC),
    )


async def run_oa_template_watch_job() -> None:
    """每 N 分钟：比对 OA 模板的字段/审批人结构，变了给管理员发提醒。

    只做提醒，不改 CRM 的字段映射——新增字段的业务含义没法自动推断。
    """
    from app.modules.oa.template_watch import run_oa_template_watch_job as watch

    await watch()


def _register_oa_template_watch_job() -> None:
    scheduler.add_job(
        run_oa_template_watch_job,
        "interval",
        minutes=settings.scheduler_oa_template_watch_minutes,
        id="oa_template_watch",
        name="OA 模板变更检查（周期）",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )


async def run_jst_product_sync_job() -> None:
    from app.modules.product.jst_sync import run_sync
    for kind, label in (('sku', '产品'), ('bundle', '组合套装')):
        try:
            result = await run_sync(max_pages=2000, kind=kind)
            logger.info('聚水潭%s同步：新增%s 更新%s 跳过%s', label, result['created'], result['updated'], result['skipped'])
        except Exception as error:
            logger.error('聚水潭%s同步未完成，进度已保留：%s', label, type(error).__name__)


async def run_jst_shipment_sync_job() -> None:
    """每天一次：出货台账拉昨天出库 + 按配置回看修正（2026-12-09 主人口径）。

    两步各自兜底：台账同步失败由 run_sync_job 内部告警；供销已付同步失败
    在这里补发告警，避免"台账成功、金额没补上"时静默。
    """
    from app.modules.shipment.service import run_sync_job
    await run_sync_job()
    from app.modules.order.jst_paid import sync_supply_paid
    try:
        await sync_supply_paid()
    except Exception as error:  # noqa: BLE001 —— 金额同步失败要通知管理员，不能静默
        logger.exception("供销已付金额同步失败")
        from app.modules.shipment.service import send_sync_failure_alert
        await send_sync_failure_alert(error, stage="供销已付金额同步")


async def run_jst_drp_sync_job() -> None:
    """每天一次：同步聚水潭「我的分销商」档案（名字 + 负责业务员）。

    奇门分销单在订单接口是盲区，出库单只有分销商编号，这张字典补名字和业务员。
    """
    from app.modules.shipment.service import run_drp_sync_job
    await run_drp_sync_job()


async def run_jst_order_sync_job() -> None:
    """订单状态增量同步：把聚水潭最近改过的单（问题单处理、取消、发货）刷回本地。"""
    from app.modules.order.jst_order_sync import sync_recent_orders
    result = await sync_recent_orders()
    if result["fetched"]:
        logger.info('聚水潭订单状态同步：拉取%s 更新%s', result["fetched"], result["changed"])


async def run_deleted_friend_cleanup_job() -> None:
    """每日：客户删好友满 N 天，把该员工移出对应线索的跟进人。"""
    from app.modules.wecom import service as wecom_service

    async with SessionLocal() as session:
        result = await wecom_service.cleanup_deleted_friend_lead_followers(
            session, days=settings.scheduler_deleted_friend_days
        )
        await session.commit()
    if result["removed"]:
        logger.info(
            "删好友线索清理：移出 %s 条跟进关系，%s 条线索退回公海",
            result["removed"],
            result["pooled"],
        )


def start_scheduler() -> None:
    """应用启动时调用：注册周期任务并启动调度器。

    max_instances=1：上一轮还没跑完不允许并发第二轮；coalesce：错过多次
    触发只补跑一次（比如机器停了一天，开机后不会连环补跑）。
    """
    from app.modules.wecom import client as wecom_client, service as wecom_service

    wecom = wecom_client.get_client()
    wecom_events_enabled = wecom.callback_ready() and wecom.external_ready()
    if settings.jst_product_sync_enabled:
        from app.modules.product.jst_catalog_review import review
        from app.modules.product.jst_reconcile import reconcile_catalog
        scheduler.add_job(review, 'cron', hour=2, minute=40, id='jst_catalog_review',
                          kwargs={'apply': True}, name='聚水潭商品每周核对和价格同步', max_instances=1,
                          coalesce=True, misfire_grace_time=1800)
        scheduler.add_job(reconcile_catalog, 'cron', hour=3, minute=35, id='jst_catalog_reconcile',
                          name='聚水潭普通商品编码核对', max_instances=1, coalesce=True)
        scheduler.add_job(reconcile_catalog, 'cron', hour=4, minute=5, id='jst_bundle_reconcile',
                          kwargs={'kind': 'bundle'}, name='聚水潭组合商品编码核对', max_instances=1, coalesce=True)
        from app.modules.product.stocks import run_stock_sync
        scheduler.add_job(run_stock_sync, 'interval', minutes=settings.jst_product_sync_minutes,
                          id='jst_stock_sync', name='聚水潭分仓库存同步', max_instances=1,
                          coalesce=True, misfire_grace_time=3600, next_run_time=datetime.now(UTC))
        scheduler.add_job(run_jst_product_sync_job, 'interval', minutes=settings.jst_product_catalog_sync_minutes,
                          id='jst_product_sync', name='聚水潭产品同步', max_instances=1,
                          coalesce=True, misfire_grace_time=300, next_run_time=datetime.now(UTC))
    freight_enabled = bool(settings.jst_freight_start and settings.jst_freight_browser)
    if freight_enabled:
        from app.modules.order.jst_freight import sync_freight_bills
        scheduler.add_job(sync_freight_bills, 'cron', day='1-10,15,25', hour=2, minute=0,
                          id='jst_freight_bills',
                          name='聚水潭已采用运费账单', max_instances=1, coalesce=True,
                          misfire_grace_time=3600)
    if settings.jst_shipment_sync_enabled:
        from app.modules.shipment.service import run_incremental_job
        scheduler.add_job(run_incremental_job, 'cron', minute='2-59/5', second=0,
                          id='jst_shipment_delta', name='聚水潭出库增量同步',
                          max_instances=1, coalesce=True, misfire_grace_time=120)
        if settings.scheduler_enabled:
            from app.modules.analytics.customer_sales_job import run as refresh_customer_sales
            from app.modules.analytics.margin_job import run as refresh_customer_margin
            # 每 15 分钟核对一次，排在出库增量的下一分钟，避开整点和周日 01:19。
            # 秒数与每分钟业绩统计错开；启动时不立即补跑。
            second = 45 if datetime.now(UTC).second < 30 else 15
            scheduler.add_job(refresh_customer_sales, 'cron', minute='3-59/15', second=second,
                              id='customer_sales_refresh', name='客户销售汇总更新',
                              max_instances=1, coalesce=True, misfire_grace_time=30)
            # 毛利核算与销售汇总间隔三分钟，避免同时扫描出库数据。
            scheduler.add_job(refresh_customer_margin, 'cron', minute='6-59/15', second=second,
                              id='customer_margin_refresh', name='客户贡献与毛利增量核算',
                              max_instances=1, coalesce=True, misfire_grace_time=30)
        from app.modules.order.distribution_rollup import refresh as refresh_distribution
        # 分销汇总排在每日出库和分销商档案同步之后，应用重启不额外触发。
        scheduler.add_job(refresh_distribution, 'cron', hour=(settings.jst_shipment_sync_hour + 1) % 24,
                          minute=0, id='jst_distribution_rollup', name='分销订单每日汇总',
                          max_instances=1, coalesce=True, misfire_grace_time=3600)
        scheduler.add_job(run_jst_shipment_sync_job, 'cron', hour=settings.jst_shipment_sync_hour,
                          minute=0, id='jst_shipment_sync', name='出货台账同步（每日）',
                          max_instances=1, coalesce=True, misfire_grace_time=3600)
        # 档案放在台账之后半小时：台账先落昨天的单，再把分销商名字/业务员补齐
        scheduler.add_job(run_jst_drp_sync_job, 'cron', hour=settings.jst_shipment_sync_hour,
                          minute=30, id='jst_drp_sync', name='分销商档案同步（每日）',
                          max_instances=1, coalesce=True, misfire_grace_time=3600)
    if settings.jst_order_sync_enabled:
        scheduler.add_job(run_jst_order_sync_job, 'interval', minutes=settings.jst_order_sync_minutes,
                          id='jst_order_sync', name='聚水潭订单状态同步', max_instances=1,
                          coalesce=True, misfire_grace_time=300, next_run_time=datetime.now(UTC))
    if wecom_events_enabled:
        async def sync_wecom_events() -> None:
            async with SessionLocal() as session:
                await wecom_service.sync_contact_events(session)

        scheduler.add_job(sync_wecom_events, "interval", minutes=1, id="wecom_contact_events",
                          name="企微联系人变更同步", max_instances=1, coalesce=True)

    if settings.oa_task_source:
        from app.modules.oa.tasks import deliver
        scheduler.add_job(deliver, "interval", seconds=20, id="oa_followup", max_instances=1, coalesce=True)
    if not settings.scheduler_enabled:
        if settings.scheduler_oa_sync_enabled:
            _register_oa_sync_job()
            _register_oa_template_watch_job()
        if settings.oa_task_source or freight_enabled or settings.scheduler_oa_sync_enabled or wecom_events_enabled or settings.jst_product_sync_enabled or settings.jst_shipment_sync_enabled or settings.jst_order_sync_enabled:
            scheduler.start()
        logger.info("通用定时任务已关闭；OA 自动同步：%s；企微变更同步：%s",
                    settings.scheduler_oa_sync_enabled, wecom_events_enabled)
        return

    async def auto_wecom_leads():
        from app.modules.wecom.lead_import import auto_generate
        async with SessionLocal.begin() as session:
            count = await auto_generate(session)
        if count:
            logger.info("企微好友自动生成 %s 条线索", count)

    scheduler.add_job(auto_wecom_leads, "interval", minutes=1, id="wecom_auto_leads",
                      name="已同步企微好友自动生成线索", max_instances=1, coalesce=True)
    from app.modules.analytics.planning_jobs import run_weekly_plans
    scheduler.add_job(run_weekly_plans, "cron", day_of_week="mon", hour=7, minute=20,
                      id="sales_week_plan_drafts", name="销售周计划草稿（待主管确认）",
                      max_instances=1, coalesce=True, misfire_grace_time=3600)
    scheduler.add_job(
        run_auto_tasks_job,
        "cron",
        hour=settings.scheduler_task_rules_hour,
        minute=10,
        id="auto_task_rules",
        name="自动任务规则（每日）",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        run_notification_retry_job,
        "interval",
        minutes=settings.scheduler_retry_minutes,
        id="notification_retry",
        name="通知失败重投（周期）",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
    )
    scheduler.add_job(
        run_deleted_friend_cleanup_job,
        "cron",
        hour=3,
        minute=10,
        id="lead_follower_deleted_friend",
        name="删好友线索跟进人清理（每日）",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        run_notification_digest_job,
        "cron",
        hour=settings.scheduler_digest_hour,
        minute=settings.scheduler_digest_minute,
        id="notification_digest",
        name="通知日报（每日）",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    _register_oa_sync_job()
    _register_oa_template_watch_job()
    scheduler.start()
    logger.info(
        "定时任务调度已启动：自动任务规则每天 %02d:10、"
        "跟单逾期提醒每天 %02d:20、通知失败重投每 %s 分钟、"
        "通知日报每天 %02d:%02d（Asia/Shanghai）",
        settings.scheduler_task_rules_hour,
        settings.scheduler_task_rules_hour,
        settings.scheduler_retry_minutes,
        settings.scheduler_digest_hour,
        settings.scheduler_digest_minute,
    )


def stop_scheduler() -> None:
    """应用关闭时调用，避免残留线程。"""
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("定时任务调度已停止")
