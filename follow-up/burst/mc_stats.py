"""Check the complete stock Memcached stats reply from the independent client."""
import argparse,json,socket
p=argparse.ArgumentParser();p.add_argument('ip');p.add_argument('port',type=int);p.add_argument('--settings',action='store_true');a=p.parse_args()
with socket.create_connection((a.ip,a.port),2) as s:
    s.settimeout(2);s.sendall(b'stats settings\r\n' if a.settings else b'stats\r\n');buf=bytearray()
    while not buf.endswith(b'END\r\n'):
        chunk=s.recv(8192)
        if not chunk or len(buf)>262144:raise ValueError('incomplete stats')
        buf.extend(chunk)
    stats={}
    for line in buf[:-5].decode('ascii').splitlines():
        marker,key,value=line.split(' ',2)
        if marker!='STAT' or key in stats:raise ValueError(line)
        stats[key]=value
    if not stats:raise ValueError('empty response')
    print(json.dumps(stats,sort_keys=True))
