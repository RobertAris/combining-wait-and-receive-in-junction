"""A prespecified equal-rate 64-byte grid; yield the pair at closed case boundaries."""
import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import time
import max_throughput as base
import refined_capacity as refined

ROOT=base.ROOT/'fixed-64'
RATES=(400000,560000,760000,960000)
DOC=Path(__file__).with_name('fixed-64.md')


@dataclass(frozen=True)
class Case(base.Case):
    @property
    def port(self):
        target=self.rate*4//5 if self.mode=='linux' else self.rate
        return 43100+12*RATES.index(target)+3*('direct','native','linux').index(self.mode)+self.rep


def schedule():
    for rep in (1,2,3):
        for rate in (reversed(RATES) if rep%2 else RATES):
            yield Case('linux',64,rate*5//4,rep)
    for rep in (1,2,3):
        for rate in (RATES if rep%2 else reversed(RATES)):
            for mode in (('direct','native') if rep%2 else ('native','direct')):
                yield Case(mode,64,rate,rep)


def contract():
    return dict(driver=base.sha(Path(__file__)),method=base.sha(DOC),
                refined_driver=base.sha(Path(refined.__file__)),physical_observer=base.sha(Path(refined.__file__).with_name('port_counters.py')),
                original=base.source_hashes(),order=[(c.ident,c.port) for c in schedule()],
                launch=base.LAUNCH_AT,stop=base.STOP_AT)


def run(limit):
    base.require(__debug__ and limit>0,'positive run budget and Python assertions required')
    hosts,identity,stage=base.initialize(ROOT)
    sealed=ROOT/'fixed-plan.json'
    if not sealed.exists():
        base.once(sealed,dict(sealed_ns=time.time_ns(),contract=contract()))
    if base.load(sealed)['contract']!=json.loads(json.dumps(contract())):
        raise ValueError('frozen fixed64 plan differs')
    cells=list(schedule())
    named={path.parent.name for path in ROOT.glob('*/intent.json')}
    if named!={c.ident for c in cells[:len(named)]}:
        raise ValueError('saved attempts are not a prefix of the frozen sequence')
    configs,stack=base.phase_helpers()
    environment=None
    active=None
    acquired=0
    try:
        for seq,case in enumerate(schedule(),1):
            path=ROOT/case.ident
            if (path/'intent.json').exists():
                intent=base.load(path/'intent.json')
                base.validate_intent(case,seq,intent,hosts)
                if not (path/'closed.json').exists():
                    base.close(path,intent,hosts,ROOT/'client-stage.json',False)
                continue
            if acquired>=limit or not base.can_start(time.time(),240):break
            if environment is None:
                base.check_probe(hosts,None,None,base.probe(hosts))
                environment=base.check_deployment(hosts,identity,stage,ROOT)
            target='linux' if case.mode=='linux' else 'junction'
            if active!=target:
                if target=='linux':stack.transition('linux')
                else:
                    with configs.phase('fast10'):pass
                active=target
            with stack.period(target):
                scheduler=base.load(base.run_case.ops/'current-scheduler.json') if target=='junction' else None
                before=base.probe(hosts,scheduler);base.check_probe(hosts,target,scheduler,before)
                ports=refined.collect_ports(hosts)
                if not base.can_start(time.time()):break
                intent=base.start_record(ROOT,case,seq,hosts,scheduler,environment)
                base.once(path/'before.json',before);base.once(path/'ports-before.json',ports)
                try:
                    base.run_workload(case,path,intent)
                finally:
                    try:
                        if set(base.seal(path,intent))==set(base.ROLES):
                            base.once(path/'ports-after.json',refined.collect_ports(hosts))
                    finally:base.close(path,intent,hosts,ROOT/'client-stage.json',True)
            acquired+=1
            row=base.replay_trial(path,intent,hosts)
            print(case.ident,'sustain',base.sustainable(row),'adverse',base.adverse(row),
                  'ports clean',refined.port_results(path,hosts)['clean'],flush=True)
    finally:
        if active=='junction':stack.transition('linux')


if __name__=='__main__':
    cli=argparse.ArgumentParser();cli.add_argument('--limit',type=int,default=36);args=cli.parse_args();run(args.limit)
