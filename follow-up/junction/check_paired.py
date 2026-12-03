"""Independent arithmetic and design checks for the preregistered ten-pair decision."""
import copy
import math
import statistics
import unittest

from paired import decision


def fixture():
    cells = []
    for b in range(1, 11):
        ref = 100. + b
        for role, fraction in [('baseline', .65), ('candidate', .80)]:
            cells.append(dict(block=b, role=role, seed=78100+b, order=('AB' if b%2 else 'BA'),
                              schedule_sha256=('%064x' % b), expected_rps=4000,
                              work_mib_s=fraction*ref, common_ref_mib_s=ref,
                              first_us=102, whole_us=130, subset_first_us=115,
                              subset_whole_us=145, achieved=3999, pacing=.999, failed=0,
                              subset_achieved=3997, subset_pacing=1, subset_failed=0,
                              verified=True))
    return cells


class TestPaired(unittest.TestCase):
    def test_constant(self):
        r = decision(fixture())
        self.assertAlmostEqual(r['mean_delta'], .15)
        self.assertAlmostEqual(r['lower95'], .15)
        self.assertAlmostEqual(r['upper95'], .15)
        self.assertEqual(r['positive'], True)
        self.assertEqual(r['both_qualifying_pairs'], 10)
        self.assertAlmostEqual(r['two_sided_sign_p'], 2/1024)
        self.assertTrue(len(r['pairs']) == 10)
        self.assertEqual(r, decision(list(reversed(fixture()))))

    def test_invalid(self):
        for field, value in [('block', 11), ('seed', 77701), ('order', 'BA'),
                             ('common_ref_mib_s', 0), ('work_mib_s', math.nan),
                             ('schedule_sha256','0'*64), ('role', 'unknown')]:
            cells = fixture()
            cells[1][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                decision(cells)
        with self.assertRaises(ValueError):
            decision(fixture()[:-1])
        with self.assertRaises(ValueError):
            decision(fixture()+[fixture()[0]])

    def test_gates(self):
        for field,value in [('whole_us',201),('subset_whole_us',201),('first_us',201),('subset_first_us',201),
                            ('failed',1),('subset_failed',1),('achieved',3919),('subset_achieved',3919),
                            ('pacing',.989),('subset_pacing',.989),('verified',False)]:
            cells=fixture();cells[3][field]=value
            with self.subTest(field=field):
                r=decision(cells)
                self.assertFalse(r['positive'])
                self.assertEqual(r['both_qualifying_pairs'],9)
                self.assertAlmostEqual(r['mean_delta'],.15)

    def test_heterogeneity(self):
        cells=fixture();delta=[-.03, -.01, .02,.04,.06,.08,.12,.13,.16,.18]
        for b in range(10):
            c=cells[2*b+1]
            c['work_mib_s']=(.65+delta[b])*c['common_ref_mib_s']
        r=decision(cells)
        self.assertAlmostEqual(r['mean_delta'],statistics.mean(delta))
        self.assertLess(r['lower95'],r['mean_delta'])
        self.assertLess(r['mean_delta'],r['upper95'])
        self.assertFalse(r['positive'])
        self.assertAlmostEqual(r['two_sided_sign_p'],112/1024)

if __name__=='__main__':
    unittest.main()
