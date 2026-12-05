"""Fill only generated product placeholders from JST parent names. Default: dry run.

Run with the deployed backend interpreter and backend as working directory:
    .venv/bin/python - [--apply] < path/to/this/script.py
"""
import argparse
import asyncio
import json
from sqlalchemy import select
from app.core.audit import write_audit
from app.core.database import SessionLocal
from app.modules.product.jst_sync import read_style_names, fill_product_style_name
from app.modules.product.model import Product
from app.modules.product.service import lock_product


async def main(apply=False):
    async with SessionLocal() as session:
        products = (await session.scalars(select(Product).where(
            Product.jst_style_code.is_not(None), Product.deleted_at.is_(None)
        ).order_by(Product.id))).all()
        candidates = [(p.id, p.jst_style_code) for p in products if p.name == f'款式 {p.jst_style_code}']
    changes, missing = [], []
    for offset in range(0, len(candidates), 20):
        batch = candidates[offset:offset + 20]
        names = await read_style_names([code for _, code in batch])
        async with SessionLocal() as session:
            for product_id, code in batch:
                if code not in names:
                    missing.append(code)
                    continue
                product = await lock_product(session, product_id) if apply else await session.get(Product, product_id)
                if product is None or product.jst_style_code != code:
                    continue
                before = product.name
                if fill_product_style_name(product, names[code], apply=apply):
                    changes.append({'id': product_id, 'style': code, 'before': before, 'after': names[code]})
                    if apply:
                        await write_audit(session, operator_id=None, action='sku_master_ingest',
                                          business_type='product', business_id=product_id,
                                          before={'name': before}, after={'name': product.name}, source='INTEGRATION')
            if apply:
                await session.commit()
            else:
                await session.rollback()
        await asyncio.sleep(0.25)
    print(json.dumps({'apply': apply, 'candidates': len(candidates), 'changed': len(changes),
                      'changes': changes, 'no_source_style': missing}, ensure_ascii=False))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    asyncio.run(main(parser.parse_args().apply))
