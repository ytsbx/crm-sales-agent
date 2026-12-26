import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import client


class ClientTest(unittest.TestCase):
    def test_no_admin_key_for_scheduled_worker(self):
        with TemporaryDirectory() as tmp, patch.object(client,'BASE',Path(tmp)):
            def config(host,filename):
                (Path(tmp)/'connection.json').write_text(json.dumps(
                    dict(host=host,identity=str(Path(tmp)/filename))))
            config('account@example.com','other')
            with self.assertRaises(ValueError):
                client.command()
            config('-option','upload_ed25519')
            with self.assertRaises(ValueError):
                client.command()
            config('account@example.com','upload_ed25519')
            args=client.command()
            for flag in ('StrictHostKeyChecking=yes','ClearAllForwardings=yes',
                         'IdentityAgent=none','ControlMaster=no','BatchMode=yes'):
                self.assertIn(flag,args)
            self.assertTrue(args[-1].endswith('/dispatch.py'))

    def test_ssh_error_hidden(self):
        class Channel:
            stderr=io.BytesIO(b'operation not permitted: sensitive file')
            def wait(self,timeout):
                return 255
        with patch.object(client,'log') as log:
            client.connect_status(Channel())
            log.assert_called_once_with('channel',255,'file-access')

    def test_no_window_or_connection_before_manual_setup(self):
        with TemporaryDirectory() as tmp, patch.object(client,'BASE',Path(tmp)), \
                patch.object(client,'allowed',return_value=True), patch.object(client.subprocess,'Popen') as proc:
            (Path(tmp)/'quiet.cjs').touch()
            client.run()
            (Path(tmp)/'quiet-profile').mkdir()
            (Path(tmp)/'paused').touch()
            client.run()
            proc.assert_not_called()
