"""Resolve the executable paths and exact guest arguments of each assigned treatment."""
import json
from pathlib import Path

EDITIONS=('production','slot512','fused','stagedget','countedget','diag-on','diag-off','one-orig','one-publish','one-owner')
APP='183fe2ccb6db8942c70c1dba63cb5b23a398e26193837c1b4f36e742dc6a2713'
SLOT='30eaf581a7ab48e1e52b622924ab43e538d928af0753814ce308dac75e4bd70f'
ORIGINAL='132cc20350c47f3a25d7d3b97379cedcbc537abcea7af261dd3b00c76fe60e3b'
STOCK='3b9016cdf72c50c175f1a96f719b0e69f595efe9ff1e26c5c243192ca9129900'
RECEIPTS={'fused-build.json':'vm/fused-queue','parser-build.json':'vm/parser-build',
          'singlewait-build.json':'vm/single-wait-application','aggregate-build.json':'vm/aggregate-candidate',
          'dispatch-build.json':'vm/control-dispatch'}

def treatment(arm,edition,root,*,local):
    if edition not in EDITIONS or arm not in ('native','epoll','ordinary','stock'):
        raise ValueError('unknown software treatment')
    if arm in ('ordinary','stock') and edition!='production' or edition in ('fused','one-orig') and arm!='native':
        raise ValueError('incompatible arm and edition')
    def digest(name,field='elf_sha256'):
        path=Path(root)/RECEIPTS[name]/name if local else Path(root)/name
        return json.loads(path.read_text())[field]
    app,app_sha='cache/memcached',APP
    runtime,runtime_sha=('cache/stock-junction_run',STOCK) if arm=='stock' else ('cache/junction_run',ORIGINAL)
    flags=['MEMCACHED_JUNCTION_WAIT_RECV=0'] if arm in ('ordinary','stock') else [
        'MEMCACHED_JUNCTION_WAIT_RECV=1','MEMCACHED_JUNCTION_WAIT_RECV_BACKEND='+arm]
    if edition=='slot512':app,app_sha='cache/slot512/memcached',SLOT
    elif edition=='fused':runtime,runtime_sha='cache/fused/junction_run',digest('fused-build.json')
    elif edition=='stagedget':app,app_sha='cache/stagedget/memcached',digest('parser-build.json')
    elif edition=='countedget':app,app_sha='cache/countget/memcached',digest('parser-build.json','diagnostic_elf_sha256')
    elif edition.startswith('diag-'):
        app,app_sha='cache/ctrl/memcached',digest('dispatch-build.json')
        flags+=['MEMCACHED_JUNCTION_CTRL_DIAG='+('1' if edition=='diag-on' else '0')]
    elif edition.startswith('one-'):
        app,app_sha='cache/one/memcached',digest('singlewait-build.json')
        if edition!='one-orig':runtime,runtime_sha='cache/publish/junction_run',digest('aggregate-build.json')
        if edition=='one-owner':flags+=['MEMCACHED_JUNCTION_WAIT_RECV_OWNER=libevent']
    return runtime,app,flags,{runtime:runtime_sha,app:app_sha}
