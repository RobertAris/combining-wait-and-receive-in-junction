"""Check the complete coordinated foreground, shared and dedicated work path on the pair."""
import json
import time
from pathlib import Path
from capacity_campaign import B,enroll,summarize
from capacity_trial import case
from remote_trial import raw,svcroot,server,put,get,sha,dump
from stack_period import period

def main():
    if not (raw/'manifest.json').is_file():raise RuntimeError('primary study still active')
    f=json.loads((raw/'freeze.json').read_text());tag='cap-smoke-'+str(time.time_ns())
    src=Path(__file__).with_name('background.py');put(server,src,svcroot+'/background.py')
    assert get(server,['sha256sum',svcroot+'/background.py']).split()[0]==sha(src)
    rows={}
    with period('linux'):
        d=case(tag+'-ded','dedicated',[],0,'sync',60801,4)
        rows['dedicated']=summarize(d)
    with enroll('linux',tag,[45111],1,f):
        for role in ('isolated','shared'):
            d=case(tag+'-'+role,role,[45111],2000,'sync',60801,4)
            rows[role]=summarize(d)
    dump(B/(tag+'.json'),rows)
    for k,v in rows.items():
        if v['measurement_status']!='ok':raise ValueError((k,v))
        if k!='dedicated' and not v['per_service'][0]['n']==8000:raise ValueError((k,v))
        if k!='isolated' and not v['verified_mib_per_s']:raise ValueError((k,v))
    print(json.dumps(rows),flush=True)
if __name__=='__main__':main()
