"""Known-delay fixtures in integer nanoseconds, independent of any CloudLab endpoint."""
import unittest
from residency import describe


def line(t, prev, nxt, compact=True):
    payload=(f'thr:{prev} [120] S ==> next:{nxt} [120]' if compact else
             f'prev_comm=task prev_pid={prev} prev_prio=120 prev_state=S ==> next_comm=next next_pid={nxt} next_prio=120')
    return f'task 1/{prev} [004] 2.{t:09d}: sched:sched_switch: {payload}'


events=[(-1,1,8),(3,8,7),(5,7,0),(10,0,8),(12,8,7),(14,7,8),(16,8,7),
        (18,7,0),(20,0,17),(22,17,8),(26,8,0),(30,0,8),(37,8,9)]


class TestResidency(unittest.TestCase):
    def test_known(self):
        # Shift by 10 ns only to allow positive timestamps before the window.
        for compact in (False,True):
            rows=[line(t+10,p,n,compact) for t,p,n in events]
            r=describe(rows,2000000010,2000000045,7,8)
            self.assertEqual(r['residency_ns'],dict(foreground=6,worker=16,idle=11,other=2))
            self.assertEqual(r['lc_to_worker_idle_ns'],5)
            self.assertEqual(r['lc_to_worker_idle_gaps'],1)
            self.assertEqual(r['lc_to_worker_direct'],1)
            self.assertEqual(r['window_ns'],35)

    def test_bad_clock_or_switch(self):
        rows=[line(t+10,p,n) for t,p,n in events]
        for bad in (rows[1:],rows[:-1],rows[:3]+rows[4:],
                    [s.replace('[004]','[005]') for s in rows],
                    rows[:5]+['PERF_RECORD_LOST 2 events']+rows[5:]):
            with self.assertRaises(ValueError):
                describe(bad,2000000010,2000000045,7,8)


if __name__=='__main__':
    unittest.main()
