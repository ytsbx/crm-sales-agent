"""把我方签约主体清单（xlsx）导入 company_subjects。

用法（默认**只预览不写库**，看清楚再加 --apply）：

    cd backend
    ./.venv/bin/python -m scripts.import_company_subjects --file ~/Desktop/公司主体信息.xlsx
    ./.venv/bin/python -m scripts.import_company_subjects --file ~/Desktop/公司主体信息.xlsx --apply

表头口径（跟着用户给的《公司主体信息》走）：
    公司主体名称 | 税号 | 基本户账号 | 开户行

三条规则写在最前面，因为最容易出错：

1. **"无"、"-"、空串一律当没填**。清单里确实有三行账号/开户行写的是"无"，
   要是原样入库，合同上就会印出"账　号：无"。
2. **按税号优先匹配，其次按名称**。税号是法人唯一标识，名称可能加减括号写法不同；
   先税号能避免同一家公司被导成两条。
3. **不覆盖已有的人工修改**：只补空字段，不拿表里的值去盖库里的值。
   口径是"这份表是底稿，不是权威"，谁在界面上补过法人/地址，不该被脚本冲掉。
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from sqlalchemy import func, select

from app.modules.company.model import CompanySubject

#: 表头 → 字段。顺序就是用户表的四列。
COLUMNS = {
    "公司主体名称": "name",
    "税号": "credit_code",
    "基本户账号": "bank_account",
    "开户行": "bank_name",
}

#: 这些写法都代表"没有"。
_EMPTY_TOKENS = {"", "无", "-", "—", "/", "N/A", "n/a", "NA"}


def _clean(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return None if text in _EMPTY_TOKENS else text


def read_rows(path: str | Path) -> list[dict]:
    """读 xlsx，返回规范化后的行；空名称的行直接丢弃。"""
    from openpyxl import load_workbook

    wb = load_workbook(path, data_only=True)
    ws = wb.worksheets[0]
    header = [str(c.value).strip() if c.value is not None else "" for c in ws[1]]
    index = {}
    for title, field in COLUMNS.items():
        if title not in header:
            raise SystemExit(f"表头缺少「{title}」，实际表头：{header}")
        index[field] = header.index(title)

    rows: list[dict] = []
    seen: set[str] = set()
    for raw in ws.iter_rows(min_row=2, values_only=True):
        if not any(c not in (None, "") for c in raw):
            continue
        item = {field: _clean(raw[i]) for field, i in index.items()}
        if not item["name"]:
            continue
        # 同一份表里重名/重税号的，只留第一条并提示——静默取最后一条最难查。
        key = (item.get("credit_code") or item["name"]).lower()
        if key in seen:
            print(f"  ! 表内重复，已跳过：{item['name']}")
            continue
        seen.add(key)
        rows.append(item)
    return rows


async def upsert(session, rows: list[dict], *, apply: bool) -> dict:
    """按税号→名称顺序匹配；只补空字段。"""
    created = updated = skipped = 0
    for item in rows:
        row = None
        if item.get("credit_code"):
            row = (
                await session.execute(
                    select(CompanySubject).where(
                        CompanySubject.credit_code == item["credit_code"]
                    )
                )
            ).scalar_one_or_none()
        if row is None:
            row = (
                await session.execute(
                    select(CompanySubject).where(
                        func.lower(CompanySubject.name) == item["name"].lower()
                    )
                )
            ).scalar_one_or_none()

        if row is None:
            created += 1
            if apply:
                # 第一条进库的自动当默认：否则合同页打开是空下拉。
                has_default = (
                    await session.execute(
                        select(CompanySubject.id).where(CompanySubject.is_default.is_(True)).limit(1)
                    )
                ).first()
                session.add(
                    CompanySubject(
                        name=item["name"],
                        credit_code=item.get("credit_code"),
                        bank_name=item.get("bank_name"),
                        bank_account=item.get("bank_account"),
                        is_default=has_default is None,
                    )
                )
            continue

        changed = {}
        for field in ("bank_name", "bank_account"):
            new = item.get(field)
            if new and not getattr(row, field):
                changed[field] = new
        if changed:
            updated += 1
            if apply:
                for field, value in changed.items():
                    setattr(row, field, value)
        else:
            skipped += 1

    if apply:
        await session.commit()
    return {"created": created, "updated": updated, "skipped": skipped}


async def main_async(args) -> None:
    rows = read_rows(args.file)
    print(f"读到 {len(rows)} 条主体")
    from app.core.database import SessionLocal

    # 预览也要连库：不查一遍怎么知道哪几条是新增、哪几条只是补空字段。
    # 但预览**不 commit**，只读不写。
    async with SessionLocal() as session:
        stat = await upsert(session, rows, apply=args.apply)
    if args.apply:
        print(f"已写库：新增 {stat['created']}，补全 {stat['updated']}，无变化 {stat['skipped']}")
    else:
        print(f"[预览] 将新增 {stat['created']}，补全 {stat['updated']}，无变化 {stat['skipped']}")
        print("确认无误后加 --apply 真正写入。")


def main() -> None:
    parser = argparse.ArgumentParser(description="导入我方签约主体档案")
    parser.add_argument("--file", required=True, help="xlsx 路径")
    parser.add_argument("--apply", action="store_true", help="真正写库（默认只预览）")
    asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    main()
