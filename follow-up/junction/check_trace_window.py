"""Regression checks for attaching the diagnostic stream to its original cache epoch."""
import copy
import subprocess
import unittest
from unittest.mock import MagicMock
from trace_window import check_trace_epoch, epoch_ticks, finish_transport


class TestWindow(unittest.TestCase):
    def test_original_pid_and_start(self):
        stat = '7 (junction) S ' + '0 ' * 18 + '123 0 0'
        self.assertEqual(epoch_ticks(dict(pid=7,stat=stat), dict(pid=7), 7), 123)
        with self.assertRaises(ValueError):
            epoch_ticks(dict(pid=6,stat=stat),dict(pid=7),7)
        proof=dict(boot='boot',pid=7,argv=['fg'],config_text='conf',scheduler_argv=['ias'],
                   phase={'iokernel':{'pid':8}})
        lc=dict(tgid=7,process={'start_ticks':123},argv=['fg'],config='conf')
        ias=dict(tgid=8,argv=['ias'])
        receipt=dict(id='case',boot='boot',tgid=7,start_ticks=123,mode='switches',
                     lc_start=lc,lc_end=lc,ias_start=ias,ias_end=ias)
        check_trace_epoch(receipt,proof,'case',123,'switches')
        for k,v in [('start_ticks',124),('ias_end',dict(tgid=8,argv=['ias','noidlefastwake'])),
                    ('ias_start',dict(tgid=9,argv=['ias'])),('lc_end',dict(lc,process={'start_ticks':124}))]:
            bad=copy.deepcopy(receipt);bad[k]=v
            with self.assertRaises(ValueError):
                check_trace_epoch(bad,proof,'case',123,'switches')

    def test_timeout_reaps_owned_transport(self):
        proc=MagicMock()
        proc.wait.side_effect=[subprocess.TimeoutExpired('ssh',105),
                               subprocess.TimeoutExpired('ssh',3),-9]
        self.assertEqual(finish_transport(proc,105),(-9,True))
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()
        proc.stdin.close.assert_called_once()
        self.assertEqual(proc.wait.call_count,3)


if __name__=='__main__':
    unittest.main()
