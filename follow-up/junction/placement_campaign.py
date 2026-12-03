"""Prospective selection and execution of the fixed three-core deployment comparison."""
import argparse
import json
import os
from calibration_gate import rates
from comparisons import cells_for, freeze, run, treatment
from configs import OUT, phase
from refine import ranking
from share_stage import select, stage
from study import PORT, measure, service, verified_den
from worker_profiles import verify_config

FINAL=OUT/'hwf1-cells.csv'

def arm(label):
    return treatment(label.removesuffix('be1'),1 if label.endswith('be1') else 10)

def finalists():
    previous=OUT/'hwl1-cells.csv'
    checks=rates(previous)
    passing={g['label'] for g in checks if all(t['qualifies'] for t in checks if t['label']==g['label'])}
    ranks=ranking(previous)
    hw=[r for r in ranks if r[-1].startswith('hw') and r[-1] in passing]
    choices=[arm(select(previous)),arm(select(OUT/'bed1-cells.csv')),treatment('fast10')]
    if hw:
        choices.extend([arm(hw[0][-1]),treatment(hw[0][-1],1)])
        if len(hw)>1 and hw[1][1]-hw[0][1]<=.03:
            choices.extend([arm(hw[1][-1]),treatment(hw[1][-1],1)])
    unique=[]
    for a in choices:
        if a not in unique:unique.append(a)
    return run(freeze('hwf1',cells_for(unique,[7,8,9],4000),'fast10','calibration'))

def main():
    p=argparse.ArgumentParser();p.add_argument('action',choices=('final','stage','smoke','cal','diag','held'))
    a=p.parse_args()
    if a.action=='final':return finalists()
    if a.action=='stage':return stage(OUT/'shared-build/iokerneld',FINAL)
    from configs import share_spec
    spec=share_spec();stock=arm(spec['label']);candidate=treatment('shared',spec['be_delay'])
    if a.action=='smoke':
        os.environ.update(JUNCTION_WORKER_OUTPUT='file',JUNCTION_BE_QDELAY=str(spec['be_delay']))
        name='jf-shprobe1'
        with phase('shared'):
            verified_den(name+'-ded','shared')
            verify_config(name+'-ded','shared','file',spec['be_delay'])
            with service('junction',name,PORT,seconds=200,junction_profile='shared') as ep:
                measure(name+'-co','shared',ep,4000,77707,True,retain_failed=True)
                verify_config(name+'-co','shared','file',spec['be_delay'])
        return
    if a.action=='cal':
        return run(freeze('sharecal',cells_for([stock,candidate],[7,8,9],4000),stock['label'],'calibration'))
    if a.action=='diag':
        for role,m in [('stock',stock['mode']),('candidate','shared')]:
            os.environ.update(JUNCTION_WORKER_OUTPUT='file',JUNCTION_BE_QDELAY=str(spec['be_delay']))
            label='jf-shdiag1-'+role
            with phase(m),service('junction',label,PORT,seconds=210,junction_profile=m) as ep:
                measure(label+'-co',m,ep,4000,77709,True,diag='counters',retain_failed=True)
                verify_config(label+'-co',m,'file',spec['be_delay'])
        return
    from deployment import seal,verified_decision
    path=seal('shareh1',stock,candidate,[FINAL,OUT/'share-profile.json',OUT/'sharecal-cells.csv',OUT/'shared-build/result.json'],
              'Move stock IAS control threads to the polling core and release the former control CPU to IAS on the identical three-CPU host allocation. Compare the fixed intervention to the strongest qualifying tested stock configuration on ten new paired seeds.')
    run(path)
    verified_decision(path,OUT/'shareh1-verdict.json')
if __name__=='__main__':main()
