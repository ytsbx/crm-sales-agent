"""Only classify new CRM products from unambiguous names in the incoming page."""
from sqlalchemy import select

from app.core.audit import write_audit
from app.modules.settings.model import DictionaryItem

RULES = {
    'folding_bath': ('折叠浴桶', '七巧浴桶', '泡脚桶', '泡澡桶', '气圈浴桶', '冰浴桶', '足浴盆'),
    'outdoor_pool': ('泳池', '充气水池', '支架水池', '折叠水池'),
    'kids_toys': ('玩具池', '海洋球池', '充气玩具', '盲盒玩具', '玩具水枪'),
    'outdoor_sports': ('冰袖', '帐篷', '野餐垫', '游泳眼镜', '遮阳帽', '充气床'),
    'pet_supplies': ('宠物', '猫窝', '猫砂盆'),
    'daily_goods': ('搬家袋', '床底收纳箱', '羽绒被收纳袋', '纸巾盒', '餐盒'),
    'accessories': ('充气泵', '过滤泵', '修补工具', '保温盖', '排水管', '配件'),
}


def infer_category(name):
    if not name or any(x in name for x in ('快递费', '运费', '补差', '样品', '定制', '赠品', '套餐', '+', '＋')):
        return None
    if any(x in name for x in ('桶身', '仅棚布', '配件', '仅支架')):
        return 'accessories'
    hits = [code for code, words in RULES.items() if any(w in name for w in words)]
    return hits[0] if len(hits) == 1 else None


async def classify_new_styles(session, styles):
    candidates = []
    for product, names in styles:
        codes = {infer_category(name) for name in names}
        if len(codes) == 1 and None not in codes and not product.product_category_code and not product.deleted_at:
            candidates.append((product, codes.pop()))
    if not candidates:
        return
    enabled = set((await session.scalars(select(DictionaryItem.code).where(
        DictionaryItem.type == 'product_category', DictionaryItem.enabled.is_(True)
    ))).all())
    for product, code in candidates:
        if code in enabled:
            product.product_category_code = code
            await write_audit(session, operator_id=None, business_type='product', business_id=product.id,
                              action='update', source='SYSTEM', before={'product_category_code': None},
                              after={'product_category_code': code, 'reason': '聚水潭新款名称匹配'})
