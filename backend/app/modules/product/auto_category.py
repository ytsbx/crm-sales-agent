"""Only classify new CRM products from unambiguous names in the incoming page."""
from collections import defaultdict
import re

from sqlalchemy import select

from .model import Product, Sku
from .field_overrides import has_manual_override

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


# Only resolve existing labels. Never create new dictionary entries during sync.
ALIASES = {
    '一键折叠半透明': ('圆形G版半透明', '一键折叠浴桶半通明', '一键折叠浴桶半透明'),
    '半透明方管浴桶': ('半透明圆形方管G版', '半透明方管G版'),
    '免充气方形水池': ('免充气水池方形', '免充气水池鱼鳍方形', '免充气水池横板方形'),
    '方形充气水池': ('充气水池方形', '充气水池正方形', '充气泳池长方形'),
    '七巧圆形浴桶': ('七巧浴桶圆形', '七巧浴桶G版常规款', '七巧浴桶G版保温款',
                   '七巧浴桶G版半透明', '七巧浴桶数显G版半透明'),
    '一键折叠G版': ('圆形G版', '一键折叠浴桶G版'),
    '一键折叠椭圆': ('折叠浴桶椭圆', '圆管G版椭圆', '椭圆一键折叠'),
    '一键折叠扇形': ('折叠浴桶扇形', '扇形一键折叠'),
    '一键折叠圆形': ('折叠浴桶圆形单包', '一键折叠浴桶圆形'),
    '一键折叠伸腿款': ('一键折叠浴桶伸腿',),
    '七巧方形浴桶': ('七巧浴桶方形',),
    '七巧矩形浴盆': ('七巧浴盆矩形',),
    '圆形方管浴桶': ('圆形方管G版', '圆形方管支架一体G版'),
    '毛巾架浴桶': ('毛巾架泡澡桶',),
    '防晒冰袖': ('马蹄冰袖', '刺绣冰袖', '拼色冰袖'),
    '中空板带盖泡脚桶': ('有盖款中空板泡脚桶', '中空板泡脚桶带盖', '中空板泡脚桶织带手提带盖'),
    '中空板加棉泡脚桶': ('中空板泡脚桶加棉',),
    '塑料足浴盆': ('塑料泡脚桶',),
    '虎鲸充气泳池': ('充气泳池虎鲸',),
}


def norm(s):
    return re.sub(r'[^a-z0-9一-鿿]', '', (s or '').lower())


def unique(values):
    return next(iter(values)) if len(values) == 1 else None


class Catalog:
    def __init__(self, dictionaries, rows):
        self.mains = {}
        self.words = defaultdict(set)
        self.parents = defaultdict(set)
        self.names = defaultdict(set)
        self.images = defaultdict(set)
        self.styles = set()
        for kind, code, label in dictionaries:
            if kind == 'product_category':
                self.mains[norm(label)] = code
            else:
                self.styles.add(code)
                for word in (label, *ALIASES.get(label, ())):
                    if len(norm(word)) >= 2:
                        self.words[norm(word)].add(code)
        self.enabled = set(self.mains.values())
        for main, style, name, code, image in rows:
            if main not in self.enabled or style not in self.styles:
                continue
            self.parents[style].add(main)
            if len(norm(name)) >= 4:
                self.names[norm(name)].add(style)
            if image:
                self.images[image].add((style, code))

    def word_hits(self, text):
        words = [w for w in self.words if w in text]
        if '免充气' in text:
            words = [w for w in words if '充气' not in w or '免充气' in w]
        return {s for w in words if not any(w != v and w in v for v in words) for s in self.words[w]}

    def match(self, item):
        # A bundle's add-ons must not determine the style of its main product.
        name = item['name']
        base = re.split('[+＋]', name)[0]
        text = norm(base)
        if not text:
            return None, None
        accessory = None
        if '桶身' in text or ('池体' in text and '浴桶' in text):
            accessory = '浴桶桶身'
        elif '收纳袋' in text and '浴桶' in text:
            accessory = '浴桶收纳袋'
        elif '泡脚桶' in text and ('盖子' in text or '配件' in text):
            accessory = '泡脚桶配件'
        if '微观场景屋' in text or '微观场景屋' in (item.get('style_name') or ''):
            return None, None  # 同名款分别用于摆件和玩具
        if accessory:
            style = unique(self.words.get(accessory, set()))
            if self.parents.get(style, set()) - {'accessories'}:
                return None, None
            return 'accessories', style
        hits = self.word_hits(text)
        hits.update(self.names.get(norm(name), ()))
        if item.get('style_name') and not any(w in text for w in ('配件', '仅', '池体', '支架套装')):
            family = norm(re.split('[+＋]', item['style_name'])[0])
            hits.update(self.word_hits(family))
        if ('泳池' in text or '水池' in text) and '帐篷' in text:
            hits -= self.words.get('帐篷', set())
        # Shared stock images alone are not proof. Require a matching SKU family.
        image_rows = self.images.get(item.get('image'), ())
        if image_rows and len({s for s, _ in image_rows}) == 1:
            for style, code in image_rows:
                if len(item['code']) >= 5 and item['code'][:5] == code[:5]:
                    hits.add(style)
        style = unique(hits)
        main = infer_category(base) or self.mains.get(text)
        if '免充气' in text and ('泳池' in text or '水池' in text):
            main = 'outdoor_pool'
        if '充气水池' in text and '帐篷泳池' in text:
            main = 'outdoor_pool'
        parent = unique(self.parents.get(style, set()))
        if main and parent and main != parent:
            return None, None
        return main or parent, style


async def classify_new_styles(session, styles):
    dictionaries = (await session.execute(select(
        DictionaryItem.type, DictionaryItem.code, DictionaryItem.label
    ).where(DictionaryItem.type.in_(['product_category', 'product_style_category']),
            DictionaryItem.enabled.is_(True)))).all()
    if not dictionaries:
        return
    rows = (await session.execute(select(
        Product.product_category_code, Product.style_category_code, Sku.name, Sku.sku_code, Sku.source_image_url
    ).join(Sku, Sku.product_id == Product.id).where(
        Product.deleted_at.is_(None), Product.style_category_code.is_not(None), Sku.in_catalog()
    ))).all()
    catalog = Catalog(dictionaries, rows)
    for product, items in styles:
        if product.deleted_at or product.product_category_code or product.style_category_code or any(
            has_manual_override(product, key) for key in ('product_category_code', 'style_category_code')
        ):
            continue
        matches = [catalog.match(item) for item in items]
        main = unique({m for m, _ in matches})
        style = unique({s for _, s in matches})
        if main not in catalog.enabled:
            continue
        changes = {'product_category_code': main}
        if style and catalog.parents.get(style, set()) <= {main}:
            changes['style_category_code'] = style
        for key, value in changes.items():
            setattr(product, key, value)
        await write_audit(session, operator_id=None, business_type='product', business_id=product.id,
                          action='update', source='SYSTEM', before=dict.fromkeys(changes),
                          after={**changes, 'reason': '聚水潭新款自动分类'})
