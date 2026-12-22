"""原件逐字节回读、损坏及缺失时拒绝下载、拒绝外币报价。"""
import asyncio
from _acceptance_api import isolated_api


async def main():
    async with isolated_api() as (api, conn):
        from sqlalchemy import select
        from app.modules.file.model import FileRecord
        from app.modules.file.storage import absolute_path

        doc, _, content = await api.contract()
        url = f"contract-documents/{doc['id']}/download"
        response = await api.client.get(url)
        assert response.status_code == 200 and response.content == content
        assert response.headers["X-Contract-Source"] == "customer_original"
        key = await conn.scalar(select(FileRecord.object_key).where(FileRecord.id == doc["original_file_id"]))
        path = absolute_path(key)
        assert path.read_bytes() == content
        path.write_bytes(bytes([content[0] ^ 1]) + content[1:])
        damaged = await api.client.get(url)
        assert damaged.status_code == 410 and "校验失败" in damaged.text, damaged.text[:200]
        path.unlink()
        missing = await api.client.get(url)
        assert missing.status_code == 410 and "不可读取" in missing.text, missing.text[:200]
        bad = await api.client.post("quotes", json={"customer_id": api.customer, "currency": "USD"})
        assert bad.status_code in (400, 422) and "人民币" in bad.text, bad.text[:200]
        assert await api.post("quotes", customer_id=api.customer, currency="CNY")
    print("PASS 原件下载、同长度篡改、文件缺失、人民币限制")


if __name__ == "__main__":
    asyncio.run(main())
