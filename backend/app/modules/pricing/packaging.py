"""显式包装试算：尺寸毫米、含包装重量公斤，渠道计泡除数按厘米。"""
from decimal import Decimal, ROUND_HALF_UP
from app.core.errors import AppError, ErrorCode

D = Decimal


def package_measures(sku, quantity, mode, *, weight_override=None, volume_override=None):
    if mode not in ('bulk', 'express', 'carton'):
        raise AppError(ErrorCode.PARAM_ERROR, '请选择大货或快递包装', 422)
    if mode == 'carton':
        count = sku.carton_qty
        if not count or count <= 0:
            raise AppError(ErrorCode.PARAM_ERROR, '整件发货需要填写每箱或每袋装数', 422)
        packs = quantity / D(count)
        if packs != packs.to_integral_value():
            raise AppError(ErrorCode.PARAM_ERROR, '本次数量不是整箱或整袋，请改用单件大货或快递包装试算', 422)
        sides = [sku.carton_length, sku.carton_width, sku.carton_height]
        weight = sku.carton_weight
        if weight is None or weight <= 0 or any(v is None or v <= 0 for v in sides):
            raise AppError(ErrorCode.PARAM_ERROR, '请补齐整箱或整袋尺寸和毛重，不能用单件资料替代', 422)
        if weight_override is not None or volume_override is not None:
            raise AppError(ErrorCode.PARAM_ERROR, '整件发货请维护整件资料，不使用单件临时覆盖值', 422)
        from types import SimpleNamespace
        proxy = SimpleNamespace(bulk_length=sides[0],bulk_width=sides[1],bulk_height=sides[2],bulk_gross_weight=weight)
        result = package_measures(proxy,packs,'bulk')
        return {**result,'packaging_mode':'carton','volume_source':'整箱或整袋尺寸','package_count':packs}
    label = '大货包装' if mode == 'bulk' else '快递包装'
    weight = weight_override if weight_override is not None else getattr(sku, mode + '_gross_weight', None)
    sides = [getattr(sku, mode + '_' + key, None) for key in ('length', 'width', 'height')]
    if weight is None or weight <= 0:
        raise AppError(ErrorCode.PARAM_ERROR, f'请补齐{label}的含包装重量，不能用商品净重代替', 422)
    if volume_override is None and any(v is None or v <= 0 for v in sides):
        raise AppError(ErrorCode.PARAM_ERROR, f'请补齐{label}的长宽高，不能使用其他包装尺寸代替', 422)
    unit_volume = volume_override if volume_override is not None else sides[0] * sides[1] * sides[2] / D('1000000000')
    actual = weight * quantity
    volume = unit_volume * quantity
    return {'actual_weight':actual, 'volume':volume, 'weight_missing':False,
            'volumetric_weight':D(0), 'volumetric_enabled':False,
            'chargeable_weight':actual, 'chargeable_basis':'各承运方案分别计算',
            'volumetric_ratio':D(0), 'volume_source':label + ('（本次指定体积）' if volume_override is not None else '尺寸'),
            'packaging_mode':mode, 'warnings':[]}


def channel_measures(measures, rate):
    rule = rate.weight_rule
    if rule not in ('actual', 'max_actual_volume'):
        raise ValueError('尚未确认渠道计费重量规则，请在价格中心维护')
    volume_weight = D(0)
    divisor = rate.volumetric_divisor
    if rule == 'max_actual_volume':
        if divisor is None or divisor <= 0:
            raise ValueError('尚未填写有效计泡除数，请在价格中心维护')
        volume_weight = measures['volume'] * D('1000000') / divisor
    actual = measures['actual_weight']
    charged = max(actual, volume_weight)
    # 原值比较后才收口，不提前舍入每件体积或重量。
    return {**measures, 'volumetric_weight':volume_weight,
            'volumetric_enabled':rule == 'max_actual_volume',
            'chargeable_weight':charged.quantize(D('0.0001'), rounding=ROUND_HALF_UP),
            'chargeable_basis':'体积重' if volume_weight > actual else '含包装实际重量',
            'volumetric_ratio':D('1000000') / divisor if rule == 'max_actual_volume' else D(0),
            'weight_rule':rule, 'volumetric_divisor':divisor}
