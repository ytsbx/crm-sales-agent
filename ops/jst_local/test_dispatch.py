import io
import json
import os
from pathlib import Path
import signal
import socket
import tempfile
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch
import dispatch as d


ID = '4' * 32


def frame(**data):
    return json.dumps(data).encode()+b'\n'


def request(op='run', key=ID):
    return frame(op=op,id=key,args=[],script='sales_report.cjs' if op=='run' else 'profit_fetch.cjs',
                 input='{}' if op=='feed' else '')


def answer(key=ID,code=0,err=''):
    return frame(id=key,code=code,err=err,out='')


class Channel(unittest.TestCase):
    def setUp(self):
        self.tx = io.BytesIO()

    def relay(self, input_data, reply, write_shutdown=True):
        a,b=socket.socketpair()
        with a,b,patch.object(d,'window',return_value=True):
            a.sendall(input_data)
            if write_shutdown:
                a.shutdown(socket.SHUT_WR)
            result = d.serve(b, io.BytesIO(reply) if isinstance(reply,bytes) else reply, self.tx)
            b.shutdown(socket.SHUT_WR)
            self.received=a.makefile('rb')
            with self.received:
                self.reply=self.received.read()
            return result

    def test_mac_exchange(self):
        self.assertIsNone(self.relay(request(),answer()))
        self.assertEqual(self.reply,answer())
        self.assertEqual(self.tx.getvalue(),request())

    def test_short_wrong_or_invalid_responses(self):
        for raw,err in [(b'',EOFError),(answer()[:-1],EOFError),(answer('wrong'),ValueError),
                        (b'[]\n',ValueError),(answer(code=True),ValueError),(answer(code=256),ValueError)]:
            with self.subTest(raw=raw),self.assertRaises(err):
                self.relay(request(),raw)
        with patch.object(d,'MAX',8),self.assertRaises(EOFError):
            self.relay(request(),answer())

    def test_no_partial_requests_forwarded(self):
        for raw,err in [(b'',EOFError),(request()[:-1],ValueError),(b'[]\n',ValueError),
                        (request(key='bad'),ValueError),(request('unknown'),ValueError)]:
            with self.subTest(raw=raw),self.assertRaises(err):
                self.relay(raw,answer())
        self.assertEqual(self.tx.getvalue(),b'')

    def test_missing_proxy_close_releases_worker_without_pausing(self):
        self.assertIsNone(self.relay(request('feed') * 2,answer()*3))
        self.assertEqual(self.reply,answer()*2)
        self.assertEqual([json.loads(s) for s in self.tx.getvalue().splitlines()],
                         [json.loads(request(op)) for op in ('feed','feed','close')])

    def test_explicit_close_once(self):
        data=request('feed')+request('close')
        self.assertIsNone(self.relay(data,answer()*2))
        self.assertEqual(self.reply,answer()*2)
        self.assertEqual(self.tx.getvalue(),data)

    def test_reset_after_reading_success_is_clean(self):
        conn=MagicMock()
        conn.makefile.return_value.__enter__.return_value.readline.side_effect=[
            request('feed'),ConnectionResetError()]
        with patch.object(d,'window',return_value=True):
            self.assertIsNone(d.serve(conn,io.BytesIO(answer()*2),self.tx))
        conn.sendall.assert_called_once_with(answer())
        self.assertEqual([json.loads(x)['op'] for x in self.tx.getvalue().splitlines()],['feed','close'])

    def test_broken_proxy_before_delivery_still_closes_worker(self):
        conn=MagicMock()
        conn.makefile.return_value.__enter__.return_value.readline.return_value=request('feed')
        conn.sendall.side_effect=BrokenPipeError()
        with patch.object(d,'window',return_value=True),self.assertRaises(BrokenPipeError):
            d.serve(conn,io.BytesIO(answer()*2),self.tx)
        self.assertEqual([json.loads(x)['op'] for x in self.tx.getvalue().splitlines()],['feed','close'])

    def test_truncated_or_crossed_feed_releases_original(self):
        for bad in [request('feed')[:-1],request('close','f'*32),request()]:
            self.tx=io.BytesIO()
            with self.subTest(bad=bad),self.assertRaises(ValueError):
                self.relay(request('feed')+bad,answer()*2)
            self.assertEqual([json.loads(x)['op'] for x in self.tx.getvalue().splitlines()],['feed','close'])
            self.assertEqual(json.loads(self.tx.getvalue().splitlines()[1])['id'],ID)

    def test_no_retry_or_close_on_broken_worker_stream(self):
        with self.assertRaises(EOFError):
            self.relay(request('feed')*2,answer()+answer()[:-1])
        self.assertEqual(self.tx.getvalue(),request('feed')*2)

    def test_close_failure_is_visible(self):
        with self.assertRaises(ConnectionError):
            self.relay(request('feed'),answer()+answer(code=1,err='CRM_LOCAL_FAILED'))

    def test_evidence_gap_does_not_pause_shift(self):
        message='CRM_ORDER_EVIDENCE_INCOMPLETE'
        self.assertEqual(self.relay(request('feed'),answer(code=21,err=message)),message)
        self.assertNotIn(message,d.PAUSE)
        self.assertEqual(self.tx.getvalue(),request('feed'))
        for problem in ['CRM_LOGIN_REQUIRED','CRM_DOCUMENT_CHANGED','CRM_COMPANY_MISMATCH',
                        'CRM_EDGE_OFFLINE','CRM_OFF_HOURS','CRM_INTERVENTION','disconnected']:
            self.assertIn(problem,d.PAUSE)

    def test_stalled_ssh_response_deadline_includes_partial_line(self):
        original=signal.getsignal(signal.SIGALRM)
        deadline=d.deadline
        r,w=os.pipe()
        with os.fdopen(r,'rb') as worker_in,os.fdopen(w,'wb') as worker_peer:
            worker_peer.write(b'{"id":')
            worker_peer.flush()
            with patch.object(d,'deadline',side_effect=lambda _: deadline(.03)),self.assertRaises(TimeoutError):
                self.relay(request(),worker_in)
        self.assertEqual(signal.getsignal(signal.SIGALRM),original)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL)[0],0)

    def test_stalled_proxy_request_is_not_forwarded(self):
        deadline=d.deadline
        with patch.object(d,'deadline',side_effect=lambda _: deadline(.03)),self.assertRaises(TimeoutError):
            self.relay(request()[:-1],answer(),write_shutdown=False)
        self.assertEqual(self.tx.getvalue(),b'')


class Verify(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=patch.object(d,'ROOT',Path(tmp.name))
        self.addCleanup(root.stop)
        root.start()
        self.marker=d.success_file('profit')
        self.result=dict(ActiveState='inactive',Result='success',ExecMainStatus='0',
                         ExecMainStartTimestampMonotonic='0')

    def test_new_attempt_removes_stale_success(self):
        self.marker.touch()
        state={}
        self.assertEqual(self.marker.name,'edge-success-crm-jst-profit.service')
        with patch.object(d,'save'),patch.object(d,'report'),patch.object(d,'status',return_value=self.result), \
                patch.object(d.subprocess,'run') as start:
            start.side_effect=lambda *a,**kw: self.assertFalse(self.marker.exists())
            d.start('profit','slot',state)
            start.assert_called_once()
            self.assertFalse(d.finish('profit',state))
            self.marker.touch()
            self.assertTrue(d.finish('profit',state))
            self.assertEqual(state['profit']['done'],'slot')

    def test_success_requires_fresh_marker_even_after_unit_gc(self):
        for inactive,old,new,blocked,marker,expected in [
              (False,'0','4',False,True,False),(True,'3','4',True,True,False),
              (True,'3','0',False,False,False),(True,'0','4',False,False,False),
              (True,'0','0',False,True,True),(True,'3','4',False,True,True)]:
            self.marker.unlink(missing_ok=True)
            if marker:
                self.marker.touch()
            state={'profit':{'attempt':5,'before':old,'pending':'slot','incomplete':blocked}}
            self.result.update(ActiveState='inactive' if inactive else 'failed',ExecMainStartTimestampMonotonic=new)
            with patch.object(d,'save'),patch.object(d,'report'),patch.object(d,'status',return_value=self.result):
                self.assertTrue(d.finish('profit',state))
            self.assertEqual('done' in state['profit'],expected)
            self.assertEqual('pending' in state['profit'],not expected)
            self.assertNotIn('before',state['profit'])

    def test_untrusted_markers_rejected(self):
        self.marker.symlink_to(Path(__file__).resolve())
        self.assertFalse(d.succeeded('profit'))
        self.marker.unlink()
        self.marker.touch()
        self.marker.chmod(0o666)
        self.assertFalse(d.succeeded('profit'))

    def test_dropped_mac_between_requests_does_not_lose_completed_work(self):
        for completed in (False,True):
            if completed:
                self.marker.touch()
            state={'profit':{'before':'0','pending':'today'}}
            server=MagicMock()
            with patch.object(d,'window',return_value=True),patch.object(d,'save') as save, \
                    patch.object(d.select,'select',return_value=([d.sys.stdin.buffer],[],[])):
                d.loop(server,50,state)
            self.assertEqual(save.called,not completed)
            self.assertEqual('incomplete' in state['profit'],not completed)
            server.accept.assert_not_called()

    def test_invalid_reply_keeps_running_job_pending(self):
        for failure in (ValueError(),EOFError(),TimeoutError(),ConnectionResetError()):
            state={'profit':{'before':'0','pending':'today'}}
            server=MagicMock()
            conn=MagicMock()
            server.accept.return_value=(conn,None)
            conn.getsockopt.return_value=d.struct.pack('3i',1234,50,50)
            with patch.object(d,'window',return_value=True),patch.object(d,'save') as save, \
                    patch.object(d.socket,'SO_PEERCRED',17,create=True), \
                    patch.object(d.select,'select',return_value=([server],[],[])), \
                    patch.object(d,'serve',side_effect=failure),patch.object(d,'report') as report:
                d.loop(server,50,state)
            self.assertTrue(state['profit']['incomplete'])
            save.assert_called_once()
            report.assert_called_once_with(phase='paused')

    def test_time(self):
        for t,yes in [('2026-12-26 09:00',True),('2026-12-27 12:00',False),('2026-12-28 18:30',False)]:
            self.assertEqual(d.window(datetime.fromisoformat(t)),yes)


class HistoryProgress(unittest.TestCase):
    def test_only_clean_progress_releases_cooldown(self):
        for code,blocked,fast in [('3',False,True),('2',False,False),('3',True,False)]:
            state={'profit-backfill':dict(before='1',attempt=1,pending='complete',incomplete=blocked)}
            result=dict(ActiveState='failed',Result='exit-code',ExecMainStatus=code,ExecMainStartTimestampMonotonic='2')
            with patch.object(d,'save'),patch.object(d,'report'),patch.object(d,'succeeded',return_value=False),patch.object(d,'status',return_value=result):
                self.assertTrue(d.finish('profit-backfill',state))
            self.assertEqual(state['profit-backfill']['failed']==0,fast)
            self.assertNotIn('done',state['profit-backfill'])
