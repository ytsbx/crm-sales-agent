"""客户直接建报价，按当前聚水潭价格模型验证选品、核价、快照和下单限制。"""
import asyncio
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import insert, update
from _acceptance_api import data, isolated_api


async def main():
    async with isolated_api() as (api, conn):
        from app.modules.product.model import Product, Sku
        from app.modules.pricing.model import ProductCost, CustomerPriceRule

        # 商品来自同步。只在隔离事务准备主数据，不调用已下线的手工建商品接口。
        marker = uuid4().hex[:12]
        pid = await conn.scalar(insert(Product).values(name=marker).returning(Product.id))

        async def sku(suffix):
            return await conn.scalar(insert(Sku).values(product_id=pid, name=marker + suffix,
                sku_code=marker + suffix, status="active", jst_enabled=1).returning(Sku.id))

        stock, missing = await sku("A"), await sku("B")
        today = date.today()
        await conn.execute(insert(ProductCost).values(sku_id=stock, factory_cost=50, cost_complete=True,
            sale_price=100, effective_from=today - timedelta(days=3)))
        other = (await api.post("customers", name="验收客户-" + marker))["id"]

        async def lookup(customer, item=stock, quantity=1):
            return await api.get("pricing/lookup", customer_id=customer, sku_id=item, quantity=quantity)

        pending = await lookup(api.customer, missing)
        assert pending["status"] == "pending" and pending["unit_price"] is None, pending
        assert (await lookup(api.customer))["unit_price"] == 100
        for status, end, price in [("historical", None, 65), ("active", today - timedelta(days=1), 70),
                                   ("active", None, 85)]:
            await conn.execute(insert(CustomerPriceRule).values(customer_id=api.customer, sku_id=stock,
                status=status, effective_from=today - timedelta(days=2), effective_to=end, agreed_price=price))
        assert (await lookup(api.customer))["unit_price"] == 85
        assert (await lookup(api.customer, quantity=100))["unit_price"] == 85
        assert (await lookup(other))["unit_price"] == 100
        body = dict(customer_id=api.customer, currency="CNY", request_key=str(uuid4()),
                    stock_lines=[dict(sku_id=stock, quantity=3, quoted_price=90)])
        quote = await api.post("quotes", **body)
        assert (await api.post("quotes", **body))["quote_id"] == quote["quote_id"]
        vid = quote["version_id"]
        items = f"quote-versions/{vid}/items"
        rows = await api.get(items)
        assert len(rows) == 1 and rows[0]["sku_code"] == marker + "A", rows
        assert Decimal(str(rows[0]["quoted_price"])) == 90
        await conn.execute(update(ProductCost).where(ProductCost.sku_id == stock).values(
            sale_price=120, factory_cost=60))
        assert (await lookup(other))["unit_price"] == 120
        after = await api.get(items)
        for field in ("quoted_price", "quantity", "cost_snapshot", "sku_code"):
            assert rows[0][field] == after[0][field], field
        assert Decimal(str(after[0]["cost_snapshot"])) == 50
        # 新版本对接现有报价，旧版客户价格和金额不能被新版本编辑覆盖。
        revised = await api.post(f"quotes/{quote['quote_id']}/versions?confirm=true")
        new_items = await api.get(f"quote-versions/{revised['id']}/items")
        assert len(new_items) == 1 and new_items[0]["id"] != rows[0]["id"]
        data(await api.client.patch(f"quote-items/{new_items[0]['id']}", json={"quoted_price": 95}))
        assert Decimal(str((await api.get(items))[0]["quoted_price"])) == 90
        updated = await api.get(f"quote-versions/{revised['id']}/items")
        assert Decimal(str(updated[0]["quoted_price"])) == 95
        response = await api.client.get(f"quotes/{quote['quote_id']}/versions/{vid}/jst-order-submission")
        assert response.status_code == 422 and "已接受" in response.text, response.text
        await conn.execute(update(Sku).where(Sku.id == stock).values(manual_fields={"crm_code": None}))
        assert not any(row["id"] == stock for row in await api.get("pricing/sku-options"))
        assert (await api.get(items))[0]["sku_code"] == marker + "A"
        blocked = await api.client.post("quotes", json={**body, "request_key": str(uuid4())})
        assert blocked.status_code == 409 and "编码未维护" in blocked.text, blocked.text
    print("PASS 基本售价、客户特价、缺价、报价防重、历史快照、聚水潭下单限制、删除编码")


if __name__ == "__main__":
    asyncio.run(main())
