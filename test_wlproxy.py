#!/usr/bin/env python3
"""wlproxy against the console simulator, through a real pty and pyserial.

The client is davis_link.Link over the TCP socket, standing in for
WeatherLink. What this proves: bytes pass both ways unaltered (including a
binary DMPAFT exchange), the proxy sends nothing of its own, LOOP packets are
decoded on the way past, and clients can come and go. It does NOT prove what
WeatherLink itself sends; the passthrough log on the box answers that.
"""

import os
import select
import socket
import sys
import threading
import time
import tty

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from davis_link import Link  # noqa: E402
from fakeconsole import FakeConsole, make_archive_record  # noqa: E402
import wlproxy  # noqa: E402

FAILURES = []


def check(cond, what):
    print('  %s %s' % ('ok  ' if cond else 'FAIL', what))
    if not cond:
        FAILURES.append(what)


class PtyConsole:
    """FakeConsole on the master side of a pty; the proxy opens the slave."""

    def __init__(self, **kw):
        self.console = FakeConsole(**kw)
        self.master, slave = os.openpty()
        tty.setraw(self.master)
        self.path = os.ttyname(slave)
        self._slave = slave
        self.received = bytearray()
        self.stop = threading.Event()
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()

    def _run(self):
        while not self.stop.is_set():
            r, _, _ = select.select([self.master], [], [], 0.02)
            if r:
                try:
                    data = os.read(self.master, 4096)
                except OSError:
                    return
                self.received.extend(data)
                self.console.write(data)
            out = self.console.read(4096)
            if out:
                os.write(self.master, out)

    def close(self):
        self.stop.set()
        self.t.join(1)
        os.close(self.master)
        os.close(self._slave)


class SockPort:
    """serial.Serial-like surface over a TCP socket, for Link."""

    def __init__(self, port):
        self.s = socket.create_connection(('127.0.0.1', port))
        self.sent = bytearray()
        self._timeout = 1.0
        self.s.settimeout(self._timeout)

    @property
    def timeout(self):
        return self._timeout

    @timeout.setter
    def timeout(self, v):
        self._timeout = v
        self.s.settimeout(v)

    def read(self, n=1):
        try:
            return self.s.recv(n)
        except socket.timeout:
            return b''

    def write(self, data):
        self.sent.extend(data)
        self.s.sendall(data)
        return len(data)

    def reset_input_buffer(self):
        self.s.setblocking(False)
        try:
            while self.s.recv(4096):
                pass
        except (BlockingIOError, OSError):
            pass
        self.s.settimeout(self._timeout)

    def reset_output_buffer(self):
        pass

    def close(self):
        self.s.close()


def start_proxy(path, logs):
    p = wlproxy.Proxy(path, 19200, '127.0.0.1', 0, logs.append)
    p.start()
    deadline = time.time() + 3
    while p.serial is None and time.time() < deadline:
        time.sleep(0.02)
    return p


def closed(sp):
    """True once the peer has closed (recv returns EOF, not a timeout)."""
    try:
        while True:
            if sp.s.recv(4096) == b'':
                return True
    except socket.timeout:
        return False
    except OSError:
        return True


def wait_for(cond, timeout=3):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def test_sniffer():
    print('\n== sniffer ==')
    c = FakeConsole()
    l1 = c._loop_packet(0)
    l2 = c._loop_packet(1)
    s = wlproxy.Sniffer()
    stream = b'\x06junk' + l1 + b'\n\r' + l2
    got = []
    for i in range(0, len(stream), 7):
        got += s.feed(stream[i:i + 7])
    check([p['kind'] for p in got] == ['loop1', 'loop2'],
          'finds LOOP1 and LOOP2 split across arbitrary chunks')
    bad = bytearray(l1)
    bad[20] ^= 0xFF
    check(wlproxy.Sniffer().feed(bytes(bad)) == [], 'rejects a bad CRC')
    s2 = wlproxy.Sniffer()
    s2.feed(b'x' * 10000)
    check(len(s2.buf) <= 2, 'buffer stays bounded on junk')
    # A packet that starts 'LOO' inside a bad one must still be found.
    check([p['kind'] for p in wlproxy.Sniffer().feed(b'LOOP' + l2)] == ['loop2'],
          'resyncs past a false LOO')


def test_passthrough():
    print('\n== passthrough ==')
    recs = [make_archive_record(2026, 11, 22, 10, m) for m in (0, 30)]
    pc = PtyConsole(archive_records=recs)
    logs = []
    proxy = start_proxy(pc.path, logs)
    check(proxy.serial is not None, 'proxy opened the serial port')
    try:
        sp = SockPort(proxy.tcp_port)
        link = Link(sp)
        check(link.wake() is True, 'client wakes the console through the proxy')
        pkts = list(link.loop_packets(count=4))
        check([p['kind'] for p in pkts] == ['loop1', 'loop2'] * 2,
              'LPS 3 4 returns four valid packets to the client')
        check(wait_for(lambda: proxy.totals['loop2'] >= 2),
              'proxy decoded the LOOPs on the way past')
        w = proxy.wind_now()
        check(w is not None and w['gust_kt'] is not None,
              'wind_now reports wind and gust: %s' % (w,))
        t = link.get_time()
        check(t is not None, 'GETTIME passes through')
        got = link.dump_after(2026, 11, 22, 9, 30)
        check(len(got) == 2, 'binary DMPAFT exchange passes through (%d recs)'
              % len(got))
        check(wait_for(lambda: bytes(pc.received) == bytes(sp.sent)),
              'console received exactly what the client sent, nothing more')
        check(any('LPS 3 4' in m for m in logs), 'host commands are logged')
        sp.close()
        check(wait_for(lambda: proxy.client is None), 'client close noticed')

        sp2 = SockPort(proxy.tcp_port)
        check(Link(sp2).wake() is True, 'a reconnecting client works')
        sp3 = SockPort(proxy.tcp_port)
        check(Link(sp3).wake() is True, 'a second client replaces the first')
        check(wait_for(lambda: closed(sp2)),
              'and the first is disconnected')
        before = len(pc.received)
        time.sleep(0.3)
        check(len(pc.received) == before, 'idle proxy sends nothing')
        sp3.close()
    finally:
        proxy.shutdown()
        pc.close()


def test_no_port():
    print('\n== missing port ==')
    logs = []
    p = wlproxy.Proxy('/dev/does-not-exist', 19200, '127.0.0.1', 0, logs.append)
    p.start()
    try:
        sp = SockPort(p.tcp_port)
        sp.write(b'\n')
        check(wait_for(lambda: closed(sp)),
              'a client is dropped while the console is unavailable')
        check(any('cannot open' in m for m in logs), 'open failure is logged')
    finally:
        p.shutdown()


def main():
    test_sniffer()
    test_passthrough()
    test_no_port()
    print('\n%d failures' % len(FAILURES))
    return 1 if FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
