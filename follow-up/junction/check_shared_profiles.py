from pathlib import Path
import hashlib
from shared_profiles import render
ROOT=Path(__file__).resolve().parents[2]
E=ROOT/'artifacts/extension-2026-12-02'
I=E/'burst/junction-focus/inputs'
T=E/'operations/host-tools'
def main():
    digest='a'*64
    for mode,wake in [('slow50','slow'),('hw65','hw')]:
        sources={'host': (ROOT/'follow-up/burst/host_service.py').read_text(),
                 'service': (I/f'host_{mode}.py').read_text(),
                 'worker': (I/f'guest_file_{wake}_10.py').read_text(),
                 'starter': (I/f'start_{wake}.py').read_text(),
                 'isolate': (T/'isolated-scheduler.py').read_text(),
                 'record': (T/'record-scheduler.py').read_text()}
        files=render(mode,digest,sources)
        assert set(files)=={'host_sharedbase.py','host_shared.py','guest_file_shared_10.py','start_shared.py','isolate_shared.py','record_shared.py'}
        for n,source in files.items():compile(source,n,'exec')
        assert 'CALADAN_SHARE_CONTROL=1' in files['start_shared.py']
        assert hashlib.sha256(files['host_sharedbase.py'].encode()).hexdigest() in files['guest_file_shared_10.py']
        assert 'share-software.json' in files['host_shared.py'] and 'foreground-shared.config' in files['host_shared.py']
        assert 'share-software.json' in files['guest_file_shared_10.py'] and 'host_sharedbase.py' in files['guest_file_shared_10.py']
        for key in ('host_shared.py','host_sharedbase.py','isolate_shared.py','record_shared.py','start_shared.py'):
            assert digest in files[key],key
    print('stock software and hardware templates generated, compiled and bound')
if __name__=='__main__':main()
