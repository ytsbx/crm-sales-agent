import importlib.util
import sys
from pathlib import Path
from unittest.mock import Mock


def test_fixed_direct_routes(monkeypatch):
    folder = Path(__file__).resolve().parents[2] / 'ops/jst_relay'
    spec = importlib.util.spec_from_file_location("direct", folder / 'direct.py')
    direct = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(direct)
    monkeypatch.setattr(direct, 'LIB', folder)
    monkeypatch.setattr(sys, 'path', list(sys.path))
    run = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(direct.subprocess, 'run', run)
    root = '/opt/jst-erp-bridge'
    for argv in [
        ['crm-jst-client', 'jst_order_read.py', '/tmp', '{}'],
        ['crm-jst-client', 'jst_quote_upload.py', root, '{}'],
        ['crm-jst-writer', 'jst_quote_upload.py', root, '/other'],
    ]:
        monkeypatch.setattr(sys, 'argv', argv)
        assert direct.main() == 1
    run.assert_not_called()
    for args, command in [(['--probe'], 'probe'),
                          (['jst_quote_upload.py', root, '/open/jushuitan/orders/upload'], 'write'),
                          (['jst_quote_upload.py', root, '/open/jushuitan/orders/cancel'], 'cancel')]:
        monkeypatch.setattr(sys, 'argv', ['crm-jst-writer', *args])
        assert direct.main() == 0
        assert run.call_args.kwargs['env']['SSH_ORIGINAL_COMMAND'] == command
        assert Path(run.call_args.args[0][-1]).as_posix().endswith('/quote/jst_quote_upload.py')
    assert run.call_count == 3
