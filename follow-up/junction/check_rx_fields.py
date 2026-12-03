"""Endian/offset fixture with a nine-byte GET, TCP options, and ACK-only packets."""
import socket
import unittest
from tcp_event import classify

def row(length,off=5,flags=16):
    return dict(sport_raw=socket.htons(52321),dport_raw=socket.htons(44141),
                offraw=off<<4,flags=flags,vihl=0x45,iplen_raw=socket.htons(length))

class CheckFields(unittest.TestCase):
    def test_tcp(self):
        for length,off,flags,n,ack in ((40,5,16,0,True),(49,5,24,9,False),(61,8,24,9,False),(58,5,24,18,False),(40,5,17,0,False)):
            r=classify(row(length,off,flags))
            self.assertEqual((r['sport'],r['dport'],r['payload'],r['pure_ack']),(52321,44141,n,ack))
    def test_bad(self):
        for x in (row(39),row(80,4),dict(row(40),vihl=0x65),dict(row(40),flags=512),dict(row(40),sport_raw=-1)):
            with self.assertRaises(ValueError):classify(x)
if __name__=='__main__':unittest.main()
