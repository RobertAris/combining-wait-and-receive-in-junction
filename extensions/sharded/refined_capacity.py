"""Confirm narrow 4 KiB echo rungs with the original sender and a separate Linux reserve."""
import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import sys
import time
import max_throughput as base
from port_counters import check as port_check, snapshot_command

ROOT=base.run_case.e/'echo-max-private'/'refined-4096'
RATES=(368000,376000,384000,392000,400000)
DOC=Path(__file__).with_name('refined-capacity.md')

@dataclass(frozen=True)
class Case(base.Case):
    @property
    def port(self):
        rate=self.rate*4//5 if self.mode=='linux' else self.rate
        return 42300+12*RATES.index(rate)+3*('direct','native','linux').index(self.mode)+self.rep


def schedule():
    for rep in (1,2,3):
        for rate in (reversed(RATES) if rep%2 else RATES):
            yield Case('linux',4096,rate*5//4,rep)
    for rep in (1,2,3):
        for rate in (RATES if rep%2 else reversed(RATES)):
            for mode in (('direct','native') if rep%2 else ('native','direct')):
                yield Case(mode,4096,rate,rep)


def contract():
    return dict(driver_sha=base.sha(Path(__file__)),method_sha=base.sha(DOC),port_observer_sha=base.sha(Path(__file__).with_name('port_counters.py')),original_sources=base.source_hashes(),
                order=[(c.ident,c.port) for c in schedule()],stop=base.STOP_AT,last_launch=base.LAUNCH_AT)


def phy(host,role):
    result=json.loads(base.run_case.get(role,['sudo','-n',*snapshot_command(host)]))
    counters=result['ethtool']
    must=('rx_bytes_phy','tx_bytes_phy','rx_packets_phy','tx_packets_phy')
    if any(type(counters.get(k)) is not int for k in must):
        raise ValueError('required wire byte or packet counters missing on '+role)
    return result


def collect_ports(hosts):
    return {role:phy(hosts[role],role) for role in base.ROLES}


def port_results(path,hosts):
    files=[path/('ports-'+phase+'.json') for phase in ('before','after')]
    if not all(p.is_file() for p in files):
        return dict(clean=False,reason='one or both within-trial snapshots unavailable')
    before,after=map(base.load,files)
    roles={role:port_check(before[role],after[role],hosts[role]) for role in base.ROLES}
    return dict(clean=all(r['clean'] for r in roles.values()),roles=roles)


def run():
    base.require(__debug__,'assertions required for the original replay and stack guards')
    hosts,identity,stage=base.initialize(ROOT)
    sealed=ROOT/'fixed-plan.json'
    if not sealed.exists():base.once(sealed,dict(sealed_ns=time.time_ns(),contract=contract()))
    plan=base.load(sealed)
    if plan['contract']!=json.loads(json.dumps(contract())):raise ValueError('frozen refinement plan changed')
    configs,stack=base.phase_helpers()
    env=None
    active=None
    for seq,case in enumerate(schedule(),1):
        path=ROOT/case.ident
        if (path/'intent.json').exists():
            intent=base.load(path/'intent.json');base.validate_intent(case,seq,intent,hosts)
            if not (path/'closed.json').exists():base.close(path,intent,hosts,ROOT/'client-stage.json',False)
        else:
            if not base.can_start(time.time(),240):break
            if env is None:
                base.check_probe(hosts,None,None,base.probe(hosts))
                env=base.check_deployment(hosts,identity,stage,ROOT)
            target='linux' if case.mode=='linux' else 'junction'
            if active!=target:
                if target=='junction':
                    with configs.phase('fast10'):pass
                else:stack.transition('linux')
                active=target
            with stack.period(target):
                scheduler=base.load(base.run_case.ops/'current-scheduler.json') if target=='junction' else None
                before=base.probe(hosts,scheduler);base.check_probe(hosts,target,scheduler,before)
                ports=collect_ports(hosts)
                if not base.can_start(time.time()):break
                intent=base.start_record(ROOT,case,seq,hosts,scheduler,env)
                base.once(path/'before.json',before);base.once(path/'ports-before.json',ports)
                try:
                    base.run_workload(case,path,intent)
                finally:
                    try:
                        seals=base.seal(path,intent)
                        if set(seals)==set(base.ROLES):
                            base.once(path/'ports-after.json',collect_ports(hosts))
                    finally:
                        base.close(path,intent,hosts,ROOT/'client-stage.json',True)
        row=base.replay_trial(path,intent,hosts)
        port_status=port_results(path,hosts)
        print(case.ident,'valid',row.get('valid'),'p99',row.get('p99_us'),'sustained',base.sustainable(row),
              'physical NICs clean',port_status['clean'],flush=True)
    if active=='junction' or all((ROOT/c.ident/'closed.json').exists() for c in schedule()):
        stack.transition('linux')


if __name__=='__main__':
    run()
