"""CSV 导出公共工具。

导出要带 BOM（utf-8-sig）：不带的话 Excel 双击打开中文全乱码。
另外给以公式字符开头的文本加前导单引号，防止 Excel 把客户名/备注当公式执行。
"""

import csv
import io

#: 会被 Excel / WPS 当成**公式起始**的字符。CSV 没有"单元格类型"，
#: 只靠引号包起来**挡不住** —— Excel 打开时照样按公式解析（第四批审查 P2 实测：
#: 客户名 `=1+1` 导出后仍是 `=1+1`，打开就是公式）。
_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def _safe_csv_text(value: object) -> object:
    """导出前给用户文本加保护；数字**原样**返回，保住数值语义。

    为什么只动字符串：`csv.writer` 写出来的是纯文本，Excel 靠"看起来像不像公式"
    来决定要不要求值。所以只要给**以公式字符开头的字符串**加一个前导单引号
    （Excel 的"强制文本"约定），公式就不会被求值；而**数值列**如果被转成字符串，
    排序、求和、透视表就全废了 —— 所以 `int` / `float` / `Decimal` 一律不动。
    """
    if isinstance(value, str) and (
        value.startswith(_FORMULA_STARTS) or value.lstrip().startswith(_FORMULA_STARTS)
    ):
        return "'" + value
    return value


def csv_bytes(rows: list[list], headers: list[str]) -> bytes:
    """生成带 BOM 的 CSV：Excel 双击打开不乱码。

    ⚠️ 这里是**全站 CSV 导出的唯一出口**（客户 / 线索 / 产品 / SKU / 费用 …），
    所以公式注入的防护也落在这里一处 —— 各模块自己转义迟早漏一个。
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([_safe_csv_text(h) for h in headers])
    writer.writerows([[_safe_csv_text(cell) for cell in row] for row in rows])
    return buffer.getvalue().encode("utf-8-sig")


__all__ = ["csv_bytes"]
