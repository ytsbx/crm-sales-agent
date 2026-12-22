"""上传合同、重复请求、报价版本、台账、签署前置与作废。只在隔离库执行。"""
import asyncio
from decimal import Decimal
from _acceptance_api import isolated_api


async def main():
    async with isolated_api() as (api, conn):
        from datetime import UTC, datetime
        from uuid import uuid4
        from sqlalchemy import insert, update
        from app.modules.quote.model import Quote, QuoteVersion
        from app.modules.dingtalk.model import OaInstance

        path = "contract-documents"
        missing = await api.client.post(path, json={"customer_id": api.customer, "title": "缺原件"})
        assert missing.status_code == 422 and "原文件" in missing.text, missing.text
        quote = await api.post("quotes", customer_id=api.customer)
        version = QuoteVersion.id == quote["version_id"]
        await conn.execute(update(QuoteVersion).where(version).values(total_amount=Decimal("123.45")))
        doc, body, _ = await api.contract(quote_id=quote["quote_id"], quote_version_id=quote["version_id"])
        assert doc["quote_version_id"] == quote["version_id"]
        assert doc["filled_data"]["_amount_source"] == f"quote_version:{quote['version_id']}"
        assert Decimal(doc["filled_data"]["_amount"]) == Decimal("123.45")
        assert (await api.post(path, **body))["id"] == doc["id"]
        other, _, _ = await api.contract()
        pages = [await api.get(path, customer_id=api.customer, page=i, page_size=1) for i in (1, 2)]
        assert all(page["total"] == 2 for page in pages), pages
        assert {page["items"][0]["id"] for page in pages} == {doc["id"], other["id"]}
        scoped = await api.get(path, quote_id=quote["quote_id"])
        assert [row["id"] for row in scoped["items"]] == [doc["id"]]
        detail = f"{path}/{doc['id']}"
        response = await api.client.post(detail + "/sign", json={"file_id": doc["original_file_id"]})
        assert response.status_code == 422 and "正式依据" in response.text, response.text

        # 模拟外部审批回执；合同的上传、签署和回读仍经过真实路由。
        now = datetime.now(UTC)
        await conn.execute(update(Quote).where(Quote.id == quote["quote_id"]).values(status="sent"))
        await conn.execute(update(QuoteVersion).where(QuoteVersion.id == quote["version_id"]).values(
            sent_at=now, approval_status="approved"))
        signed_id, _ = await api.upload()
        # 切换到新版本时，第一版合同仍保留原金额，但不再符合登记签署条件。
        next_id = await conn.scalar(insert(QuoteVersion).values(quote_id=quote["quote_id"],
            version_no=2, approval_status="approved", sent_at=now, created_at=now,
            total_amount=Decimal("234.56")).returning(QuoteVersion.id))
        current = update(Quote).where(Quote.id == quote["quote_id"])
        await conn.execute(current.values(current_version_id=next_id))
        stale = await api.client.post(detail + "/sign", json={"file_id": signed_id})
        assert stale.status_code == 422 and "当前版本" in stale.text, stale.text
        assert Decimal((await api.get(detail))["filled_data"]["_amount"]) == Decimal("123.45")
        await conn.execute(current.values(current_version_id=quote["version_id"]))
        blocked = await api.client.post(detail + "/sign", json={"file_id": signed_id})
        assert blocked.status_code == 422 and "审批" in blocked.text, blocked.text
        key = str(uuid4())
        await conn.execute(insert(OaInstance).values(oa_type="contract", provider="self_oa",
            inquiry_id=doc["id"], instance_id=key, idempotency_key=key, status="approved", created_at=now))
        original = await api.client.post(detail + "/sign", json={"file_id": doc["original_file_id"]})
        assert original.status_code == 422 and "原稿" in original.text, original.text
        await api.post(detail + "/sign", file_id=signed_id)
        signed = await api.get(detail)
        assert signed["status"] == "signed" and len(signed["signed_files"]) == 1, signed
        duplicate = await api.client.post(detail + "/sign", json={"file_id": signed_id})
        assert duplicate.status_code in (400, 409, 422) and "已登记签署" in duplicate.text, duplicate.text
        assert len((await api.get(detail))["signed_files"]) == 1
        detail = f"{path}/{other['id']}"
        blank = await api.client.post(detail + "/void", json={"reason": "  "})
        assert blank.status_code in (400, 422) and "原因" in blank.text, blank.text
        assert (await api.get(detail))["status"] == "draft"
        await api.post(detail + "/void", reason="验收作废")
        assert (await api.get(detail))["status"] == "void"
    print("PASS 合同原件、版本关联、防重、台账分页与筛选、签署限制、作废")


if __name__ == "__main__":
    asyncio.run(main())
