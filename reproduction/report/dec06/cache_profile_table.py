"""Write the near-boundary mechanism table from qualified physical profile epochs."""
import argparse
import json
from pathlib import Path

def rows(report):
    arms=['libevent perf','native perf','stock-runtime perf']
    cohorts=[report['cohorts'][key] for key in arms]
    def shares(key):
        result=[]
        for c in cohorts:
            value=c['user_sample_shares'].get(key,{})
            result.append(f"{100*value['median']:.2f}" if value.get('n') else '---')
        return result
    table=[['Qualified profiles',*[str(c['qualified'])+'/'+str(c['planned']) for c in cohorts]]]
    keys=[('Readiness','readiness'),('Copy','copy'),('TCP','tcp'),('Scheduler','scheduling'),
          ('Other named','other'),('Unresolved','unresolved')]
    table += [[label,*shares(key)] for label,key in keys]
    for label,field,key in [('Readiness cycles/reply','sampled_cycles_per_reply','readiness'),
                            ('Foreground ns/reply','cpu_ns_per_reply','foreground'),
                            ('Poller ns/reply','cpu_ns_per_reply','ias_poll')]:
        row=[label]
        for c in cohorts:
            d=c[field].get(key,{})
            if d.get('n'):
                lo,hi=d['median_bounds']
                row.append(f'{lo:.0f}--{hi:.0f}')
            else:row.append('---')
        table.append(row)
    return table

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('summary',type=Path)
    p.add_argument('output',type=Path)
    a=p.parse_args()
    result=rows(json.loads(a.summary.read_bytes()))
    a.output.write_text('\n'.join(' & '.join(row)+r' \\' for row in result)+'\n')
