"""Verify an independent bulk echo peer on established socket pairs."""
import os
import socket
import tempfile
import json
from pathlib import Path

from check_pacing import receive
import calibration_peer


def trial(size, bad_teardown):
    with tempfile.TemporaryDirectory() as temp:
        sockets=[socket.socketpair() for _ in range(3)]
        exchanges={0:[0,2,4,6],1:[1,3,5],2:[]}
        # Warm-up assignments 0,1 then measured assignments 0..4 again.
        result=Path(temp)/"receipt.json"
        pid=os.fork()
        if pid==0:
            try:
                for client,_ in sockets:client.close()
                receipt=calibration_peer.serve_accepted([p for _,p in sockets],active=2,size=size,
                            warmup=2,count=5,timeout=4,worker_cpus=[])
                result.write_text(json.dumps(receipt))
                os._exit(0 if receipt['complete'] else 2)
            except BaseException:
                os._exit(3)
        try:
            for client,peer in sockets:
                peer.close()
                client.settimeout(4)
                client.sendall(b"H")
            assert receive(sockets[0][0],1)==b"R"
            for index,expected in exchanges.items():
                if not expected:continue
                client=sockets[index][0]
                payload=b"".join(i.to_bytes(8,"big")+bytes([i])*(size-8) for i in expected)
                client.sendall(payload[:3]);client.sendall(payload[3:])
                assert receive(client,len(payload))==payload
            for index,(client,_) in enumerate(sockets):
                client.sendall(b"X" if bad_teardown and index==2 else b"Q")
            if not bad_teardown:
                for client,_ in sockets:
                    assert receive(client,1)==b"K"
                    assert client.recv(1)==b""
        finally:
            for client,_ in sockets:client.close()
            _,status=os.waitpid(pid,0)
        assert os.WIFEXITED(status)
        receipt=json.loads(result.read_text())
        assert receipt["complete"] is (not bad_teardown)
        if not bad_teardown:
            assert os.WEXITSTATUS(status)==0 and len(receipt["workers"])==2
            assert sorted(w["echoed_bytes"] for w in receipt["workers"])==[3*size,4*size]
            assert all(w["cpu_ns"]>=0 for w in receipt["workers"])
        else: assert os.WEXITSTATUS(status)!=0 and receipt["errors"]


if __name__=="__main__":
    trial(64,False);trial(4096,False);trial(64,True)
    print("Bulk peer preserved fragmented/coalesced bytes, idle lifetime, worker counts and invalid teardown.")
