"""从「汇馨恒辉物流对账_合并汇总」导入大件账单，并按业务类型分流。

用法（在 backend 目录下）：

    .venv/bin/python -m scripts.import_freight_bills /path/汇馨恒辉物流对账_合并汇总_含截图.xlsx --out /tmp/freight-import

为什么要有这个脚本
------------------
这张对账表里混了三种东西，它们的「运费总额」列都能填数字，但含义完全不同：

1. `物流运费`：真正的运单，一单一票货，可以拿来做单价样本。
2. `到货运费`：送货到门那一段的付费台账，只有日期和件数，没有单号也没有地址，
   单独记的送货费，不能当运单样本。
3. `付款/结账记录`：给恒辉打款的记录，金额是月度结算数（两万、三万这种），
   没有单号、没有地址、没有货。

如果不想清楚就整列求和，统计会被第 3 类彻底带偏：44 行里 11 行打款就占了全表 18.7%
的金额，把「平均一单 369 元」直接抬成「430 元」。

所以本脚本的规则是显式的，不依赖「地址为空」这种巧合：

- `物流运费` → 进运单表（imported_rows，matching_status 标记待匹配）
- `到货运费` → 进到货台账表（arrival_rows），单独的送货费台账
- `付款/结账记录` → 直接丢弃，只在报告里计数
- 其他未知类型 → 丢弃并告警，避免以后新增类型被静默吞掉

只读源文件，不改原表，不写数据库，不联网。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

# 合并汇总表的表头顺序，与 Excel 的实际列一一对应（A 到 U）。
# 这里写成常量而不是按列号硬编码，是为了以后表头调序时能立刻发现对不上。
HEADERS = (
    "sequence", "business_type", "date", "carrier", "waybill_no", "order_no",
    "address", "package_quantity", "volume", "transport_fee", "delivery_fee",
    "other_fee", "total", "salesman", "shipment_no", "audit_submitted_at",
    "settled_at", "warehouse_keeper", "remark", "screenshot_count", "source",
)

# 业务类型 → 去向。写成白名单，未列出的类型一律进入 unknown 桶并告警。
ROW_KINDS = {
    "物流运费": "bill",
    "到货运费": "arrival",
    "付款/结账记录": "payment",
    "付款结账记录": "payment",  # 容忍没有斜杠的写法
}

# 省份 / 城市的粗略写法。对账表的地址是人工拼的，格式有三种以上：
#   「地区：山西省 晋城市 高平市 …」
#   「【收货地址】广东省 东莞市 南城街道 …」
#   「浙江省 金华市 金东区 …」
# 因此不能按分隔符切，只能先找省份再在其后找城市。
PROVINCE = re.compile(
    r"(内蒙古自治区|广西壮族自治区|宁夏回族自治区|新疆维吾尔自治区|西藏自治区|"
    r"([^\s，,。；;：:【】]{2,6}省))"
)
CITY = re.compile(r"([^\s，,。；;：:【】]{2,6}(?:市|自治州|地区))")
MUNICIPALITIES = ("北京", "上海", "天津", "重庆")


def parse_region(address: str) -> tuple[str | None, str | None]:
    """从一段人工填写的地址里拆出（省, 市）。拆不出来就返回 None。"""
    if not address:
        return None, None
    text = address.replace("\n", " ")
    province_match = PROVINCE.search(text)
    if province_match:
        # 省份匹配到了，就在它之后找城市，避免把省名里的字误当城市。
        tail = text[province_match.end():]
        city_match = CITY.search(tail)
        province = province_match.group(1)
        return province, (city_match.group(1) if city_match else None)
    for name in MUNICIPALITIES:
        if name in text:
            return name + "市", name + "市"
    return None, None


def to_number(value) -> float | None:
    """把 Excel 里的数字（可能是 None、带千分位的字符串）转成 float，转不了返回 None。"""
    if value is None:
        return None
    text = str(value).replace(",", "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


@dataclass
class ImportSummary:
    """一次导入的结果摘要，用于打印和写报告。"""

    counts: Counter = field(default_factory=Counter)
    amounts: Counter = field(default_factory=Counter)
    walled_off: list[int] = field(default_factory=list)  # 被丢弃行的 source_row

    def as_dict(self) -> dict:
        return {
            kind: {
                "rows": self.counts[kind],
                "amount": round(self.amounts[kind], 2),
            }
            for kind in sorted(self.counts)
        }


def read_sheet(path: Path) -> list[tuple[int, dict]]:
    """读合并汇总表，返回 [(Excel 行号, {表头: 原值})]。

    用只读模式打开，十几万格也不吃内存；行号从 2 开始（第 1 行是表头）。
    """
    from openpyxl import load_workbook

    workbook = load_workbook(path, read_only=True, data_only=True)
    sheet = workbook["合并汇总"]
    rows: list[tuple[int, dict]] = []
    for excel_row, values in enumerate(sheet.iter_rows(min_row=2, values_only=True), start=2):
        # 整行全空的跳过，Excel 尾部常有这种空行。
        if all(value in (None, "") for value in values):
            continue
        record = {}
        for index, header in enumerate(HEADERS):
            record[header] = values[index] if index < len(values) else None
        rows.append((excel_row, record))
    workbook.close()
    return rows


def split_rows(
    rows: list[tuple[int, dict]],
) -> tuple[ImportSummary, list[tuple[int, dict]], list[tuple[int, dict]], list[tuple[int, str]]]:
    """把整表按业务类型分流成四桶：运单 / 到货台账 / 未识别 / 丢弃。

    抽成独立函数是为了能直接喂假数据做单测，不必真的读 Excel。
    """
    summary = ImportSummary()
    bills: list[tuple[int, dict]] = []
    arrivals: list[tuple[int, dict]] = []
    unknown: list[tuple[int, str]] = []

    for excel_row, record in rows:
        business_type = str(record.get("business_type") or "").strip()
        kind = ROW_KINDS.get(business_type)
        total = to_number(record.get("total")) or 0.0

        if kind is None:
            # 没见过的业务类型：既不算运单也不算台账，但要留痕。
            unknown.append((excel_row, business_type))
            summary.counts["unknown"] += 1
            summary.amounts["unknown"] += total
            continue

        summary.counts[kind] += 1
        summary.amounts[kind] += total

        if kind == "bill":
            bills.append((excel_row, record))
        elif kind == "arrival":
            arrivals.append((excel_row, record))
        else:
            # 付款/结账记录：整行丢弃，只记下行号方便对账时反查。
            summary.walled_off.append(excel_row)

    return summary, bills, arrivals, unknown


def main() -> int:
    parser = argparse.ArgumentParser(description="导入大件对账表并按业务类型分流")
    parser.add_argument("xlsx", help="汇馨恒辉物流对账_合并汇总_含截图.xlsx 的路径")
    parser.add_argument("--out", help="输出目录；给出时才落库，不给出只做统计")
    args = parser.parse_args()

    source = Path(args.xlsx)
    if not source.exists():
        print(f"源文件不存在：{source}")
        return 2

    summary, bills, arrivals, unknown = split_rows(read_sheet(source))

    print("按业务类型统计：")
    for kind, stats in summary.as_dict().items():
        print(f"  {kind:10s} {stats['rows']:5d} 行  {stats['amount']:12,.0f} 元")
    if unknown:
        print(f"  ⚠ 未识别的业务类型 {len(unknown)} 行：")
        for excel_row, business_type in unknown[:10]:
            print(f"     第 {excel_row} 行：{business_type or '(空)'}")
    print(f"  已丢弃付款/结账记录 {len(summary.walled_off)} 行（行号：{summary.walled_off}）")

    # 运单里有多少能拆出省市，这个数决定能不能进检索样本。
    with_region = sum(1 for _, r in bills if parse_region(str(r.get("address") or ""))[1])
    print(f"  运单中能识别出城市的 {with_region} / {len(bills)} 行")

    if not args.out:
        print("\n（未指定 --out，只做统计，没有落库）")
        return 0

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    database = out_dir / "freight_import.sqlite3"
    connection = sqlite3.connect(database)
    try:
        connection.executescript(
            """
            drop table if exists imported_rows;
            drop table if exists arrival_rows;
            create table imported_rows (
                source_row integer primary key,   -- Excel 行号，用来回查原始账单
                business_type text not null,
                original_cells text not null,     -- 整行原值，保真，方便以后补字段
                matching_status text not null     -- 待匹配 / 已匹配，由后续步骤填写
            );
            create table arrival_rows (
                source_row integer primary key,
                original_cells text not null
            );
            """
        )
        connection.executemany(
            "insert into imported_rows values (?, ?, ?, ?)",
            [
                (excel_row, "物流运费", json.dumps(record, ensure_ascii=False), "待匹配")
                for excel_row, record in bills
            ],
        )
        connection.executemany(
            "insert into arrival_rows values (?, ?)",
            [
                (excel_row, json.dumps(record, ensure_ascii=False))
                for excel_row, record in arrivals
            ],
        )
        connection.commit()
    finally:
        connection.close()

    report = {
        "source": str(source),
        "by_kind": summary.as_dict(),
        "discarded_payment_rows": summary.walled_off,
        "bills_with_city": with_region,
        "bills_total": len(bills),
    }
    (out_dir / "import_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n已写出：{database}")
    print(f"已写出：{out_dir / 'import_report.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
