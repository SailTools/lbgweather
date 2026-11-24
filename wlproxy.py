#!/usr/bin/env python3
"""Share the console with WeatherLink by posing as a WeatherLinkIP logger.

WeatherLink 6 can reach a console over TCP (Setup -> Communications Port ->
TCP/IP, port 22222) instead of a COM port. This process owns COM4, listens on
that socket, and forwards bytes both ways untouched. LOOP packets WeatherLink
asks for are decoded on the way past.

PASSTHROUGH ONLY: nothing here ever writes to the console except bytes the
client sent. If this process dies WeatherLink loses the console, so any
unexpected failure exits the process for the scheduler to restart it.
"""

import argparse
import collections
import json
import queue
import os
import socket
import subprocess
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from davis_protocol import (LOOP_SIZE, crc_ok, decode_loop, mph_to_kt,  # noqa: E402
                            observation_from_loop)

VERSION = 'wlproxy-0.6'
SUMMARY_S = 60
HEARTBEAT_S = 15
REOPEN_BACKOFF = (1, 2, 5, 10, 30)
LOOP_FRESH_S = 90               # WeatherLink polls LOOP about once a minute
SERIAL_WRITE_TIMEOUT_S = 2
CLIENT_SEND_TIMEOUT_S = 5
# host talking but console silent this long: reopen the port
CONSOLE_SILENT_S = 60
# still silent across reopens this long: reset the USB-serial device
DEVICE_RESET_AFTER_S = 300
DEVICE_RESET_MIN_S = 1800
DEVICE_RESET_TIMEOUT_S = 90
BIND_RETRY_S = 5
CONNECT_LOG_PER_PERIOD = 5
# spooling: one observation per WeatherLink poll, at most this often
EMIT_MIN_S = 45
# LOOP1 and LOOP2 from one poll arrive a second or so apart
PAIR_WINDOW_S = 15
# a wall-clock step bigger than this between emits means a clock correction
CLOCK_JUMP_S = 30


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


def windows_device_reset(port_name, log):
    """Disable and re-enable the PnP device behind port_name (needs admin).

    A wedged PL2303 still opens but never delivers data; reopening the port
    does not clear it, a device restart does.
    """
    ps = ("$d = Get-PnpDevice -Class Ports -PresentOnly | "
          "Where-Object { $_.FriendlyName -like '*(%s)' }; "
          "if (-not $d) { exit 3 }; "
          "Disable-PnpDevice -InstanceId $d.InstanceId -Confirm:$false; "
          "Start-Sleep 3; "
          "Enable-PnpDevice -InstanceId $d.InstanceId -Confirm:$false" % port_name)
    try:
        r = subprocess.run(['powershell', '-NoProfile', '-NonInteractive',
                            '-Command', ps], capture_output=True, text=True,
                           timeout=DEVICE_RESET_TIMEOUT_S,
                           creationflags=getattr(subprocess,
                                                 'CREATE_NO_WINDOW', 0))
    except Exception as e:
        log('device reset of %s failed: %s' % (port_name, e))
        return False
    if r.returncode != 0:
        log('device reset of %s failed rc=%d: %s'
            % (port_name, r.returncode, (r.stderr or r.stdout).strip()[:300]))
        return False
    return True


def tz_suffix(epoch):
    off = time.localtime(epoch).tm_gmtoff
    sign = '+' if off >= 0 else '-'
    off = abs(off)
    return '%s%02d:%02d' % (sign, off // 3600, (off % 3600) // 60)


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
    """Optional raw transcript, bounded in size. Never raises."""

    def __init__(self, path, max_bytes, log=None):
        self.log = log or (lambda m: None)
        self.lock = threading.Lock()
        self.left = max_bytes
        self.f = None
        if path:
            try:
                self.f = open(path, 'a')
            except OSError as e:
                self.log('capture disabled: %s' % e)

    def write(self, direction, data):
        if self.f is None:
            return
        line = '%.3f %s %s\n' % (time.time(), direction, data.hex())
        with self.lock:
            if self.f is None:
                return
            try:
                self.f.write(line)
                self.f.flush()
                self.left -= len(line)
                if self.left <= 0:
                    self.f.write('# capture limit reached\n')
                    self._close('capture limit reached')
            except (OSError, ValueError) as e:
                self._close('capture disabled: %s' % e)

    def _close(self, why):
        f, self.f = self.f, None
        try:
            f.close()
        except (OSError, ValueError):
            pass
        self.log(why)


class Client:
    def __init__(self, sock, addr):
        self.sock = sock
        self.addr = addr
        # console bytes go to a new client only once it has spoken, so the
        # tail of a reply to the previous client isn't handed to it
        self.live = False


class Proxy:
    def __init__(self, port_name, baud, bind, tcp_port, log,
                 heartbeat=None, capture=None, open_serial=None,
                 spool=None, reset_device=None):
        self.port_name = port_name
        self.baud = baud
        self.bind = bind
        self.tcp_port = tcp_port
        self.log = log
        self.heartbeat = heartbeat
        self.capture = capture or Capture(None, 0)
        self._open_serial = open_serial or self._pyserial_open
        if reset_device is None and sys.platform == 'win32':
            reset_device = windows_device_reset
        self._reset_device = reset_device
        # last console byte; unlike last_console_t, not reset on reopen
        self.last_data_t = time.monotonic()
        self.last_reset_t = None
        # lock order: serial_lock before client_lock
        self.serial = None
        self.serial_lock = threading.Lock()
        self.client = None
        self.client_lock = threading.Lock()
        self.stats_lock = threading.Lock()
        self.stop = threading.Event()
        self.sniffer = Sniffer()
        self.latest = {'loop1': None, 'loop2': None}
        self.latest_t = {'loop1': 0.0, 'loop2': 0.0}
        self.last_console_t = 0.0
        self.last_host_t = 0.0
        self.totals = collections.Counter()
        self._period = collections.Counter()
        self._seen = set()
        self.listener = None
        self.threads = []
        self.spool = spool
        self.emit_q = queue.Queue(maxsize=20)
        self.last_emit_t = 0.0
        self.last_spooled_t = 0.0
        self._clock_offset = None

    def count(self, key, n=1):
        with self.stats_lock:
            self.totals[key] += n
            self._period[key] += n

    # ---------------------------------------------------------------- serial

    def _pyserial_open(self):
        import serial
        # timeout set once: reassigning it flushes the PL2303 receive buffer
        return serial.Serial(port=self.port_name, baudrate=self.baud,
                             bytesize=8, parity='N', stopbits=1, timeout=0.05,
                             write_timeout=SERIAL_WRITE_TIMEOUT_S)

    def _invalidate(self, s, why):
        """Close serial handle s if it is still current. Safe from any thread."""
        try:
            s.cancel_write()            # unblock a writer stuck on a dead port
        except Exception:
            pass
        with self.serial_lock:
            if self.serial is not s:
                return
            self.serial = None
        self.log('closing %s: %s' % (self.port_name, why))
        try:
            s.close()
        except Exception:
            pass
        self._drop_client('console unavailable')

    def _serial_loop(self):
        tries = 0
        while not self.stop.is_set():
            s = self.serial
            if s is None:
                if tries:
                    delay = REOPEN_BACKOFF[min(tries - 1, len(REOPEN_BACKOFF) - 1)]
                    if self.stop.wait(delay):
                        return
                try:
                    s = self._open_serial()
                except Exception as e:
                    if tries == 0 or tries % 10 == 0:
                        self.log('cannot open %s: %s' % (self.port_name, e))
                    tries += 1
                    continue
                with self.serial_lock:
                    self.serial = s
                self.last_console_t = self.last_host_t = time.monotonic()
                self.log('opened %s at %d' % (self.port_name, self.baud))
                tries += 1              # reset only once data arrives
            try:
                n = getattr(s, 'in_waiting', 0) or 1
                data = s.read(n)
            except Exception as e:
                self._invalidate(s, 'read failed: %s' % e)
                continue
            now = time.monotonic()
            if not data:
                if (self.last_host_t - self.last_console_t > CONSOLE_SILENT_S
                        and now - self.last_console_t > CONSOLE_SILENT_S):
                    self._invalidate(s, 'console silent %ds while host talks'
                                     % (now - self.last_console_t))
                    self._maybe_reset_device(now)
                continue
            tries = 0
            self.last_console_t = self.last_data_t = now
            self._send_client(data)
            # diagnostics after forwarding
            self.capture.write('C', data)
            self.count('console_bytes', len(data))
            for pkt in self.sniffer.feed(data):
                self.latest[pkt['kind']] = pkt
                self.latest_t[pkt['kind']] = now
                self.count(pkt['kind'])
                if pkt['kind'] == 'loop2':
                    self._queue_obs(now)

    def _maybe_reset_device(self, now):
        """Called with the port closed after a silent-console reopen."""
        if (self._reset_device is None
                or now - self.last_data_t < DEVICE_RESET_AFTER_S
                or (self.last_reset_t is not None
                    and now - self.last_reset_t < DEVICE_RESET_MIN_S)):
            return
        self.last_reset_t = now
        self.count('device_resets')
        self.log('console silent %ds across reopens: resetting %s device'
                 % (now - self.last_data_t, self.port_name))
        if self._reset_device(self.port_name, self.log):
            self.log('device reset of %s done' % self.port_name)

    def _queue_obs(self, now):
        """Hand a LOOP1/LOOP2 pair to the spool writer; never blocks."""
        if self.spool is None or now - self.last_emit_t < EMIT_MIN_S:
            return
        if not self.latest['loop1'] or now - self.latest_t['loop1'] > PAIR_WINDOW_S:
            return
        self.last_emit_t = now
        item = (self.latest['loop1'], self.latest['loop2'], time.time(), now)
        try:
            self.emit_q.put_nowait(item)
        except queue.Full:
            self.count('emit_dropped')

    def _spool_loop(self):
        while not self.stop.is_set():
            try:
                loop1, loop2, wall, mono = self.emit_q.get(timeout=0.5)
            except queue.Empty:
                continue
            offset = wall - mono
            prev, self._clock_offset = self._clock_offset, offset
            if prev is not None and abs(offset - prev) > CLOCK_JUMP_S:
                self.log('wall clock stepped %+.0fs; skipping one observation'
                         % (offset - prev))
                continue
            obs = observation_from_loop(loop1, loop2)
            obs['obs_ts'] = (time.strftime('%Y-%m-%dT%H:%M:%S',
                                           time.localtime(wall)) + tz_suffix(wall))
            try:
                self.spool.append([obs], collector={
                    'version': VERSION, 'source': 'wlproxy',
                    'port': self.port_name, 'crc_bad': self.sniffer.bad})
                self.spool.prune()
            except Exception as e:
                self.count('emit_failed')
                self.log('spool write failed: %s' % e)
                continue
            self.count('spooled')
            self.last_spooled_t = time.monotonic()

    def _write_serial(self, client, data):
        """Write client bytes if client still owns the session."""
        failed = None
        with self.serial_lock:
            if self.client is not client:
                return False
            s = self.serial
            if s is None:
                return False
            client.live = True          # before the write: replies are fast
            try:
                n = s.write(data)
                if n is not None and n != len(data):
                    failed = 'short write %d of %d' % (n, len(data))
            except Exception as e:
                failed = 'write failed: %s' % e
            if not failed:
                return True
        self._invalidate(s, failed)
        return False

    # ---------------------------------------------------------------- client

    def _send_client(self, data):
        with self.client_lock:
            c = self.client
        if c is None or not c.live:
            return
        try:
            c.sock.sendall(data)
        except OSError as e:
            # includes socket.timeout: a client that stops reading
            self._drop_client('send failed: %s' % e, only=c)

    def _drop_client(self, why, only=None):
        with self.client_lock:
            c = self.client
            if c is None or (only is not None and c is not only):
                return
            self.client = None
        self.count('drops')
        self._log_conn('client dropped: %s' % why)
        hangup(c.sock)

    def _client_loop(self, client):
        while not self.stop.is_set():
            try:
                data = client.sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                data = b''
            if not data:
                self._drop_client('closed by client', only=client)
                return
            if not self._write_serial(client, data):
                if self.client is client:
                    self._drop_client('console unavailable', only=client)
                return
            self.last_host_t = time.monotonic()
            self.capture.write('H', data)
            self.count('host_bytes', len(data))
            self._note_host(data)

    def _note_host(self, data):
        d = describe(data)
        key = d if len(d) <= 40 else d[:40] + '...'
        with self.stats_lock:
            # period only: DMPAFT stamps make the key set unbounded
            self._period['cmd ' + key] += 1
            new = key not in self._seen
            self._seen.add(key)
        if new:
            self.log('host: %s' % d[:200])

    def _log_conn(self, msg):
        # WeatherLink may reconnect per poll; don't let that flood the log
        with self.stats_lock:
            self._period['conn_logs'] += 1
            quiet = self._period['conn_logs'] > CONNECT_LOG_PER_PERIOD
        if not quiet:
            self.log(msg)

    def _accept_loop(self):
        while not self.stop.is_set():
            try:
                conn, addr = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                if self.stop.is_set():
                    return
                time.sleep(0.1)
                continue
            try:
                conn.settimeout(CLIENT_SEND_TIMEOUT_S)
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                client = Client(conn, addr)
                with self.serial_lock:      # no client write in flight
                    with self.client_lock:
                        old, self.client = self.client, client
                t = threading.Thread(target=self._guard,
                                     args=(self._client_loop, client),
                                     daemon=True)
                t.start()
            except Exception as e:
                self.log('accept setup failed: %s' % e)
                with self.client_lock:
                    if self.client is not None and self.client.sock is conn:
                        self.client = None
                hangup(conn)
                continue
            self.count('connects')
            if old is not None:
                self._log_conn('new client %s:%d replaces the old one' % addr)
                hangup(old.sock)
            else:
                self._log_conn('client connected from %s:%d' % addr)

    def _guard(self, fn, *args):
        """Any exception in a worker is fatal: log it and exit."""
        try:
            fn(*args)
        except Exception:
            self.log('FATAL in %s:\n%s' % (fn.__name__, traceback.format_exc()))
            self._fatal()

    def _fatal(self):
        self.write_heartbeat('dead')
        os._exit(2)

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
        with self.stats_lock:
            p, self._period = dict(self._period), collections.Counter()
            self._seen.clear()
        cmds = sorted((k[4:], v) for k, v in p.items() if k.startswith('cmd '))
        self.log('summary: client=%s connects=%d drops=%d loop1=%d loop2=%d '
                 'crcbad=%d console_age=%s cmds=%s wind=%s'
                 % ('yes' if self.client else 'no', p.get('connects', 0),
                    p.get('drops', 0), p.get('loop1', 0), p.get('loop2', 0),
                    self.sniffer.bad, self.console_age(), dict(cmds),
                    self.wind_now()))

    def console_age(self):
        if not self.last_console_t:
            return None
        return int(time.monotonic() - self.last_console_t)

    def write_heartbeat(self, state=None):
        if not self.heartbeat:
            return
        with self.stats_lock:
            totals = dict(self.totals)
        doc = {'pid': os.getpid(), 'version': VERSION,
               'state': state or ('ok' if self.serial else 'no_port'),
               'client': self.client is not None,
               'console_age_s': self.console_age(),
               'epoch': int(time.time()),
               'wall': time.strftime('%Y-%m-%dT%H:%M:%S'),
               'spool_age_s': (int(time.monotonic() - self.last_spooled_t)
                               if self.last_spooled_t else None),
               'totals': totals, 'wind': self.wind_now()}
        tmp = self.heartbeat + '.tmp'
        try:
            with open(tmp, 'w') as f:
                json.dump(doc, f)
            os.replace(tmp, self.heartbeat)
        except OSError as e:
            self.log('heartbeat write failed: %s' % e)

    # ------------------------------------------------------------- lifecycle

    def _bind(self):
        while not self.stop.is_set():
            ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                if os.name == 'nt':
                    ls.setsockopt(socket.SOL_SOCKET,
                                  socket.SO_EXCLUSIVEADDRUSE, 1)
                else:
                    ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                ls.bind((self.bind, self.tcp_port))
                ls.listen(2)
                ls.settimeout(0.5)
                return ls
            except OSError as e:
                ls.close()
                self.log('cannot listen on %s:%d: %s; retrying'
                         % (self.bind, self.tcp_port, e))
                self.stop.wait(BIND_RETRY_S)
        return None

    def start(self):
        self.listener = self._bind()
        if self.listener is None:
            return
        self.tcp_port = self.listener.getsockname()[1]
        self.log('%s listening on %s:%d for %s'
                 % (VERSION, self.bind, self.tcp_port, self.port_name))
        fns = [self._serial_loop, self._accept_loop]
        if self.spool is not None:
            fns.append(self._spool_loop)
        for fn in fns:
            t = threading.Thread(target=self._guard, args=(fn,), daemon=True,
                                 name=fn.__name__)
            t.start()
            self.threads.append(t)

    def run_forever(self):
        next_sum = time.monotonic() + SUMMARY_S
        while not self.stop.is_set():
            dead = [t.name for t in self.threads if not t.is_alive()]
            if dead:
                self.log('FATAL: worker thread(s) gone: %s' % dead)
                self._fatal()
            self.write_heartbeat()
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
        s = self.serial
        if s is not None:
            self._invalidate(s, 'shutdown')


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
    p.add_argument('--spool', default=None,
                   help='write one observation per WeatherLink poll here')
    p.add_argument('--quiet', action='store_true')
    args = p.parse_args(argv)

    log = make_logger(args.log, args.quiet)
    spool = None
    if args.spool:
        # forwarding matters more than spooling: carry on without it
        try:
            from spool import Spool
            spool = Spool(args.spool, log=log)
        except Exception as e:
            log('spool disabled: %s' % e)
    proxy = Proxy(args.port, args.baud, args.bind, args.tcp_port, log,
                  heartbeat=args.heartbeat, spool=spool,
                  capture=Capture(args.capture, int(args.capture_mb * 1e6), log))
    rc = 0
    try:
        proxy.start()
        proxy.run_forever()
    except KeyboardInterrupt:
        pass
    except Exception:
        log('FATAL in main:\n%s' % traceback.format_exc())
        rc = 2
    finally:
        proxy.shutdown()
        proxy.write_heartbeat('stopped')
        log('stopped')
    return rc


if __name__ == '__main__':
    sys.exit(main())
