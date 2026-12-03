"""Synthetic two-peer positive/terminal records, a split GET and a coalesced GET/SET."""
from pathlib import Path
import struct
import tempfile
import batch_decode

def main():
    seven=b'MCUSR1\x00\x00';hdr=struct.Struct('<8sIIIIQ');row=struct.Struct('<QIHHB7x')
    with tempfile.TemporaryDirectory() as root:
        folder=Path(root);(folder/'shard-0.bin').write_bytes(hdr.pack(seven,0,1,2,3,12_000_000_000)+
            row.pack(4_000_000_100,0,0,1,0)+row.pack(4_000_000_201,1,1,2,0)+row.pack(4_000_000_303,2,1,3,1))
        peers=[dict(conn=0,ip='10.10.1.2',port=50000),dict(conn=1,ip='10.10.1.2',port=50001)]
        log='''junction_wait_recv trace worker=1 wait=12 cookie=10 peer=10.10.1.2 peer_port=50000 result=8 stream_end=8
junction_wait_recv trace worker=1 wait=13 cookie=10 peer=10.10.1.2 peer_port=50000 result=18 stream_end=26
junction_wait_recv trace worker=1 wait=13 cookie=11 peer=10.10.1.2 peer_port=50001 result=62 stream_end=62
junction_wait_recv trace worker=1 wait=14 cookie=11 peer=10.10.1.2 peer_port=50001 result=0 stream_end=62
'''
        got=batch_decode.decode(folder,peers,log,4_000_000_000)
        assert got['waits']==2 and got['positive_socket_hist']=={'1':1,'2':1} and got['complete_command_hist']=={'0':1,'3':1}
        assert got['commands']==3 and got['measured_commands']==3 and got['positive_records']==3
        unrelated = ''.join(f'junction_wait_recv trace worker=1 wait=12 cookie={200+i} peer=10.10.1.2 peer_port={50100+i} result=8 stream_end=8\n' for i in range(7))
        mixed = log.replace('junction_wait_recv trace worker=1 wait=13 cookie=10',unrelated+'junction_wait_recv trace worker=1 wait=13 cookie=10',1)
        assert batch_decode.decode(folder,peers,mixed,4_000_000_000)['waits_at_cap']==1
        for corrupt in (mixed.replace('peer_port=50106 result=8 stream_end=8','peer_port=50106 result=8 stream_end=1'),log.replace('stream_end=26','stream_end=27'),log.replace('cookie=11','cookie=10'),log.replace('result=62','result=65')):
            try:batch_decode.decode(folder,peers,corrupt,4_000_000_000)
            except ValueError:pass
            else:raise AssertionError('invalid peer stream accepted')
    print('matched complete commands and sockets per wait, split and coalesced streams, corruption rejection passed')
if __name__=='__main__':main()
