"""报价开票税费：价外相加，货款计税，费用及优惠不进入计税基数。"""
from decimal import Decimal, ROUND_HALF_UP

LABELS = {'none': '不开票', 'normal': '普票', 'special': '专票'}
CENT = Decimal('0.01')


def tax_values(version):
    kind = getattr(version, 'invoice_type', None)
    rate = getattr(version, 'invoice_tax_rate', None) or Decimal(0)
    amount = getattr(version, 'invoice_tax_amount', None) or Decimal(0)
    return {'invoice_type': kind, 'invoice_type_label': LABELS.get(kind),
            'invoice_tax_rate': format(rate, 'f') if kind else None,
            'invoice_tax_amount': amount, 'invoice_tax_amount_exact': format(amount, 'f'),
            'other_fee_excluding_tax_exact': format((version.other_charge_amount or Decimal(0)) - amount, 'f')}


def inclusive_price(price, rate):
    # 只作参考单价展示，正式税额按逐行货款到分后合计计算，避免单价舍入放大。
    return (price * (1 + (rate or Decimal(0)) / 100)).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)


def invoice_note(version):
    values = tax_values(version)
    if not values['invoice_type']:
        return ''
    return f"{values['invoice_type_label']}，税点{values['invoice_tax_rate']}%；产品单价不含税，税费按产品货款计算，已计入合计。"
