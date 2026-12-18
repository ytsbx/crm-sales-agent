"""报价开票税费：货款计税，费用及优惠不进入计税基数。"""
from decimal import Decimal, ROUND_HALF_UP

LABELS = {'none': '不开票', 'normal': '普票', 'special': '专票'}
CENT = Decimal('0.01')


def goods_tax(subtotal: Decimal, rate: Decimal, *, included: bool = False) -> Decimal:
    """商品金额已含税时只拆出内含税额，按整单货款四舍五入至分。"""
    divisor = 100 + rate if included else 100
    return (subtotal * rate / divisor).quantize(CENT, rounding=ROUND_HALF_UP)


def tax_values(version):
    kind = getattr(version, 'invoice_type', None)
    rate = getattr(version, 'invoice_tax_rate', None) or Decimal(0)
    amount = getattr(version, 'invoice_tax_amount', None) or Decimal(0)
    included = bool(getattr(version, 'price_includes_tax', False))
    return {'price_includes_tax': included, 'invoice_type': kind, 'invoice_type_label': LABELS.get(kind),
            'invoice_tax_rate': format(rate, 'f') if kind else None,
            'invoice_tax_amount': amount, 'invoice_tax_amount_exact': format(amount, 'f'),
            'other_fee_excluding_tax_exact': format((version.other_charge_amount or Decimal(0)) - (0 if included else amount), 'f')}


def inclusive_price(price, rate):
    # 只作参考单价展示，正式税额按逐行货款到分后合计计算，避免单价舍入放大。
    return (price * (1 + (rate or Decimal(0)) / 100)).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)


def invoice_note(version):
    values = tax_values(version)
    if not values['invoice_type']:
        return ''
    if values['price_includes_tax']:
        return f"{values['invoice_type_label']}，税点{values['invoice_tax_rate']}%，产品单价已含税"
    return f"{values['invoice_type_label']}，税点{values['invoice_tax_rate']}%；产品单价不含税，税费按产品货款计算，已计入合计。"


def net_unit_price(gross: Decimal, rate: Decimal) -> Decimal:
    """含税单价换算为四位未税单价，整单税额仍按货款合计计算。"""
    if not rate.is_finite() or not 0 <= rate <= 100 or not gross.is_finite() or gross < 0:
        raise ValueError('单价或税点无效')
    return (gross * 100 / (100 + rate)).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
