"""聚胜算接口返回的字段必须与独立凭证校验器完全一致。"""
import json
from pathlib import Path
import subprocess

from supply_profit import FIELDS


def test_api_evidence_columns():
    keys = subprocess.check_output(
        ['node', '-e', "console.log(JSON.stringify(Object.keys(require('./profit_api.cjs').columns)))"],
        cwd=Path(__file__).resolve().parent, text=True,
    )
    assert set(json.loads(keys)) == FIELDS | {'oid', 'ref', 'type'}
