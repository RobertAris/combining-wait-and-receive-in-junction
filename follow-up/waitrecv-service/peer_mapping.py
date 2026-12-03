"""Recover the registered connection IDs from the synchronized pre-start Linux socket census."""
import socket

def decode_address(word):
    ip,port=word.split(':')
    return socket.inet_ntoa(bytes.fromhex(ip)[::-1]),int(port,16)

def decode(group,connections):
    if not group['diagnostic'] or len(group['shards'])!=len(set(group['cpus'])):raise ValueError('wrong census')
    rows={}
    for line in group['tcp_before'].splitlines()[1:]:
        f=line.split()
        if f[3]!='01' or list(decode_address(f[2]))!=group['service']:continue
        ino=int(f[9])
        if ino in rows:raise ValueError('duplicate client socket inode')
        rows[ino]=decode_address(f[1])
    peers=[];seen=set()
    for shard in group['shards']:
        n=shard['shard'];nsh=len(group['shards'])
        socks=sorted((int(fd),int(ino)) for fd,ino in shard['sockets'].items() if int(ino) in rows)
        if len(socks)!=len(range(n,connections,nsh)):raise ValueError('incomplete shard socket census')
        # The checked C client allocates and retains connected sockets strictly in
        # increasing slot order. epoll's fd is created before the connection loop.
        for i,(fd,ino) in enumerate(socks):
            ip,port=rows[ino]
            if (ip,port) in seen:raise ValueError('reused connection tuple before start')
            seen.add((ip,port))
            peers.append(dict(conn=n+i*nsh,ip=ip,port=port,fd=fd,inode=ino,shard=n))
    if {r['conn'] for r in peers}!=set(range(connections)):raise ValueError('missing global connection')
    return sorted(peers,key=lambda v:v['conn'])
