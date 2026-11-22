#!/usr/bin/env python3
"""Share the console with WeatherLink by posing as a WeatherLinkIP logger.

WeatherLink 6 can reach a console over TCP (Setup -> Communications Port ->
TCP/IP, port 22222) instead of a COM port. This process owns COM4, listens on
that socket, and forwards bytes both ways untouched. LOOP packets WeatherLink
asks for are decoded on the way past.

PASSTHROUGH ONLY: nothing here ever writes to the console except bytes the
client sent. If this process dies WeatherLink loses the console, so it must
stay simple.
"""

import argparse
import collections
import json
import os
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from davis_protocol import LOOP_SIZE, crc_ok, decode_loop, mph_to_kt  # noqa: E402

VERSION = 'wlproxy-0.1'
SUMMARY_S = 60
HEARTBEAT_S = 15
REOPEN_BACKOFF = (1, 2, 5, 10, 30)
LOOP_FRESH_S = 30


def _stderr(line):
    # pythonw has no stderr
    if sys.stderr is None:
        return
    try:
        sys.stderr.write(line)
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def make_logger(path, quiet):
    import logging
    from logging.handlers import RotatingFileHandler
    lg = logging.getLogger('wlproxy')
    lg.setLevel(logging.INFO)
    lg.handlers.clear()
    fmt = logging.Formatter('%(asctime)s %(message)s')
    if path:
        try:
            os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
            h = RotatingFileHandler(path, maxBytes=1024 * 1024, backupCount=4)
            h.setFormatter(fmt)
            lg.addHandler(h)
        except OSError as e:
            _stderr('cannot open log %s: %s\n' % (path, e))
    if not quiet and sys.stderr is not None:
        s = logging.StreamHandler(sys.stderr)
        s.setFormatter(fmt)
        lg.addHandler(s)
    return lg.info


def hangup(sock):
    # shutdown first: close() alone doesn't wake a thread blocked in recv
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def describe(chunk):
    """Host bytes as text if printable, else hex."""
    body = chunk.rstrip(b'\r\n')
    if body and all(32 <= b < 127 for b in body):
        return body.decode('ascii') + ('\\n' if chunk.endswith(b'\n') else '')
    if chunk == b'\n':
        return '\\n'
    return '<' + chunk.hex() + '>'


class Sniffer:
    """Finds CRC-valid LOOP packets in the console->host stream."""

    def __init__(self):
        self.buf = bytearray()
        self.bad = 0

    def feed(self, data):
        self.buf.extend(data)
        out = []
        while True:
            i = self.buf.find(b'LOO')
            if i < 0:
                del self.buf[:max(0, len(self.buf) - 2)]
                return out
            if len(self.buf) - i < LOOP_SIZE:
                del self.buf[:i]
                return out
            pkt = bytes(self.buf[i:i + LOOP_SIZE])
            if crc_ok(pkt) and pkt[4] in (0, 1):
                try:
                    out.append(decode_loop(pkt))
                    del self.buf[:i + LOOP_SIZE]
                    continue
                except ValueError:
                    pass
            self.bad += 1
            del self.buf[:i + 1]


class Capture:
    """Optional raw transcript, bounded in size."""

    def __init__(self, path, max_bytes):
        self.f = open(path, 'a') if path else None
        self.left = max_bytes
        self.lock = threading.Lock()

    def write(self, direction, data):
        if not self.f or self.left <= 0:
            return
        line = '%.3f %s %s\n' % (time.time(), direction, data.hex())
        with self.lock:
            self.f.write(line)
            self.f.flush()
            self.left -= len(line)
            if self.left <= 0:
                self.f.write('# capture limit reached\n')
                self.f.close()
                self.f = None


class Proxy:
    def __init__(self, port_name, baud, bind, tcp_port, log,
                 heartbeat=None, capture=None, open_serial=None):
        self.port_name = port_name
        self.baud = baud
        self.bind = bind
        self.tcp_port = tcp_port
        self.log = log
        self.heartbeat = heartbeat
        self.capture = capture or Capture(None, 0)
        self._open_serial = open_serial or self._pyserial_open
        self.serial = None
        self.client = None
        self.client_lock = threading.Lock()
        self.serial_wlock = threading.Lock()
        self.stop = threading.Event()
        self.sniffer = Sniffer()
        self.latest = {'loop1': None, 'loop2': None}
        self.latest_t = {'loop1': 0.0, 'loop2': 0.0}
        self.totals = collections.Counter()
        self._period = collections.Counter()
        self._seen = set()
        self.listener = None
        self.threads = []

    # ---------------------------------------------------------------- serial

    def _pyserial_open(self):
        import serial
        # timeout set once: reassigning it flushes the PL2303 receive buffer
        return serial.Serial(port=self.port_name, baudrate=self.baud,
                             bytesize=8, parity='N', stopbits=1, timeout=0.05)

    def _serial_loop(self):
        tries = 0
        while not self.stop.is_set():
            if self.serial is None:
                try:
                    self.serial = self._open_serial()
                    self.log('opened %s at %d' % (self.port_name, self.baud))
                    tries = 0
                except Exception as e:
                    delay = REOPEN_BACKOFF[min(tries, len(REOPEN_BACKOFF) - 1)]
                    if tries == 0 or delay == REOPEN_BACKOFF[-1]:
                        self.log('cannot open %s: %s' % (self.port_name, e))
                    tries += 1
                    self.stop.wait(delay)
                    continue
            try:
                n = getattr(self.serial, 'in_waiting', 0) or 1
                data = self.serial.read(n)
            except Exception as e:
                self.log('serial read failed: %s' % e)
                self._close_serial()
                self._drop_client('serial failed')
                continue
            if not data:
                continue
            self.capture.write('C', data)
            self.totals['console_bytes'] += len(data)
            self._send_client(data)
            for pkt in self.sniffer.feed(data):
                self.latest[pkt['kind']] = pkt
                self.latest_t[pkt['kind']] = time.monotonic()
                self.totals[pkt['kind']] += 1
                self._period[pkt['kind']] += 1

    def _close_serial(self):
        s, self.serial = self.serial, None
        if s is not None:
            try:
                s.close()
            except Exception:
                pass

    def _write_serial(self, data):
        with self.serial_wlock:
            s = self.serial
            if s is None:
                return False
            try:
                s.write(data)
                return True
            except Exception as e:
                self.log('serial write failed: %s' % e)
                return False

    # ---------------------------------------------------------------- client

    def _send_client(self, data):
        with self.client_lock:
            c = self.client
        if c is None:
            return
        try:
            c.sendall(data)
        except OSError as e:
            self._drop_client('send failed: %s' % e, only=c)

    def _drop_client(self, why, only=None):
        with self.client_lock:
            c = self.client
            if c is None or (only is not None and c is not only):
                return
            self.client = None
        self.log('client dropped: %s' % why)
        hangup(c)

    def _client_loop(self, conn):
        while not self.stop.is_set():
            try:
                data = conn.recv(4096)
            except OSError:
                data = b''
            if not data:
                self._drop_client('closed by client', only=conn)
                return
            with self.client_lock:
                if self.client is not conn:
                    return
            self.capture.write('H', data)
            self.totals['host_bytes'] += len(data)
            self._note_host(data)
            if not self._write_serial(data):
                self._drop_client('console unavailable', only=conn)
                return

    def _note_host(self, data):
        d = describe(data)
        key = d if len(d) <= 40 else d[:40] + '...'
        self._period['cmd ' + key] += 1
        if key not in self._seen:
            self._seen.add(key)
            self.log('host: %s' % d[:200])

    def _accept_loop(self):
        while not self.stop.is_set():
            try:
                conn, addr = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                if self.stop.is_set():
                    return
                continue
            conn.settimeout(None)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self.client_lock:
                old, self.client = self.client, conn
            if old is not None:
                self.log('new client %s:%d replaces the old one' % addr)
                hangup(old)
            else:
                self.log('client connected from %s:%d' % addr)
            self.totals['connects'] += 1
            t = threading.Thread(target=self._client_loop, args=(conn,),
                                 daemon=True)
            t.start()

    # ------------------------------------------------------------- reporting

    def wind_now(self):
        """Latest LOOP wind if fresh, else None."""
        now = time.monotonic()
        fresh = {k: v for k, v in self.latest.items()
                 if v and now - self.latest_t[k] < LOOP_FRESH_S}
        if not fresh:
            return None
        src = fresh.get('loop2') or fresh.get('loop1')
        return {'wind_kt': mph_to_kt(src['wind_mph']),
                'wind_dir': src['wind_dir'],
                'gust_kt': mph_to_kt(fresh['loop2']['wind_gust_10min_mph'])
                if 'loop2' in fresh else None}

    def _summary(self):
        p, self._period = self._period, collections.Counter()
        cmds = sorted((k[4:], v) for k, v in p.items() if k.startswith('cmd '))
        self._seen.clear()
        self.log('summary: client=%s loop1=%d loop2=%d crcbad=%d cmds=%s wind=%s'
                 % ('yes' if self.client else 'no', p['loop1'], p['loop2'],
                    self.sniffer.bad, dict(cmds), self.wind_now()))

    def _beat(self):
        if not self.heartbeat:
            return
        doc = {'pid': os.getpid(), 'version': VERSION,
               'state': 'ok' if self.serial else 'no_port',
               'client': self.client is not None,
               'epoch': int(time.time()),
               'wall': time.strftime('%Y-%m-%dT%H:%M:%S'),
               'totals': dict(self.totals), 'wind': self.wind_now()}
        tmp = self.heartbeat + '.tmp'
        try:
            with open(tmp, 'w') as f:
                json.dump(doc, f)
            os.replace(tmp, self.heartbeat)
        except OSError as e:
            self.log('heartbeat write failed: %s' % e)

    # ------------------------------------------------------------- lifecycle

    def start(self):
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if os.name != 'nt':
            self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind((self.bind, self.tcp_port))
        self.listener.listen(2)
        self.listener.settimeout(0.5)
        self.tcp_port = self.listener.getsockname()[1]
        self.log('%s listening on %s:%d for %s'
                 % (VERSION, self.bind, self.tcp_port, self.port_name))
        for fn in (self._serial_loop, self._accept_loop):
            t = threading.Thread(target=fn, daemon=True)
            t.start()
            self.threads.append(t)

    def run_forever(self):
        next_sum = time.monotonic() + SUMMARY_S
        while not self.stop.is_set():
            self._beat()
            self.stop.wait(HEARTBEAT_S)
            if time.monotonic() >= next_sum:
                self._summary()
                next_sum += SUMMARY_S

    def shutdown(self):
        self.stop.set()
        try:
            self.listener.close()
        except (OSError, AttributeError):
            pass
        self._drop_client('shutdown')
        for t in self.threads:
            t.join(2)
        self._close_serial()


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('--port', default='COM4')
    p.add_argument('--baud', type=int, default=19200)
    p.add_argument('--bind', default='127.0.0.1')
    p.add_argument('--tcp-port', type=int, default=22222)
    p.add_argument('--log', default=r'C:\cycwx\log\wlproxy.log')
    p.add_argument('--heartbeat', default=r'C:\cycwx\wlproxy.json')
    p.add_argument('--capture', default=None,
                   help='raw hex transcript of both directions')
    p.add_argument('--capture-mb', type=float, default=20)
    p.add_argument('--quiet', action='store_true')
    args = p.parse_args(argv)

    log = make_logger(args.log, args.quiet)
    proxy = Proxy(args.port, args.baud, args.bind, args.tcp_port, log,
                  heartbeat=args.heartbeat,
                  capture=Capture(args.capture, int(args.capture_mb * 1e6)))
    try:
        proxy.start()
        proxy.run_forever()
    except KeyboardInterrupt:
        pass
    finally:
        proxy.shutdown()
        log('stopped')
    return 0


if __name__ == '__main__':
    sys.exit(main())
