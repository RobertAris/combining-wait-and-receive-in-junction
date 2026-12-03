"""Qualify regular captured output and observe a pair of previously tested IAS settings."""
import argparse
import os
from configs import OUT, phase
from diagnostics import run
from study import dump, expected, guest, verified_guest
from worker_profiles import profile, publish, verify_config


def main():
    parser=argparse.ArgumentParser();parser.add_argument('stage',choices=['counter','switch','sample','rx'])
    p=parser.parse_args()
    os.environ['JUNCTION_WORKER_OUTPUT']='file'
    os.environ['JUNCTION_BE_QDELAY']='10'
    tag={'counter':'rc1','switch':'sw2','sample':'pc1','rx':'rx1'}[p.stage]
    if p.stage=='counter':
        publish()
        with phase('fast10'):
            tag12='jf-file-12s-qualification'
            result=guest(tag12,12,profile('fast','file',10))
            verify_config(tag12,'fast10','file',10)
            dump(OUT/'12s-file-smoke.json',verified_guest(tag12,expected('fast')))
        run(tag,['fast10','slow50'],['counters'],77707,True)
    elif p.stage=='switch':
        run(tag,['fast10','slow50'],['switches'],77707,True)
    elif p.stage=='rx':
        run(tag,['slow50'],['tcp'],77707,False)
    else:
        run(tag,['slow50'],['sample'],77707,False)


if __name__=='__main__':
    main()
