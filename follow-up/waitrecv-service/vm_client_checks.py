"""Replay the real C client's Linux epoll code on loopback, including a faulted protocol stream."""
import argparse
import io
import json
from pathlib import Path
import subprocess
import tarfile
from vm_build import OUTPUT,VM

HERE=Path(__file__).resolve().parent
def check(directory,server_path):
    rec=json.loads((directory/'receipt.json').read_text())
    target='/work/usr-client-'+rec['source']
    # Files are private in this container. The production hash pins the tested executable.
    stream=io.BytesIO()
    with tarfile.open(fileobj=stream,mode='w:gz') as t:
        for file in ('check_usr_client.py','group.py','schedule.py','metrics.py'):
            t.add(HERE/file,arcname=file)
    subprocess.run(VM+['tar','xzf','-','-C',target],input=stream.getvalue(),check=True)
    command="""set -eu
cd "$1"
CC=gcc-13 python3 check_usr_client.py
python3 - "$2" "$1" <<'INNER'
import json,os,signal,socket,subprocess,sys,tempfile,time,traceback
from pathlib import Path
with tempfile.TemporaryDirectory() as t:
 d=Path(t)
 with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
 cpu=sorted(os.sched_getaffinity(0))[0]
 with (d/'svc').open('w') as f:
  cache=subprocess.Popen([sys.argv[1],'-u','nobody','-l','127.0.0.1','-p',str(port),'-U','0','-m','64','-t','1','-B','ascii','-c','2048','-W','-X'],stdout=f,stderr=f)
  try:
   for i in range(100):
    try:
     with socket.create_connection(('127.0.0.1',port),.2):break
    except OSError:time.sleep(.03)
   subprocess.run([sys.executable,'schedule.py',str(d/'plan'),'--seconds','2','--rate','1000','--seed','8010','--sockets','40','--shards','1'],check=True)
   subprocess.run([sys.executable,'group.py',str(d/'plan'),str(d/'run'),str(Path(sys.argv[2])/'usr_client'),'127.0.0.1',str(port),'--cpus',str(cpu),'--vm','--diagnostic'],check=True)
   r=json.loads((d/'run/group.json').read_text());p=json.loads((d/'plan/schedule.json').read_text())
   assert r['complete'] and r['vm'] and r['diagnostic'] and len(r['shards'])==1
   assert int(r['after']['get_hits'])-int(r['before']['get_hits'])==p['gets']
   assert int(r['after']['cmd_set'])-int(r['before']['cmd_set'])==p['sets']
   print(json.dumps(dict(linux_functional=True,schedules=p['requests'],checks=['epoll fault recovery','real Memcached GET/SET','visible peer count','counter reconciliation'],binary=r['binary_sha256'])))
  except BaseException:
   for v in sorted((d/'run').glob('*.json')):print(v.read_text()[:24000],flush=True)
   raise
  finally:
   cache.send_signal(signal.SIGUSR1);cache.wait(timeout=10)
INNER
"""
    stamp=str(__import__('time').time_ns())
    with (directory/f'vm-functional-{stamp}.log').open('xb') as log, (directory/f'vm-functional-command-{stamp}.json').open('x') as report:
        args=VM+['sh','-c',command,'check',target,server_path];json.dump(args,report);report.flush()
        subprocess.run(args,stdout=log,stderr=subprocess.STDOUT,timeout=70,check=True)
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('directory',type=Path);p.add_argument('server_path');a=p.parse_args();check(a.directory,a.server_path)
