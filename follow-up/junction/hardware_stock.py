"""Probe stock IAS queue timestamps before admitting hardware delay as a comparator."""
import os
from configs import OUT, expected, phase, stage
from study import PORT, dump, get, measure, server, service, verified_den
from worker_profiles import publish, verify_config


def smoke():
    os.environ['JUNCTION_WORKER_OUTPUT']='file'
    os.environ['JUNCTION_BE_QDELAY']='10'
    stage();publish()
    mode='hw50';tag='jf-hclock1-'+mode
    with phase(mode):
        from configs import ops
        import json
        io=json.loads((ops/'current-scheduler.json').read_text())
        if io['argv'][-len(expected('hw')):]!=expected('hw'):
            raise ValueError('hardware queue delay was not requested')
        dump(OUT/'hardware-queue-start.json',io)
        with service('junction',tag,PORT,seconds=300,junction_profile=mode) as ep:
            names=[]
            for co in (False,True):
                name=tag+('-co' if co else '-alone')
                measure(name,mode,ep,4000,77707,co)
                if co:verify_config(name,mode,'file',10)
                names.append(name)
        verified_den(tag+'-ded',mode)
        verify_config(tag+'-ded',mode,'file',10)
        dump(OUT/'hardware-queue-smoke.json',dict(names=names,epoch=ep.name,dedicated=tag+'-ded',
                                                   argv=expected('hw'),rate=4000,seed=77707))


if __name__=='__main__':smoke()
