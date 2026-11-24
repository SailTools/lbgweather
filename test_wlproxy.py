#!/usr/bin/env python3
"""wlproxy against the console simulator, through a real pty and pyserial.

The client is davis_link.Link over the TCP socket, standing in for
WeatherLink. What this proves: bytes pass both ways unaltered (including a
binary DMPAFT exchange), the proxy sends nothing of its own, LOOP packets are
decoded on the way past, and clients can come and go. It does NOT prove what
WeatherLink itself sends; the passthrough log on the box answers that.
"""

import json
import os
import re
import select
import shutil
import socket
import sys
import tempfile
import threading
import time
import tty

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from davis_link import Link  # noqa: E402
from fakeconsole import FakeConsole, make_archive_record  # noqa: E402
from spool import Spool  # noqa: E402
import wlproxy  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))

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


def start_proxy(path, logs, spool=None):
    p = wlproxy.Proxy(path, 19200, '127.0.0.1', 0, logs.append, spool=spool)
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
    spooldir = tempfile.mkdtemp(prefix='wlproxy-spool-',
                                dir=os.path.join(HERE, '__pycache__'))
    sp_obj = Spool(spooldir)
    proxy = start_proxy(pc.path, logs, spool=sp_obj)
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
        check(wait_for(lambda: proxy.totals['spooled'] == 1),
              'one observation spooled for the poll (EMIT_MIN_S limits it)')
        entries = sorted(f for f in os.listdir(spooldir) if f.endswith('.json')
                         and f[0].isdigit())
        doc = json.load(open(os.path.join(spooldir, entries[0]))) if entries else {}
        obs = (doc.get('obs') or [{}])[0]
        check(obs.get('wind_gust_kt') is not None and obs.get('wind_avg_kt') is not None,
              'spooled observation carries wind, average and gust')
        check(re.match(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$',
                       obs.get('obs_ts', '')) is not None,
              'obs_ts is local time with offset: %s' % obs.get('obs_ts'))
        check(doc.get('collector', {}).get('source') == 'wlproxy',
              'collector identifies itself as wlproxy')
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
        check(not any(k.startswith('cmd ') for k in proxy.totals),
              'per-command counts stay out of the unbounded totals')
        sp.close()
        check(wait_for(lambda: proxy.client is None), 'client close noticed')

        sp2 = SockPort(proxy.tcp_port)
        check(Link(sp2).wake() is True, 'a reconnecting client works')
        sp3 = SockPort(proxy.tcp_port)
        sp3.s.settimeout(0.3)
        check(sp3.read(64) == b'', 'a new client gets nothing before it speaks')
        sp3.s.settimeout(1.0)
        check(Link(sp3).wake() is True, 'a second client replaces the first')
        check(wait_for(lambda: closed(sp2)),
              'and the first is disconnected')
        before = len(pc.received)
        time.sleep(1.0)
        check(len(pc.received) == before, 'idle proxy sends nothing')
        allsent = bytes(sp.sent + sp2.sent + sp3.sent)
        check(wait_for(lambda: bytes(pc.received) == allsent),
              'across all sessions the console got exactly the clients\' bytes')
        sp3.close()
    finally:
        proxy.shutdown()
        pc.close()
        shutil.rmtree(spooldir, ignore_errors=True)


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


class FakeSerial:
    """Minimal serial stand-in for failure injection."""

    def __init__(self, read_exc=None, write_exc=None, reply=b''):
        self.read_exc = read_exc
        self.write_exc = write_exc
        self.reply = bytearray(reply)
        self.written = bytearray()
        self.closed = False
        self.in_waiting = 0

    def read(self, n=1):
        if self.closed:
            raise OSError('closed')
        if self.read_exc:
            raise self.read_exc
        time.sleep(0.01)
        out = bytes(self.reply[:n])
        del self.reply[:n]
        return out

    def write(self, data):
        if self.write_exc:
            raise self.write_exc
        self.written.extend(data)
        return len(data)

    def close(self):
        self.closed = True


def fake_proxy(factory, logs):
    p = wlproxy.Proxy('FAKE', 19200, '127.0.0.1', 0, logs.append,
                      open_serial=factory)
    p.fatal_called = False

    def fatal():
        p.fatal_called = True
    p._fatal = fatal
    p.start()
    return p


def test_read_failure_backoff():
    print('\n== read failure backoff ==')
    opens = []

    def factory():
        opens.append(time.time())
        return FakeSerial(read_exc=OSError('ClearCommError failed'))
    logs = []
    p = fake_proxy(factory, logs)
    time.sleep(2.0)
    p.shutdown()
    check(1 < len(opens) <= 3, 'a port that opens but cannot read backs off '
          '(%d opens in 2s)' % len(opens))


def test_write_failure_reopens():
    print('\n== write failure ==')
    made = []

    def factory():
        made.append(FakeSerial(write_exc=OSError('write timeout')
                               if not made else None))
        return made[-1]
    logs = []
    p = fake_proxy(factory, logs)
    try:
        wait_for(lambda: p.serial is not None)
        sp = SockPort(p.tcp_port)
        sp.write(b'TEST\n')
        check(wait_for(lambda: closed(sp)), 'client dropped on a write failure')
        check(wait_for(lambda: len(made) == 2 and p.serial is made[1], 5),
              'and the serial port is reopened')
        check(made[0].closed, 'old handle closed')
        sp2 = SockPort(p.tcp_port)
        sp2.write(b'TEST\n')
        check(wait_for(lambda: made[1].written == b'TEST\n'),
              'the next client writes to the new handle')
        sp2.close()
    finally:
        p.shutdown()


def test_silent_console():
    print('\n== silent console ==')
    made = []

    def factory():
        made.append(FakeSerial())
        return made[-1]
    old = wlproxy.CONSOLE_SILENT_S
    wlproxy.CONSOLE_SILENT_S = 0.5
    logs = []
    p = fake_proxy(factory, logs)
    try:
        wait_for(lambda: p.serial is not None)
        sp = SockPort(p.tcp_port)
        for _ in range(8):
            try:
                sp.write(b'\n')
            except OSError:
                break               # dropped by the reopen, as intended
            time.sleep(0.15)
        check(wait_for(lambda: len(made) >= 2, 5),
              'host talking to a silent console forces a reopen')
        check(made[0].closed, 'and the dead handle is closed')
        sp.close()
    finally:
        wlproxy.CONSOLE_SILENT_S = old
        p.shutdown()


def test_device_reset():
    print('\n== device reset after a long silence ==')
    made = []
    resets = []

    def factory():
        # the console answers once the device has been reset
        made.append(FakeSerial(reply=b'\n\r' * 50 if resets else b''))
        return made[-1]

    def reset(port, log):
        resets.append((time.monotonic(), port))
        return True
    saved = (wlproxy.CONSOLE_SILENT_S, wlproxy.DEVICE_RESET_AFTER_S,
             wlproxy.DEVICE_RESET_MIN_S)
    wlproxy.CONSOLE_SILENT_S = 0.3
    wlproxy.DEVICE_RESET_AFTER_S = 1.0
    wlproxy.DEVICE_RESET_MIN_S = 60
    logs = []
    p = wlproxy.Proxy('FAKE', 19200, '127.0.0.1', 0, logs.append,
                      open_serial=factory, reset_device=reset)
    p._fatal = lambda: None
    p.start()
    try:
        deadline = time.time() + 15
        while time.time() < deadline and not resets:
            try:
                sp = SockPort(p.tcp_port)
                sp.write(b'\n')
                time.sleep(0.2)
                sp.write(b'\n')
                sp.close()
            except OSError:
                pass
            time.sleep(0.1)
        check(len(resets) == 1, 'one device reset after silence across '
              'reopens (%d resets, %d opens)' % (len(resets), len(made)))
        check(not resets or resets[0][1] == 'FAKE', 'for the right port')
        check(all(m.closed for m in made[:len(made) - 1]),
              'with the port closed first')
        check(any('resetting FAKE device' in m for m in logs),
              'and it is logged')
        check(p.totals['device_resets'] == 1, 'and counted')
        # console answering again: no further resets even with the cap lifted
        wlproxy.DEVICE_RESET_MIN_S = 0
        sp = SockPort(p.tcp_port)
        sp.write(b'\n')
        check(wait_for(lambda: resets and p.last_data_t > resets[0][0], 5),
              'the console answers on the reopened port')
        time.sleep(0.5)
        check(len(resets) == 1, 'no reset once the console answers')
        sp.close()
    finally:
        (wlproxy.CONSOLE_SILENT_S, wlproxy.DEVICE_RESET_AFTER_S,
         wlproxy.DEVICE_RESET_MIN_S) = saved
        p.shutdown()


def test_worker_death_is_fatal():
    print('\n== worker death ==')

    def factory():
        return FakeSerial(reply=b'LOO' + b'x' * 200)
    logs = []
    p = fake_proxy(factory, logs)
    try:
        def boom(data):
            raise RuntimeError('injected')
        p.sniffer.feed = boom
        check(wait_for(lambda: p.fatal_called), 'an exception in a worker is fatal')
        check(any('FATAL' in m and 'injected' in m for m in logs),
              'and the traceback is logged')
    finally:
        p.shutdown()


def test_capture():
    print('\n== capture ==')
    d = os.path.join(os.path.dirname(os.path.abspath(__file__)), '__pycache__')
    path = os.path.join(d, 'wlproxy-capture-test.txt')
    if os.path.exists(path):
        os.remove(path)
    logs = []
    errs = []
    for _ in range(50):
        c = wlproxy.Capture(path, 2000, logs.append)

        def hammer():
            try:
                for _ in range(200):
                    c.write('H', b'x' * 10)
            except Exception as e:
                errs.append(e)
        ts = [threading.Thread(target=hammer) for _ in range(2)]
        [t.start() for t in ts]
        [t.join() for t in ts]
    os.remove(path)
    check(not errs, 'two writers racing the size limit never raise')
    bad = wlproxy.Capture('/nonexistent/dir/cap.txt', 1000, logs.append)
    bad.write('H', b'x')
    check(any('capture disabled' in m for m in logs),
          'an unwritable capture path disables capture instead of raising')


def main():
    test_sniffer()
    test_passthrough()
    test_no_port()
    test_read_failure_backoff()
    test_write_failure_reopens()
    test_silent_console()
    test_device_reset()
    test_worker_death_is_fatal()
    test_capture()
    print('\n%d failures' % len(FAILURES))
    return 1 if FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
