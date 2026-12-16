import asyncio
import json
from pathlib import Path
import subprocess
import sys

import pytest
from oa121_freight_replay import replay


def row(io='1', tracking='confidential', amount='5.23', **updates):
    return {'发货时间':'2026-11-30','内部订单号':'900','店铺ID':'101','币种':'CNY',
            '物流单号':tracking,'出库单号':io,'账单运费支出':amount+' 已采用 修改运费','运费':amount,**updates}


def stream(*rows):
    return [json.dumps({'rows':[r]}) for r in rows]+[json.dumps({'total':len(rows)})]


def test_month():
    data = stream(row(),row(),row('2','other',账单运费支出='未采用'),row('3','last','0'))
    result = asyncio.run(replay(data))
    assert result['input_rows']==4 and result['duplicate_rows']==1
    assert result['adopted']==2 and result['not_adopted']==1
    assert result['stored_rows']==3 and result['matched_amount']=='5.2300'
    assert result['added_rows']==0 and result['added_amount']=='0.0000'
    assert 'confidential' not in str(result)


def test_shared_tracking_and_empty():
    out=asyncio.run(replay(stream(row(),row('2'))))
    assert out['unmatched']==2 and out['matched_amount'] is None
    assert asyncio.run(replay(stream()))['replayed'] is False


@pytest.mark.parametrize('data',[stream(row())[:-1],stream(row(),row(amount='6')),
    stream(row(币种='USD')),stream(row(发货时间='2026-12-01')),stream(row(运费='6')),
    stream(row())+stream(),stream(row())[:-1]+['{"total":2}']])
def test_fail_closed(data):
    with pytest.raises(ValueError):
        asyncio.run(replay(data))


def test_cli_redacts():
    result=subprocess.run([sys.executable,str(Path(__file__).with_name('oa121_freight_replay.py'))],
        input='\n'.join(stream(row(发货时间='confidential'))),capture_output=True,text=True)
    assert result.returncode==1 and not result.stdout and 'confidential' not in result.stderr
