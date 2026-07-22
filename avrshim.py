"""
A1 Evo Express <-> Denon/Marantz AVR connection shim.

Works around a frame-parsing bug in A1 Evo Express that makes it hang with:

    [GET_AVRSTS] Timed out waiting for Config JSON response (no data received for 20000ms)
    [GET_AVRSTS] Timed out waiting for PreCheck JSON response (no data received for 15000ms)

Responses on the AVR calibration port (1256) are framed as:

    'R' | total_len(2) | 00 00 | command(10) | flag(1) | payload_len(2) | payload | checksum(1)

with checksum = sum(all preceding bytes) & 0xFF.

When payload_len is 0x017B (379 bytes), its low byte is 0x7B -- which is the
ASCII character '{'. A1 Evo Express scans the received buffer as text looking
for the first '{' to find the start of the JSON payload. It latches onto that
length byte one position too early, so it tries to parse

    {{"HPPlug":false,"Mic":true, ... }}

which is invalid JSON. The app then keeps waiting for the "rest" of a response
that already arrived in full, and eventually times out.

Whether you hit this is pure luck: it depends on the exact byte length of your
receiver's status JSON. That is why:

  * Unplugging the calibration mic "fixes" it -- "Mic":false is one byte longer
    than "Mic":true, making payload_len 380 (0x017C = '|'), so no collision.
    But the app requires the mic plugged in to actually measure.
  * A factory reset "fixes" it -- it changes your speaker config, which changes
    the JSON length, which moves you off the collision.
  * It comes back later -- any config change can land you back on a colliding
    length. (Saving to Speaker Preset 2 is a commonly reported trigger.)

This shim sits between the app and the receiver. When a response's payload_len
would collide with '{', it appends a single space to the payload and fixes up
both length fields and the checksum. The JSON is untouched and still parses;
the first '{' in the buffer is now the real start of the payload. Every other
byte on every other port is forwarded verbatim.

Usage:
    python avrshim.py <AVR_IP>

Then run A1 Evo Express and give it 127.0.0.1 as the receiver's IP address
instead of the receiver's real IP.
"""
import argparse
import os
import socket
import socketserver
import sys
import threading
import time

DEFAULT_PORTS = [23, 80, 1256]
BRACE = 0x7B  # ASCII '{' -- the byte value that trips the app's parser

_loglock = threading.Lock()
_logpath = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'avrshim.log')


def log(msg):
    line = '[%s] %s' % (time.strftime('%H:%M:%S'), msg)
    with _loglock:
        print(line, flush=True)
        try:
            with open(_logpath, 'a') as fh:
                fh.write(line + '\n')
        except OSError:
            pass


def patch_packet(pkt):
    """Pad a 1256 response whose payload_len low byte collides with '{'.

    Returns (packet, was_patched). Anything we do not positively recognise is
    returned untouched.
    """
    if len(pkt) < 19 or pkt[0:1] != b'R':
        return pkt, False

    payload_len = int.from_bytes(pkt[16:18], 'big')
    if payload_len & 0xFF != BRACE:
        return pkt, False
    if len(pkt) < 18 + payload_len:
        return pkt, False

    command = pkt[5:15].rstrip(b'\x00').decode('latin1', 'replace')
    payload = pkt[18:18 + payload_len]

    new_payload = payload + b' '
    new_payload_len = payload_len + 1
    new_total_len = int.from_bytes(pkt[1:3], 'big') + 1

    body = (b'R'
            + new_total_len.to_bytes(2, 'big')
            + pkt[3:5]
            + pkt[5:15]
            + pkt[15:16]
            + new_payload_len.to_bytes(2, 'big')
            + new_payload)
    patched = body + bytes([sum(body) & 0xFF])

    log('  patched %s: payload %d -> %d (0x%04x, low byte 0x%02x), checksum 0x%02x'
        % (command, payload_len, new_payload_len, new_payload_len,
           new_payload_len & 0xFF, patched[-1]))
    return patched, True


def pump_framed(src, dst):
    """AVR -> app on port 1256: reassemble frames and patch when needed."""
    buf = b''
    while True:
        try:
            data = src.recv(65536)
        except OSError:
            break
        if not data:
            break
        buf += data

        while len(buf) >= 3:
            total_len = int.from_bytes(buf[1:3], 'big')
            if buf[0:1] != b'R' or total_len < 4 or total_len > (1 << 20):
                # Not a frame we understand -- hand it over untouched.
                try:
                    dst.sendall(buf)
                except OSError:
                    return
                buf = b''
                break
            if len(buf) < total_len:
                break  # wait for the remainder
            pkt, _ = patch_packet(buf[:total_len])
            buf = buf[total_len:]
            try:
                dst.sendall(pkt)
            except OSError:
                return

    if buf:
        try:
            dst.sendall(buf)
        except OSError:
            pass
    try:
        dst.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def pump_raw(src, dst):
    while True:
        try:
            data = src.recv(65536)
        except OSError:
            break
        if not data:
            break
        try:
            dst.sendall(data)
        except OSError:
            break
    try:
        dst.shutdown(socket.SHUT_WR)
    except OSError:
        pass


class Handler(socketserver.BaseRequestHandler):
    port = None
    avr = None

    def handle(self):
        peer = '%s:%s' % self.client_address[:2]
        log('%-5d connect from %s' % (self.port, peer))
        try:
            upstream = socket.create_connection((self.avr, self.port), timeout=10)
        except OSError as exc:
            log('%-5d upstream connect to %s failed: %s' % (self.port, self.avr, exc))
            return

        upstream.settimeout(None)
        self.request.settimeout(None)

        downstream = pump_framed if self.port == 1256 else pump_raw
        thread = threading.Thread(target=downstream, args=(upstream, self.request),
                                  daemon=True)
        thread.start()
        pump_raw(self.request, upstream)
        thread.join(timeout=5)
        upstream.close()
        log('%-5d closed %s' % (self.port, peer))


class Server(socketserver.ThreadingTCPServer):
    # On Windows SO_REUSEADDR lets a second instance silently bind the same
    # port, so two shims end up racing for connections. Only enable it where it
    # means "reuse a TIME_WAIT port", not "share a live one".
    allow_reuse_address = (os.name != 'nt')
    daemon_threads = True


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Shim that fixes A1 Evo Express GET_AVRSTS timeouts.')
    parser.add_argument('avr_ip', help="the receiver's IP address, e.g. 192.168.0.107")
    parser.add_argument('--listen', default='0.0.0.0',
                        help='address to listen on (default: 0.0.0.0)')
    parser.add_argument('--ports', default=','.join(str(p) for p in DEFAULT_PORTS),
                        help='comma-separated ports to forward (default: 23,80,1256)')
    args = parser.parse_args(argv)

    ports = [int(p) for p in args.ports.split(',') if p.strip()]
    bound = []
    for port in ports:
        handler = type('Handler%d' % port, (Handler,),
                       {'port': port, 'avr': args.avr_ip})
        try:
            server = Server((args.listen, port), handler)
        except OSError as exc:
            log('could not bind port %d: %s (skipping)' % (port, exc))
            continue
        threading.Thread(target=server.serve_forever, daemon=True).start()
        bound.append(port)
        log('listening on %s:%d -> %s:%d' % (args.listen, port, args.avr_ip, port))

    if not bound:
        log('no ports could be bound, exiting')
        return 1
    if 1256 not in bound:
        log('WARNING: port 1256 is not bound -- the fix is NOT active')

    log('ready. Give A1 Evo Express 127.0.0.1 as the receiver IP address.')
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        log('shutting down')
    return 0


if __name__ == '__main__':
    sys.exit(main())
