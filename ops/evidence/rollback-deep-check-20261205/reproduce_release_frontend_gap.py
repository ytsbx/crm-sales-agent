"""Run the real release implementation against its filesystem/service test host."""
import importlib.util
import json
import contextlib
import io
from pathlib import Path

tool = Path('/Users/zhaorongkai/Desktop/CRM-Sales-Agent-V1.1/ops/deploy/test_release.py')
spec = importlib.util.spec_from_file_location('audit_release_tests', tool)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
case = module.ReleaseTests()
case.setUp()
try:
    module.write(case.host.app, 'web-dist/index.html', '<html>NEWER FRONTEND HOTFIX</html>')
    module.write(case.host.app, 'web-dist/assets/newer-ui.js', 'important_current_fix = true;')
    before = (case.host.app/'web-dist/index.html').read_text()
    module.r.preflight(case.package, case.manifest, case.host)
    with contextlib.redirect_stdout(io.StringIO()):
        case.apply()
    after = (case.host.app/'web-dist/index.html').read_text()
    frontend = {'unknown_frontend_update_rejected': False, 'before': before, 'after': after,
                'existing_frontend_index_overwritten': before != after,
                'production_accessed': False}
finally:
    case.doCleanups()

case = module.ReleaseTests()
case.setUp()
try:
    module.write(case.host.app, 'backend/app/main.py', 'important_current_backend_fix = True\n')
    try:
        module.r.preflight(case.package, case.manifest, case.host)
        backend = {'unknown_backend_update_rejected': False}
    except ValueError as error:
        backend = {'unknown_backend_update_rejected': True, 'reason': str(error), 'service_stop_called': 'stop' in case.host.events}
finally:
    case.doCleanups()

print(json.dumps({'frontend': frontend, 'backend': backend}, ensure_ascii=False, indent=2))
