from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import install_server as install


class Budget(unittest.TestCase):
    def test_split_export_allowance_on_both_paid_jobs(self):
        path=Path(__file__).resolve().parents[1]/'jst_paid'
        with patch.object(install,'HOME',path):
            output=install.split_files()
            self.assertEqual(len(output),3)
            for job in ('paid-export', 'paid-hourly'):
                conf=install.SYSTEM/f'crm-jst-{job}.service.d'/'92-mac-split.conf'
                self.assertEqual(output[conf],f"[Service]\nBindReadOnlyPaths={install.DIR}/mac-split-recovery.py:{path}/split_recovery.py\n")
            source=output[install.DIR/'mac-split-recovery.py']
            self.assertIn('text=True, capture_output=True, timeout=175,',source)
            self.assertEqual(source.replace('timeout=175,','timeout=100,'),
                             (path/'split_recovery.py').read_text())
            main=path/'run.py'
            adapted=install.patch(main.read_text(),install.adapt()[main])
            self.assertIn('if ids and time.monotonic() + 180 < started + budget:',adapted)

    def test_unknown_deployment_never_overwritten(self):
        with TemporaryDirectory() as tmp, patch.object(install,'HOME',Path(tmp)):
            src=Path(tmp)/'split_recovery.py'
            src.write_text('revised=True')
            with self.assertRaises(ValueError):
                install.split_files()
            self.assertEqual(src.read_text(),'revised=True')
