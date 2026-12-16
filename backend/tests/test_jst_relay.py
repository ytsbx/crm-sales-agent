from pathlib import Path
import importlib.util


def test_only_pinned_read_helpers():
    path = Path(__file__).resolve().parents[2] / 'ops/jst_relay/reader.py'
    spec = importlib.util.spec_from_file_location('reader', path)
    reader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reader)
    root = reader.ROOT
    assert reader.validate('jst_catalog_read.py', ['--bridge-root', root, '--page', '2'])
    assert reader.validate('jst_order_read.py', [root, '{}', '--after-sales'])
    assert reader.validate('jst_outbound_read.py', ['--bridge-root', root, '--params', '{}'])
    assert not reader.validate('jst_catalog_read.py', ['--bridge-root', root, '--bridge-root', '/tmp'])
    assert not reader.validate('jst_stock_read.py', ['/tmp'])
    for unsupported in ('report.cjs', 'export.cjs', '../jst_order_read.py', 'write.py'):
        assert not reader.validate(unsupported, [root])
