"""用户提供的包装/快递报价表：按单包试算，不回写商品资料或历史运费。"""
import json
from collections import Counter
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from functools import lru_cache
from pathlib import Path
from statistics import median
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.core.errors import AppError, ErrorCode

D = Decimal


class WeightedPackage(BaseModel):
    model_config = ConfigDict(extra='forbid')
    weight_kg: Decimal = Field(gt=0, le=10000, decimal_places=3, allow_inf_nan=False)
    package_count: int = Field(default=1, ge=1, le=100000, strict=True)


class ExpressPackage(WeightedPackage):
    length_cm: Decimal = Field(gt=0, le=1000, decimal_places=3, allow_inf_nan=False)
    width_cm: Decimal = Field(gt=0, le=1000, decimal_places=3, allow_inf_nan=False)
    height_cm: Decimal = Field(gt=0, le=1000, decimal_places=3, allow_inf_nan=False)


class WeightEstimateRequest(WeightedPackage):
    origin: Literal['金华', '山东']
    province: str = Field(min_length=1, max_length=20)
    city: str = Field(default='', max_length=40)
    currency: Literal['CNY'] = 'CNY'


class ExpressEstimateRequest(WeightEstimateRequest, ExpressPackage):
    pass


class NamedExpressPackage(ExpressPackage):
    label: str = Field(min_length=1, max_length=64)


class NamedWeightPackage(WeightedPackage):
    label: str = Field(min_length=1, max_length=64)


class ExpressBatchEstimateRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    origin: Literal['金华', '山东']
    province: str = Field(min_length=1, max_length=20)
    city: str = Field(default='', max_length=40)
    currency: Literal['CNY'] = 'CNY'
    packages: list[NamedExpressPackage | NamedWeightPackage] = Field(min_length=1, max_length=2)
    sku_id: int | None = Field(default=None, gt=0)
    sku_quantity: Decimal | None = Field(default=None, gt=0, max_digits=16, decimal_places=3, allow_inf_nan=False)
    packaging_mode: Literal['single', 'carton', 'manual'] | None = None


def estimate_batch(payload: ExpressBatchEstimateRequest):
    common = payload.model_dump(exclude={'packages', 'sku_id', 'sku_quantity', 'packaging_mode'})
    results = []
    for package in payload.packages:
        request_type = ExpressEstimateRequest if isinstance(package, NamedExpressPackage) else WeightEstimateRequest
        results.append((package, estimate(request_type(**common, **package.model_dump(exclude={'label'})))))
    providers = [c['name'] for c in catalog()['carriers'] if c['origin'] == payload.origin]
    options, unavailable = [], []
    for provider in providers:
        parts, reasons = [], []
        for package, result in results:
            option = next((o for o in result['options'] if o['provider'] == provider), None)
            if option is None:
                reason = next(u['reason'] for u in result['unavailable'] if u['provider'] == provider)
                reasons.append(f'{package.label}：{reason}')
            else:
                parts.append({**option, 'label': package.label, 'package_count': package.package_count})
        if reasons:
            # 只报整批都可发的方案，不能漏掉尾箱后把部分费用当成整批总价。
            unavailable.append({'provider': provider, 'reason': '；'.join(reasons)})
        else:
            options.append({'provider': provider, 'total': sum((p['total'] for p in parts), D(0)), 'parts': parts,
                            'size_warning': '；'.join(p['label'] + '：' + p['size_warning']
                                                     for p in parts if p['size_warning'])})
    options.sort(key=lambda option: (option['total'], option['provider']))
    return {'currency': 'CNY', 'options': options, 'unavailable': unavailable,
            'notice': catalog()['notice'],
            'warnings': ['包裹分别计费后汇总；同一渠道须能承运所有包裹。', results[0][1]['warnings'][1]]}


@lru_cache(maxsize=1)
def catalog():
    return json.loads(Path(__file__).with_name('freight_catalog.json').read_text(encoding='utf-8'))


@lru_cache(maxsize=1)
def destinations():
    return json.loads(Path(__file__).with_name('freight_destinations.json').read_text(encoding='utf-8'))


def public_catalog():
    data = catalog()
    return {'version': data['version'], 'notice': data['notice'], 'packages': data['packages'],
            'origins': ['金华', '山东'],
            'destination_cities': destinations(),
            'provinces': sorted({p for c in data['carriers'] for p in c['provinces']}),
            'carriers': [{'name': c['name'], 'origin': c['origin']} for c in data['carriers']]}


@lru_cache(maxsize=1)
def jinhua_yto():
    return json.loads(Path(__file__).with_name('jinhua_yto.json').read_text(encoding='utf-8'))


def rounded_weight(weight, rule):
    if rule == 'integer_up':
        return weight.to_integral_value(rounding=ROUND_CEILING)
    if rule == 'integer_half_up':
        return weight.to_integral_value(rounding=ROUND_HALF_UP)
    if rule == 'half_kg_up':
        return (weight * 2).to_integral_value(rounding=ROUND_CEILING) / 2
    return weight


def estimate(payload: WeightEstimateRequest):
    sides = ([payload.length_cm, payload.width_cm, payload.height_cm]
             if isinstance(payload, ExpressEstimateRequest) else [])
    cubic_cm = sides[0] * sides[1] * sides[2] if sides else None
    options, unavailable = [], []
    known_provinces = {p for c in catalog()['carriers'] for p in c['provinces']}
    if payload.province not in known_provinces:
        raise AppError(ErrorCode.PARAM_ERROR, '请选择报价表中的目的省份', 422)
    city = payload.city.strip()
    valid_cities = destinations().get(payload.province, [])
    if city and city not in valid_cities and city.removesuffix('市') not in valid_cities:
        raise AppError(ErrorCode.PARAM_ERROR, '请选择与目的省份匹配的城市或地区', 422)
    for carrier in catalog()['carriers']:
        if carrier['origin'] != payload.origin:
            continue
        reason = None
        zone = carrier['provinces'].get(payload.province)
        if not zone:
            reason = '表内没有该目的地报价'
        # Only explicitly confirmed contract rules may affect a quote.
        divisor = carrier.get('divisor') if carrier.get('divisor_confirmed') is True else None
        volume_weight = cubic_cm / D(divisor) if sides and divisor else None
        trigger = carrier.get('volume_trigger')
        use_volume = volume_weight is not None and (sum(sides) > 90 if trigger == 'sum90' else
                      max(sides) > 50 or sum(sides) > 90 if trigger == 'side50_sum90' else True)
        raw_weight = max(payload.weight_kg, volume_weight) if use_volume else payload.weight_kg
        size_warnings = []
        if sides and carrier.get('max_side') and max(sides) > D(carrier['max_side']):
            size_warnings.append(f"最长边 {max(sides):f} cm，超过系统单边长度限制 {carrier['max_side']} cm")
        if carrier.get('max_sum') and sum(sides) > D(carrier['max_sum']):
            size_warnings.append(f"三边合计 {sum(sides):f} cm，超过系统限值 {carrier['max_sum']} cm")
        if carrier.get('max_weight') and raw_weight > D(carrier['max_weight']):
            reason = '超过表内单包计费重量范围'
        contract = jinhua_yto()
        route = contract['routes'].get(payload.province)
        first_tier = (carrier['name'] == contract['provider'] and route is not None
                      and raw_weight <= D(contract['first_kg']))
        if not first_tier and carrier.get('minimum_exclusive') and raw_weight <= D(carrier['minimum_exclusive']):
            reason = '表内未提供3kg及以内通用报价'
        tiers = carrier['zones'].get(zone, [])
        # 小件固定档按原始计费重匹配，大件每公斤收费再按渠道进位。
        tier = next((t for t in tiers if t['up_to'] is None or raw_weight <= D(t['up_to'])), None)
        if first_tier:
            tier = {'flat': contract['first_fee']}
        if tier is None:
            reason = reason or '超过表内重量档或缺少报价'
        if reason:
            unavailable.append({'provider': carrier['name'], 'reason': reason})
            continue
        flat = tier.get('flat')
        billed = raw_weight if flat is not None else rounded_weight(raw_weight, carrier['rounding'])
        base = D(flat) if flat is not None else D(tier['base'])
        rate = D(0) if flat is not None else D(tier['per_kg'])
        weight_fee = D(0) if flat is not None else billed * rate
        surcharge = D(0)
        surcharge_notes = []
        name, province, city = carrier['name'], payload.province, payload.city.strip()
        if name == '金华申通':
            if province == '上海' and D('0.3') < raw_weight <= 3:
                surcharge += D('0.8'); surcharge_notes.append('上海小件加收0.8元/票')
            if province == '北京' and raw_weight > 3:
                surcharge += max(billed - 3, D(0)); surcharge_notes.append('北京超过3kg部分加收1元/kg')
        if name == '金华韵达' and raw_weight > 3:
            if province == '上海' or (province == '广东' and city in ('深圳', '深圳市')):
                surcharge += billed * D('0.2'); surcharge_notes.append('上海/深圳加收0.2元/kg')
            if province == '北京':
                surcharge += billed * D('0.4'); surcharge_notes.append('北京加收0.4元/kg')
        if name == '山东申通':
            if province == '上海': surcharge += D('0.7'); surcharge_notes.append('上海加收0.7元/票')
            if province == '北京': surcharge += D('1.5'); surcharge_notes.append('北京加收1.5元/票')
            if raw_weight <= 3 and zone == '五区':
                surcharge += 2; surcharge_notes.append('五区3kg以内加收2元/票')
        if name == '金华极兔' and province in ('北京', '上海'):
            surcharge += 1; surcharge_notes.append('北京/上海加收1元/票')
        amount = (base + weight_fee + surcharge).quantize(D('0.01'), rounding=ROUND_HALF_UP)
        notes = list(carrier['notes']) + surcharge_notes
        if name == '山东中通' and province == '海南':
            notes.append('海南小件价格在原表中存在倒挂，当前按原值估算，建议向快递核实。')
        if first_tier:
            notes = ['按聚水潭圆通首重档计费，历史账单可能有附加费。']
        options.append({'provider': name, 'size_warning': '；'.join(size_warnings), 'amount': amount, 'total': amount * payload.package_count,
                        'chargeable_weight': raw_weight, 'billed_weight': billed,
                        'volumetric_weight': volume_weight, 'divisor': divisor,
                        'weight_basis': '体积重' if use_volume and volume_weight > payload.weight_kg else '实际重量',
                        'base_amount': base, 'weight_fee': weight_fee, 'per_kg': rate,
                        'surcharge': surcharge, 'pricing_mode': '固定重量档' if flat is not None else '面单费＋完整计费重×单价',
                        'source': contract['source'] if first_tier else carrier['source'], 'notes': notes})
    options.sort(key=lambda item: (item['total'], item['provider']))
    return {'currency': 'CNY', 'package_count': payload.package_count,
            'volume_m3': cubic_cm / D('1000000') if sides else None, 'actual_weight': payload.weight_kg,
            'options': options, 'unavailable': unavailable,
            'notice': catalog()['notice'],
            'warnings': ['每包分别计费后乘包数；相同包装才可合并试算。',
                         '未包含原表未明确的税费、包装、上门、超区及其他杂费；过期临时加收未计入。']}

# November single-parcel bills: province, billed kg, template CNY, billed CNY.
@lru_cache(maxsize=1)
def parcel_sample():
    return json.loads(Path(__file__).with_name('parcel_weight_sample.json').read_text(encoding='utf-8'))


@lru_cache(maxsize=1)
def weight_samples():
    additional = json.loads(Path(__file__).with_name('parcel_weight_3203.json').read_text(encoding='utf-8'))
    return {sample['sku_code']: sample for sample in (parcel_sample(), additional)}


def parcel_contract(sku_code):
    contract = jinhua_yto()
    reference = contract['sku_weights'].get(sku_code)
    if reference is None:
        return None
    return {key: contract[key] for key in ('origin', 'provider', 'first_fee', 'routes')} | {
        'reference_kg': reference,
    }


def corrected_weight(reference, weights):
    # Retain most of the SKU weight because parcel weights vary between batches.
    valid = [weight for weight in weights if reference / 2 <= weight <= reference * 2]
    if len(valid) < 5:
        return reference
    # A repeated billing tier is stronger evidence than small variations in measured weight.
    tier, count = Counter(valid).most_common(1)[0]
    if len(weights) >= 20 and count * 100 >= 85 * len(weights):
        return tier
    return ((reference * 3 + median(valid)) / 4).quantize(D('0.001'), rounding=ROUND_HALF_UP)


def parcel_adjustment(sku):
    if sku.express_gross_weight:
        return None
    sample = weight_samples().get(sku.sku_code)
    if not sample or sku.weight != D(sample['reference_kg']):
        return None
    bills = sample['bills']
    valid = [bill for bill in bills if sku.weight / 2 <= D(bill[1]) <= sku.weight * 2]
    weight = corrected_weight(sku.weight, [D(row[1]) for row in bills])
    if weight == sku.weight:
        return None
    return {
        'origin': sample['origin'],
        'provider': sample.get('provider'),
        # A pooled tier is only a carrier reference where that route actually billed it.
        'route_counts': dict(Counter(row[0] for row in valid if D(row[1]) == weight)),
        'provinces': sorted({row[0] for row in valid}),
        'weight_kg': weight,
        'samples': len(valid),
    }
