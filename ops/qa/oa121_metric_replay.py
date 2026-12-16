"""Isolated consumer experiment, not a production OA endpoint or payroll input."""
import io
import json
from decimal import Decimal
from pathlib import Path
from django.test import SimpleTestCase
from jsonschema import Draft202012Validator, FormatChecker
from rest_framework.parsers import JSONParser

root = Path(__file__).parent
schema = json.loads((root / 'metric.schema.json').read_text())
validator = Draft202012Validator(schema, format_checker=FormatChecker())
scope = dict(tenant_id='demo', entity_ref='staff-8', metric_code='sales_net',
             period_start='2026-12-08', period_end='2026-12-09', rule_version=1, unit='CNY')


def preview(raw, *, purpose='display'):
    data = JSONParser().parse(io.BytesIO(raw))
    if not validator.is_valid(data):
        raise ValueError('invalid metric')
    if purpose != 'display' or any(data[k] != v for k, v in scope.items()):
        raise PermissionError('outside fixture scope')
    value = data['value']
    if data['status'] == 'complete':
        if value is None or not data['evidence_refs'] or data['reason'] is not None:
            raise ValueError('missing evidence')
    elif value is not None or not (data['reason'] or '').strip():
        raise ValueError('incomplete metric')
    if data['result_id'] == data['correction_of']:
        raise ValueError('self correction')
    return {'sales_net': Decimal(value) if value is not None else None,
            **{k: data[k] for k in ('status', 'reason', 'result_id', 'correction_of')}}


class ReadOnlyMetric(SimpleTestCase):
    databases = set()

    def test_roundtrip(self):
        rows = (root / 'metric.jsonl').read_bytes().splitlines()
        results = [preview(row) for row in rows]
        self.assertEqual([r['sales_net'] for r in results],
                         [Decimal('584.00'), Decimal('0.00'), None, None, None, Decimal('585.00')])
        self.assertEqual(results[-1]['correction_of'], results[0]['result_id'])
        self.assertEqual(preview(rows[0]), results[0])
        self.assertFalse(any('net_profit' in r or 'commission_amount' in r for r in results))
        with self.assertRaises(PermissionError):
            preview(rows[0], purpose='payroll')
        for changes in [dict(metric_code='net_profit'), dict(metric_code='gross_profit'),
                        dict(unit='USD'), dict(entity_ref='staff-9'), dict(tenant_id='other'),
                        dict(period_end='2026-12-10'), dict(rule_version=2), dict(net_profit='584'),
                        dict(value=None), dict(evidence_refs=[]), dict(status='partial', reason='missing')]:
            with self.subTest(changes=changes), self.assertRaises((PermissionError, ValueError)):
                preview(json.dumps({**json.loads(rows[0]), **changes}).encode())
