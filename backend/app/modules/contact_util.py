"""跨模块复用的联系人工具与客户查重。"""

import re

from sqlalchemy import case, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.similarity import (
    CUSTOMER_SCORE_FALLBACKS, MOBILE_SEPARATORS, brand_prefix, normalize_domain,
    normalize_mobile, normalize_name_text, similarity_score,
)
from app.core.tax_no import normalize_tax_no
from app.modules.customer.model import Contact, Customer

#: 显式授权码：拿到它的人可以看**完整**联系方式（不限于自己负责/本团队的客户）。
#: 用户 2026-10-06 确认的口径是「负责人本客户、主管本团队、管理员全部；
#: 其他可见人员脱敏，完整信息需另授权」—— 这个码就是"另授权"的落点。
#: 默认不授给任何角色（管理员角色本身不受限），由管理员按需开给特定岗位。
CONTACT_FULL_PERMISSION = "customer:contact_full"

#: 脱敏后仍然保留的字段：这些是"能联系上"的必要信息，不是禁用。
#: 口径是**脱敏**而不是**隐藏**：销售看得到"有没有填手机号、是不是同一个号"，
#: 但拿不到完整号码去批量导走（方案第六节：非授权完整信息脱敏）。
_MASKED_FIELDS = {
    "mobile": "phone",
    "email": "email",
    "wechat": "wechat",
    # 阿里旺旺名称、阿里巴巴账号和微信号一样属于可联系账号：保留前 2 位，其余打码。
    "wangwang": "wechat",
    "alibaba": "wechat",
}


#: 号码里的分隔符（空格、横线、括号、加号、点）——**不参与**"藏住多少位"的判断。
#: 必须先剔掉再数数字，否则 "123    4567" 这种写法会让星号顶在空格的位置上，
#: 七个数字一位都没藏住（2026-10-07 独立复核实测）。
_NON_DIGIT = re.compile(r"\D")


def _mask_digits(digits: str) -> str:
    """按**数字个数**分档打码，返回连续数字的脱敏形式。

    刻意不保留分隔符：输出与"同样多的纯数字号码"完全一致，
    既不因为格式差异多泄露信息，结果也可预期、好写测试。
    """
    n = len(digits)
    if n == 0:
        # 填了内容但一个数字都没有（例如"待补"）：没什么可保留的
        return "***"
    if n <= 2:
        return "*" * n
    if n <= 4:
        return digits[:1] + "*" * (n - 1)
    if n <= 7:
        # 5~7 位：短号 / 不带区号的座机 → 留前 2 后 1
        return digits[:2] + "*" * (n - 3) + digits[-1]
    if n <= 10:
        # 8~10 位：带区号的座机 → 留前 3 后 3
        return digits[:3] + "*" * (n - 6) + digits[-3:]
    # 11 位及以上（手机号、带国家码的号）：保持"前 3 后 4"这个业务看惯了的形状。
    # 星号用固定的 4 个而不是按位数算 —— 不额外暴露号段长度。
    return f"{digits[:3]}****{digits[-4:]}"


def mask_contact_value(value: str | None, kind: str = "phone") -> str | None:
    """联系方式脱敏。空值原样返回（"没填"和"填了但看不到"必须区分得开）。

    - 手机号/电话：**按数字个数**分档保留，硬要求是"至少藏住一位数字"。
      11 位手机号仍是大家习惯的 `138****8000` 形状；写法里的空格、横线、
      括号一律先剔掉再数 —— 否则换个写法就能让脱敏失效。
    - 邮箱：保留首字符与域名（`z***@example.com`）。
    - 微信：保留前 2 位。

    刻意**不做**"打码成 ***"：那会让用户分不清"没填"和"没权限看"，
    于是反复去找管理员要权限，而其实是他自己没录。
    """
    text = (value or "").strip()
    if not text:
        return value
    if kind == "email":
        name, _, domain = text.partition("@")
        if not domain:
            return text[:1] + "***"
        head = name[:1] if name else ""
        return f"{head}***@{domain}"
    if kind == "wechat":
        return text[:2] + "***" if len(text) > 2 else "***"
    # 电话类：**按数字个数**分档，硬要求是"至少藏住一位数字"。
    # 演进过程（两次都栽在同一个坑上）：最早固定写 `前3 + **** + 后4`，
    # 7 位号码正好 3+4=7，星号一个数字都没挡住；改成"按长度分档"后，
    # `"123    4567"`（11 个**字符**、只有 7 个数字）又被分进最后一档，
    # 星号全压在空格上。**判据只能是数字的个数，不能是字符长度。**
    return _mask_digits(_NON_DIGIT.sub("", text))


def mask_contact_fields(payload: dict) -> dict:
    """把序列化结果里的联系方式脱敏，并标出 `contact_masked=True`。

    只动 `_MASKED_FIELDS` 里的键：其余字段（姓名、职务、是否为联系人）与
    "这个客户有哪些联系人"这一层信息仍然可见 —— 要挡的是"拿到完整号码"，
    不是"知道有这个联系人"。
    """
    masked = dict(payload)
    for field, kind in _MASKED_FIELDS.items():
        if field in masked:
            masked[field] = mask_contact_value(masked.get(field), kind)
    masked["contact_masked"] = True
    return masked


def is_masked_contact_value(field: str, value: str | None) -> bool:
    """这个值是不是**脱敏后的形状**（而不是用户真的这么填）。

    为什么要有这个判据（2026-10-12，第四轮）：脱敏是对外响应口径，可是
    `PATCH /contacts/{id}` 的入参**从来没挡过它** —— 对无权看完整号码的人是
    "读出来是 `138****8000`、改个职位再保存"，那条 UPDATE 会把
    **真实号码覆盖成星号串**，而且不可逆（审计里 before 也已经是星号）。
    前端补上编辑入口之后这条路第一次真的会被走到，所以在这里兜一道。

    判据故意**简单**：这几个字段里出现 `*` 就认定是脱敏形状 ——
    手机号、座机、邮箱、微信号里 `*` 本来就不是合法字符，真人不会这么填；
    而星号的具体形状（`138****8000` / `12*34` / `z***@x.com` / `ab***`）
    由 `_mask_digits` 的档位决定，将来改档位也不会让这条判据失效
    （**不要**在这里复刻打码规则：两处规则一定会走散）。
    """
    if field not in _MASKED_FIELDS:
        return False
    return "*" in (value or "")


async def can_view_full_contact(
    session: AsyncSession,
    user,
    *,
    customer_id: int | None,
    owner_id: int | None = None,
) -> bool:
    """当前用户能否看到这条联系人的**完整**联系方式。

    规则（2026-11-27 起客户没有默认负责人，按跟进人判）：
    - 管理员角色 / `data_scope == "all"` → 可以；
    - 持显式授权码 `customer:contact_full` → 可以；
    - 本人是该客户的有效跟进人 → 可以（"我的客户我总得能打电话"）；
    - 该客户**任一跟进人**在用户的数据范围内（主管/本团队）→ 可以；
    - 其余能看到这个客户的人（例如公海客户的所有可见者）→ **脱敏**。
    """
    from app.core.data_scope import scoped_owner_ids

    if "admin" in getattr(user, "roles", []) or user.data_scope == "all":
        return True
    if CONTACT_FULL_PERMISSION in getattr(user, "permissions", set()):
        return True

    from app.modules.customer.model import CustomerFollower

    follower_ids: list[int] = []
    if customer_id is not None:
        follower_ids = list(
            (
                await session.execute(
                    select(CustomerFollower.user_id).where(
                        CustomerFollower.customer_id == customer_id,
                        CustomerFollower.deleted_at.is_(None),
                    )
                )
            ).scalars().all()
        )
    if user.id in follower_ids:
        return True

    allowed = await scoped_owner_ids(session, user)
    if allowed is not None and any(uid in allowed for uid in follower_ids):
        return True

    # 兼容没有关联客户、只带 owner_id 的历史调用
    if customer_id is None and owner_id is not None:
        if int(owner_id) == int(user.id):
            return True
        return allowed is not None and int(owner_id) in allowed
    return False


async def full_contact_customer_ids(
    session: AsyncSession, user, customer_ids: set[int] | None
) -> set[int] | None:
    """批量判定：哪些客户的联系人可以对当前用户显示完整信息。

    返回 `None` 表示**不受限**（管理员/全量范围/显式授权）。
    规则与单条一致：本人是跟进人，或该客户任一跟进人在数据范围内。
    """
    from app.core.data_scope import scoped_owner_ids

    if "admin" in getattr(user, "roles", []) or user.data_scope == "all":
        return None
    if CONTACT_FULL_PERMISSION in getattr(user, "permissions", set()):
        return None
    ids = {int(cid) for cid in (customer_ids or set()) if cid is not None}
    if not ids:
        return set()

    allowed = await scoped_owner_ids(session, user)
    if allowed is None:
        return ids
    from app.modules.customer.model import CustomerFollower

    rows = (
        await session.execute(
            select(CustomerFollower.customer_id, CustomerFollower.user_id).where(
                CustomerFollower.customer_id.in_(ids),
                CustomerFollower.deleted_at.is_(None),
            )
        )
    ).all()
    allowed_set = set(allowed)
    result: set[int] = set()
    for cid, uid in rows:
        if uid == user.id or uid in allowed_set:
            result.add(int(cid))
    # 公海客户一律脱敏：即使历史/异常数据里还残留着一条跟进人记录，
    # 只要 `pool_status='public'` 就不能凭它拿到完整联系方式。
    public_ids = set(
        (
            await session.execute(
                select(Customer.id).where(
                    Customer.id.in_(ids), Customer.pool_status == "public"
                )
            )
        ).scalars()
    )
    result -= public_ids
    return result


async def lock_customer_row(session: AsyncSession, customer_id: int | None) -> None:
    """锁住客户行 —— **项目内取这把客户锁的唯一入口**。

    主联系人位子、联系人复用这些判断都是**客户级**的，凡是"要占这个位子"或
    "要按这个位子做判断"的动作都先经过它。谁都不许自己再写一份 `with_for_update`
    （两处各写一份，早晚会在其中一处漏掉）。
    """
    if customer_id is None:
        return
    await session.execute(
        select(Customer.id).where(Customer.id == customer_id).with_for_update()
    )


async def take_primary_slot(
    session: AsyncSession, customer_id: int | None, *, exclude: int | None = None
) -> None:
    """占住「主联系人」这个位子：**锁客户行** + 把同客户其它主联系人的标记取消。

    主联系人是**客户级**的唯一资源 —— 库上有一条部分唯一索引
    `uq_contacts_primary_per_customer` 兜底（迁移 `c3f8a1d6e9b4`）。

    ## 为什么必须在**写库之前**调

    顺序反了（先 INSERT / UPDATE、再取消别人）**这次写入自己就会撞上那条索引**，
    用户看到的是 500 —— 而实际意思只是"这个客户已经有主联系人了"。
    正确顺序永远是：**腾位 → 写入**。

    ## 为什么还要先锁客户行

    不锁的话，两个并发请求各自"腾位 + 写自己"会交错，后一个照样撞索引。
    主联系人是客户级的唯一资源，锁客户行最自然，也不引入新的锁序。

    ## `exclude` 是给"把某条已有的设为主"那条路用的

    ⚠️ 必须把**要设为主的那条自己**排掉。`take_primary_slot` 走的是 Core 的
    `UPDATE`，SQLAlchemy 不知道它动过哪个 ORM 对象；要是把自己也刷成 False，
    而内存里的 `is_primary` 又是 True（赋值没变，ORM 认为无需回写），
    库里就留下一条"谁都不是主"的联系人 —— 症状是接口回 200、主位却是空的。
    （第一版把原实现里的 `Contact.id != contact.id` 丢了，就是这么翻车的。）

    调用点（都在写库之前）：新建联系人 / 更新联系人 / 转化时内部建联系人，
    这三个是"新记录还没进库"，`exclude=None` 即可；
    `customer.service.set_primary_contact` 传 `exclude=contact.id`。
    """
    if customer_id is None:
        return
    await lock_customer_row(session, customer_id)
    stmt = Contact.__table__.update().where(
        Contact.customer_id == customer_id,
        Contact.deleted_at.is_(None),
        Contact.is_primary.is_(True),
    )
    if exclude is not None:
        stmt = stmt.where(Contact.id != exclude)
    await session.execute(stmt.values(is_primary=False))


async def create_contact_for_customer(
    session: AsyncSession,
    *,
    customer_id: int,
    name: str,
    title: str | None = None,
    department: str | None = None,
    mobile: str | None = None,
    email: str | None = None,
    wechat: str | None = None,
    wangwang: str | None = None,
    alibaba: str | None = None,
    owner_id: int | None = None,
    source: str | None = None,
    is_primary: bool | None = None,
) -> Contact:
    """创建联系人。

    2026-12-08 主人口径：界面不再区分「主联系人」，新联系人默认不占主位；
    只有显式传 `is_primary=True` 的兼容调用才走原来的主位逻辑。
    """
    if is_primary is None:
        is_primary = False

    if is_primary:
        await take_primary_slot(session, customer_id)

    contact = Contact(
        customer_id=customer_id,
        name=name,
        title=title,
        department=department,
        mobile=mobile,
        email=email,
        wechat=wechat,
        wangwang=wangwang,
        alibaba=alibaba,
        owner_id=owner_id,
        source=source,
        is_primary=is_primary,
    )
    session.add(contact)
    await session.flush()
    return contact


def _replace_chars(column, characters):
    for character in characters:
        column = func.replace(column, character, "")
    return column


def _normalized_width(column, postgresql: bool):
    if postgresql:
        return func.normalize(column, literal_column("NFKC"))
    return func.replace(func.replace(func.replace(column, "（", "("), "）", ")"), "　", " ")


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def find_exact_company_customer(
    session: AsyncSession, *, company_name: str | None
) -> Customer | None:
    """企业客户「全称完全一致」的硬性查重（2026-12-12 主人口径）。

    与 `find_duplicate_customers` 的模糊打分不同，这里要的是**归一后完全相同**：
    全半角统一（NFKC）、去掉空白、英文转小写，命中 `name` 或 `short_name` 任意一条就算。
    只给企业客户用 —— 个人客户重名很正常（两个李娜），不能按同名拦。

    用途：新建客户前先查一次，命中就直接拒绝建档，避免同一家公司被两个业务员
    各建一份、订单和跟进记录挂在不同档案上。
    """
    key = normalize_name_text(company_name)
    if not key:
        return None
    postgresql = session.get_bind().dialect.name == "postgresql"
    # 列和入参必须用同一套归一（NFKC + 去空白 + 小写），否则「（」与「(」、
    # 「ＡＢＣ」与「ABC」会被判成两家。PG 不能对列直接调 Python，只能下推 NFKC。
    columns = [
        func.lower(_replace_chars(_normalized_width(column, postgresql), " \t\n\r"))
        for column in (Customer.name, Customer.short_name)
    ]
    return await session.scalar(
        select(Customer)
        .where(Customer.status == "active", or_(*(column == key for column in columns)))
        .order_by(Customer.id)
        .limit(1)
    )


async def customer_match_mobile(session: AsyncSession, customer_id: int) -> str | None:
    """这个客户用来查重的手机号：先看联系人，其次看客户档案本身。

    个人客户不建联系人（2026-12-05），手机号记在 `customers.phone` 上；
    只查联系人会让这批人查重时永远"没有手机号"，同一个买家被反复建档。
    """
    mobile = await session.scalar(
        select(Contact.mobile)
        .where(
            Contact.customer_id == customer_id,
            Contact.deleted_at.is_(None),
            func.trim(Contact.mobile) != "",
        )
        .order_by(Contact.id)
        .limit(1)
    )
    if mobile:
        return mobile
    own = await session.scalar(
        select(Customer.phone).where(Customer.id == customer_id)
    )
    return own or None


async def find_duplicate_customers(
    session: AsyncSession,
    *,
    company_name: str | None,
    mobile: str | None,
    customer_type: str | None = None,
    tax_no: str | None = None,
    domain: str | None = None,
    address: str | None = None,
    limit: int = 5,
    owner_ids: list[int] | None = None,
    exclude_id: int | None = None,
) -> list[dict]:
    """找疑似重复客户：先宽松捞候选，再用加权规则打分排序。

    打分权重与阈值从系统配置读（dedup_scoring），业务可调；
    返回的 score / reasons 会直接显示在界面上，业务能看到"为什么判它疑似"。

    `owner_ids`：调用者的数据范围（`scoped_owner_ids` 的结果）。**传 None 表示全量**
    （管理员/财务，或系统同步这类本来就要匹配全库的场景）。
    这个函数原来没有 user 概念，"先宽松捞候选"就直接捞了全库，返回里还带着
    客户名、等级、地区、负责人——业务员拿名称前缀/手机/税号就能把全公司客户
    枚举出来。与客户/线索模块"公海对所有有查看权限的人可见"的口径一致：
    无负责人的客户始终参与候选。
    """
    from app.modules.settings import service as settings_service

    weights = await settings_service.get_setting(session, "dedup_scoring")
    threshold = int(weights.get("threshold", CUSTOMER_SCORE_FALLBACKS["threshold"]))

    postgresql = session.get_bind().dialect.name == "postgresql"
    conditions = []
    exact = []
    name_key = normalize_name_text(company_name)
    if name_key:
        name_columns = [
            _replace_chars(_normalized_width(column, postgresql), " \t\n\r")
            for column in (Customer.name, Customer.short_name)
        ]
        name = _escape_like(name_key)
        conditions.extend(column.ilike(f"%{name}%", escape="\\") for column in name_columns)
        head = _escape_like(name_key[:4])
        if len(name_key) >= 2:
            conditions.append(name_columns[0].ilike(f"%{head}%", escape="\\"))
        # 商号前缀：去掉"深圳市/广东省"这类地域词之后的前 3 个字。
        # 只按全名/前 4 字，会把「臣烨泰科技」和「臣烨泰有限公司」这种
        # 简称对全称的情况漏掉；只按地域后的前缀，又会把同城公司捞进来，
        # 所以仍由后面的打分决定，这里只负责别漏。
        brand = _escape_like(brand_prefix(company_name))
        if len(brand) >= 3:
            conditions.extend(column.ilike(f"%{brand}%", escape="\\") for column in name_columns)
    mobile_key = normalize_mobile(mobile)
    if mobile_key:
        mobile_column = _replace_chars(_normalized_width(Contact.mobile, postgresql), MOBILE_SEPARATORS)
        mobile_keys = [mobile_key]
        if re.fullmatch(r"1[0-9]{10}", mobile_key):
            mobile_keys.append(f"+86{mobile_key}")
        contact_customer_ids = select(Contact.customer_id).where(
            mobile_column.in_(mobile_keys), Contact.deleted_at.is_(None)
        )
        # 个人客户的号码在客户档案上，不在联系人里 —— 两条都要能命中。
        customer_mobile_column = _replace_chars(
            _normalized_width(Customer.phone, postgresql), MOBILE_SEPARATORS
        )
        exact.append(or_(
            Customer.id.in_(contact_customer_ids),
            customer_mobile_column.in_(mobile_keys),
        ))
    tax_key = normalize_tax_no(tax_no)
    if tax_key:
        tax_column = func.upper(_replace_chars(_normalized_width(Customer.tax_no, postgresql), " \t\n\r"))
        exact.append(tax_column == tax_key)
    domain_key = normalize_domain(domain)
    if domain_key:
        domain_column = func.lower(func.trim(Customer.domain))
        domain_column = case(
            (domain_column.like("https://%"), func.substr(domain_column, 9)),
            (domain_column.like("http://%"), func.substr(domain_column, 8)),
            else_=domain_column,
        )
        domain_column = case(
            (domain_column.like("www.%"), func.substr(domain_column, 5)),
            else_=domain_column,
        )
        host = _escape_like(domain_key)
        exact.append(or_(domain_column.in_([domain_key, f"{domain_key}."]), *(
            domain_column.like(f"{host}{delimiter}%", escape="\\")
            for delimiter in ("/", ":", "?", "#", "./", ".:", ".?", ".#")
        )))
    conditions.extend(exact)
    if not conditions:
        return []

    stmt = select(Customer).where(Customer.deleted_at.is_(None), or_(*conditions))
    if exclude_id is not None:
        stmt = stmt.where(Customer.id != exclude_id)
    if exact:
        stmt = stmt.order_by(case((or_(*exact), 0), else_=1))
    if owner_ids is not None:
        # 跟进人范围 + 公海（`pool_status='public'` 对所有人可见）；
        # 漏掉公海会让"我查重查不到、但列表里翻得到"，用户会以为系统丢数据。
        from app.modules.customer.visibility import customer_scope_clause_from

        stmt = stmt.where(customer_scope_clause_from(owner_ids))
    rows = (await session.execute(stmt.order_by(Customer.id).limit(max(limit * 4, 20)))).scalars().all()

    # 取候选客户的主联系人手机号，参与打分
    candidate_ids = [row.id for row in rows]
    # 个人客户没有联系人：把他自己的 phone/email 当成一条"联系人"参与打分，
    # 否则个人客户在查重里永远拿不到"同号"这一条理由。
    self_rows = [
        (row.id, row.phone, row.email)
        for row in rows
        if (row.customer_type == "个人") and (row.phone or row.email)
    ]
    contact_rows = (
        await session.execute(
            select(Contact.customer_id, Contact.mobile, Contact.email).where(
                Contact.customer_id.in_(candidate_ids), Contact.deleted_at.is_(None)
            )
        )
    ).all() if candidate_ids else []
    contact_index: dict[int, list[dict]] = {}
    for customer_id, contact_mobile, contact_email in [*contact_rows, *self_rows]:
        contact_index.setdefault(int(customer_id), []).append(
            {"mobile": contact_mobile, "email": contact_email}
        )

    scored: list[dict] = []
    for customer in rows:
        best_score, best_reasons = 0, []
        my_mobile = mobile or ""
        candidates = contact_index.get(customer.id) or [{}]
        for contact in candidates:
            score, reasons = similarity_score(
                left={
                    "name": company_name,
                    "customer_type": customer_type,
                    "mobile": my_mobile,
                    "tax_no": tax_no,
                    "domain": domain,
                    "address": address,
                },
                right={
                    "name": customer.name,
                    "customer_type": customer.customer_type,
                    "mobile": contact.get("mobile"),
                    "tax_no": customer.tax_no,
                    "domain": customer.domain,
                    "address": customer.address,
                },
                weights=weights,
            )
            if score > best_score:
                best_score, best_reasons = score, reasons
        if best_score > 0 and best_score >= threshold:
            scored.append(
                {
                    "id": customer.id,
                    "name": customer.name,
                    "level": customer.level,
                    "region": customer.region,
                    "owner_id": None,  # 客户没有默认负责人
                    "pool_status": customer.pool_status,
                    "score": best_score,
                    "reasons": best_reasons,
                }
            )

    scored.sort(key=lambda item: -item["score"])
    return scored[:limit]


async def find_contact_in_customer(
    session: AsyncSession,
    *,
    customer_id: int,
    mobile: str | None = None,
    email: str | None = None,
) -> Contact | None:
    """这个客户下有没有**同一个自然人**（手机号或邮箱完全一致）？有就返回那条。

    线索转化时用来避免建出重复联系人：同一个手机号在同一个客户下出现两次，
    几乎只会是重复录入 —— 直接复用那一条，不再新建。

    ⚠️ **只在同一个客户内查，不做跨客户匹配。** 同一个人完全可以同时在两家
    客户处任职，"跨客户同号"是正常业务，拿它拦转化会误伤；那一类重复该走
    **客户合并**，不是联系人复用。
    （所以这里没有直接用 `find_duplicate_contacts` —— 那个是跨客户、还要过
    数据范围与打分阈值的，口径不一样。）

    有主联系人就优先返回它：转化时把线索里的联系人接到已有的主联系人上，
    比另建一条更像业务实际。
    """
    conditions = []
    mobile_key = (mobile or "").strip()
    email_key = (email or "").strip().lower()
    if mobile_key:
        conditions.append(Contact.mobile == mobile_key)
    if email_key:
        conditions.append(Contact.email == email_key)
    if not conditions:
        return None
    return (
        await session.execute(
            select(Contact)
            .where(
                Contact.customer_id == customer_id,
                Contact.deleted_at.is_(None),
                or_(*conditions),
            )
            .order_by(Contact.id.asc())
            .limit(1)
        )
    ).scalars().first()


async def find_duplicate_contacts(
    session: AsyncSession,
    *,
    user,
    name: str | None,
    mobile: str | None = None,
    email: str | None = None,
    limit: int = 5,
) -> list[dict]:
    """找疑似重复联系人（PRD §5.4 线索转化第 2 步"联系人查重"）。

    ## 为什么手机号/邮箱一致就判重，不走阈值

    `dedup_scoring` 的权重是给**客户**定的：客户靠公司名（70）+ 税号（60）
    识别，手机号只是辅助（45）。联系人不适用这一套 —— 没有税号，
    而"手机号一致"几乎就是同一个自然人。

    直接套阈值会得出荒谬结果：阈值 50 > 手机号权重 45，
    **手机号完全一致也查不出来**，查重形同虚设。

    所以这里的口径是：
      - 手机号或邮箱**完全一致** → 判重（这两个是唯一性标识）；
      - 只有姓名 → 走加权打分 + 阈值（人名重名很常见，必须保守）。

    只搜当前用户数据范围内的联系人（联系人跟随所属客户的数据范围；
    没有客户的"待归一"联系人不属于任何人，也一并纳入 —— 它们正是最可能
    造成重复的那一批）。
    """
    from app.core.data_scope import scoped_owner_ids
    from app.modules.settings import service as settings_service

    weights = await settings_service.get_setting(session, "dedup_scoring")
    threshold = int(weights.get("threshold", 50))

    mobile_key = (mobile or "").strip()
    email_key = (email or "").strip().lower()
    name_key = (name or "").strip()

    exact = []
    if mobile_key:
        exact.append(Contact.mobile == mobile_key)
    if email_key:
        exact.append(Contact.email == email_key)
    conditions = [*exact]
    if name_key:
        conditions.append(Contact.name.ilike(f"%{name_key}%"))
    if not conditions:
        return []

    stmt = select(Contact).where(Contact.deleted_at.is_(None), or_(*conditions))
    if exact:
        stmt = stmt.order_by(case((or_(*exact), 0), else_=1))
    # 数据范围：联系人跟着客户走；没客户的也放行
    owner_ids = await scoped_owner_ids(session, user)
    if owner_ids is not None:
        from app.modules.customer.visibility import customer_scope_clause_from

        allowed_customers = select(Customer.id).where(
            customer_scope_clause_from(owner_ids)
        )
        stmt = stmt.where(or_(Contact.customer_id.is_(None), Contact.customer_id.in_(allowed_customers)))
    visible = (await session.execute(stmt.order_by(Contact.id).limit(max(limit * 4, 20)))).scalars().all()

    scored: list[dict] = []
    for contact in visible:
        score = 0
        reasons: list[str] = []

        strong = False
        if mobile_key and (contact.mobile or "").strip() == mobile_key:
            reasons.append("手机号一致")
            strong = True
        if email_key and (contact.email or "").strip().lower() == email_key:
            reasons.append("邮箱一致")
            strong = True

        if strong:
            score = 100
        elif name_key:
            # 人名不比公司名：不能用 similarity_score 那套（它的 name 权重
            # 是按"公司名去掉有限公司后缀"定的），否则"张伟"和"张伟明"会被
            # 判成高度相似。这里只做"完全一致 / 互相包含"两档。
            actual = (contact.name or "").strip()
            if actual:
                if name_key == actual:
                    score += int(weights.get("weight_name_exact", 70))
                    reasons.append("姓名一致")
                elif name_key in actual or actual in name_key:
                    score += int(weights.get("weight_name_contains", 55))
                    reasons.append("姓名互相包含")

        if score >= threshold:
            scored.append(
                {
                    "id": contact.id,
                    "name": contact.name,
                    "customer_id": contact.customer_id,
                    "mobile": contact.mobile,
                    "email": contact.email,
                    "is_primary": contact.is_primary,
                    "score": min(score, 100),
                    "reasons": reasons,
                }
            )

    # ⚠️ **联系方式要脱敏**（2026-10-14 审查修）。
    #
    # 这个出口原来把 `contact.mobile` / `contact.email` 原样放进响应，
    # 完全没过 `mask_contact_fields` —— 于是它成了脱敏口径的**第六个出口**：
    # `can_view_full_contact` 的注释写着“联系人列表、详情、搜索、AI 工具、导出
    # 是五个入口，各写一份必然有一份忘了脱敏 —— 而『忘掉的那一份』就是泄漏面”，
    # 而查重这一份就是漏掉的那个。
    #
    # 触发面不小：任何只有 `customer:view` 的人（含 self 范围的业务员）
    # 在客户详情 → 联系人 → 新建联系人 → 「按已填内容查重」里输一个姓，
    # `name_key in actual` 即命中（阈值 50），就能拿到数据范围内联系人的**完整手机号**，
    # 而同一个人在联系人列表里显示的是 `138****8000`。
    #
    # 判据与其它出口**同一处**：`full_contact_customer_ids` 返回 `None` = 不受限
    # （管理员 / 全量范围 / 显式授权 `customer:contact_full`）；
    # 否则只有“负责人本人与其主管团队”的客户例外。
    # `customer_id` 为空的联系人（线索转化中间态）按**脱敏**处理 ——
    # 与 `full_contact_customer_ids` 的既有判据一致（无负责人的客户没有豁免档）。
    full_ids = await full_contact_customer_ids(
        session, user, {int(c.customer_id) for c in visible if c.customer_id}
    )
    if full_ids is not None:
        for item in scored:
            cid = item.get("customer_id")
            if cid is None or int(cid) not in full_ids:
                item.update(mask_contact_fields(item))

    scored.sort(key=lambda item: -item["score"])
    return scored[:limit]

