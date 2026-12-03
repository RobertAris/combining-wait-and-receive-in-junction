"""Reconstruct exactly one opt-in change against the physical scheduler source."""
from pathlib import Path
import hashlib
import subprocess
import tempfile
ROOT=Path(__file__).resolve().parents[2]
STOCK=ROOT/'artifacts/extension-2026-12-02/burst/junction-focus/ctrl-inputs/sched.c'
PATCH=Path(__file__).with_name('control-share.patch')
def main():
    with tempfile.TemporaryDirectory() as d:
        file=Path(d)/'iokernel/sched.c';file.parent.mkdir()
        stock=STOCK.read_bytes()
        file.write_bytes(stock)
        subprocess.run(['git','apply','--check',str(PATCH)],cwd=d,check=True)
        subprocess.run(['git','apply',str(PATCH)],cwd=d,check=True)
        after=file.read_text()
        assert 'CALADAN_SHARE_CONTROL' in after and 'pin_thread(0, sched_dp_core)' in after
        assert after.count('sched_ctrl_core = sched_dp_core;')==1
        assert after.count('bitmap_clear(sched_allowed_cores, sched_ctrl_core);')==1
        assert after.count('bitmap_clear(sched_allowed_cores, sched_dp_core);')==1
        assert [p.relative_to(d).as_posix() for p in Path(d).rglob('*.c')]==['iokernel/sched.c']
        subprocess.run(['git','apply','--reverse',str(PATCH)],cwd=d,check=True)
        assert file.read_bytes()==stock
    print('one-file reversible physical-source patch',hashlib.sha256(PATCH.read_bytes()).hexdigest())
if __name__=='__main__':main()
