import asyncio,json,re
from collections import defaultdict
from os.path import commonprefix
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import SessionLocal
from app.modules.product.model import Product,Sku
async def product_display_details(session: AsyncSession, products: list[Product]) -> dict[int, dict]:
    """Read-only labels from all visible SKUs; never persist a guessed parent name."""
    if not products:
        return {}
    rows = (await session.execute(select(
        Sku.product_id, Sku.name, Sku.jst_bundle_code, Sku.source_image_url,
    ).where(Sku.product_id.in_([p.id for p in products]), Sku.deleted_at.is_(None))
      .order_by(Sku.product_id, Sku.id))).all()
    grouped = defaultdict(list)
    for row in rows:
        grouped[row.product_id].append(row)
    result = {}
    for product in products:
        skus = grouped[product.id]
        names = [re.sub(r"\s+", " ", row.name or "").strip() for row in skus]
        names = [name for name in names if name]
        is_bundle = bool(skus) and all(row.jst_bundle_code for row in skus)
        bases = [name.split("+", 1)[0].strip() for name in names] if is_bundle else names
        common = commonprefix(bases).rstrip(" -·,，、/([【（") if bases else ""
        placeholder = bool(product.jst_style_code) and product.name == f"款式 {product.jst_style_code}"
        display_name = product.name
        if placeholder and names:
            if len(set(bases)) == 1 or len(common) >= 4:
                display_name = re.sub(r"[\[\]【】]", " ", common)
                display_name = re.sub(r"\s+", " ", display_name).strip()
            else:
                display_name = "多规格商品"
        summary = ""
        if placeholder and names:
            if display_name == "多规格商品":
                unique_names = list(dict.fromkeys(names))
                summary = "包含：" + "；".join(unique_names[:2])
                if len(unique_names) > 2:
                    summary += f"等，共{len(skus)}种规格"
            elif is_bundle and len(skus) == 1 and "+" in names[0]:
                summary = "搭配：" + names[0].split("+", 1)[1].strip()
            elif len(skus) > 1:
                summary = f"{len(skus)}种配件组合" if is_bundle else f"{len(skus)}种规格，展开查看明细"
        result[product.id] = {
            "display_name": display_name, "sku_summary": summary,
            "sku_count": len(skus),
            "source_image_url": product.source_image_url or next((row.source_image_url for row in skus if row.source_image_url), None),
        }
    return result


async def main():
 async with SessionLocal() as s:
  ps=(await s.scalars(select(Product).where(Product.jst_style_code.in_(['3094QH','3343MX-B-12'])))).all()
  result=await product_display_details(s,ps)
  print(json.dumps(result,ensure_ascii=False))
  assert all(not d['display_name'].startswith('款式 ') for d in result.values())
  assert all(p.name.startswith('款式 ') for p in ps)
asyncio.run(main())
