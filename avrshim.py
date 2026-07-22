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
import re
import select
import socket
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree

DEFAULT_PORTS = [23, 80, 1256]
BRACE = 0x7B  # ASCII '{' -- the byte value that trips the app's parser

# --- UPnP/SSDP discovery -----------------------------------------------------
# These mirror what A1 Evo Express itself does, so that "found" here means the
# same thing it means to the app.
SSDP_MULTICAST_ADDR = '239.255.255.250'
SSDP_PORT = 1900
SSDP_MX = 2
SSDP_TARGETS = [
    'urn:schemas-denon-com:device:Receiver:1',
    'urn:schemas-upnp-org:device:MediaRenderer:1',
    'upnp:rootdevice',
    'ssdp:all',
]
AVR_PATTERN = re.compile(r'(Denon|Marantz)', re.IGNORECASE)
DISCOVERY_TIMEOUT = 5.0
DESCRIPTION_TIMEOUT = 5.0
USER_AGENT = 'Node.js UPnP Discovery'

RE_LOCATION = re.compile(r'LOCATION:\s*(.+)', re.IGNORECASE)
RE_USN = re.compile(r'USN:\s*(.+)', re.IGNORECASE)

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


def local_ipv4_addresses():
    """Best-effort list of this machine's IPv4 addresses.

    A machine with a VPN, a hypervisor bridge or WSL has several interfaces,
    and a multicast search sent from only the default one frequently misses the
    receiver. That is a common reason A1 Evo Express reports "Found 0 distinct
    device description(s)" on an otherwise healthy network, so we search from
    every interface rather than just one.
    """
    addresses = set()
    try:
        _, _, addrs = socket.gethostbyname_ex(socket.gethostname())
        addresses.update(a for a in addrs if not a.startswith('127.'))
    except socket.error:
        pass
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(('8.8.8.8', 80))  # UDP connect sends no traffic
            addresses.add(probe.getsockname()[0])
        finally:
            probe.close()
    except socket.error:
        pass
    return sorted(addresses)


def _msearch_datagram(target):
    return ('M-SEARCH * HTTP/1.1\r\n'
            'HOST: %s:%d\r\n'
            'MAN: "ssdp:discover"\r\n'
            'MX: %d\r\n'
            'ST: %s\r\n'
            '\r\n' % (SSDP_MULTICAST_ADDR, SSDP_PORT, SSDP_MX, target)).encode('ascii')


def _collect_ssdp_responses(timeout):
    """Send M-SEARCH from every local interface and gather LOCATION headers."""
    sockets = []
    for address in local_ipv4_addresses() + ['0.0.0.0']:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
            if address != '0.0.0.0':
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                                socket.inet_aton(address))
            sock.bind((address, 0))
            sock.setblocking(False)
        except socket.error as exc:
            log('  could not open a search socket on %s: %s' % (address, exc))
            continue
        sockets.append(sock)
        for target in SSDP_TARGETS:
            try:
                sock.sendto(_msearch_datagram(target),
                            (SSDP_MULTICAST_ADDR, SSDP_PORT))
            except socket.error as exc:
                log('  error sending M-SEARCH for %s from %s: %s'
                    % (target, address, exc))

    if not sockets:
        return {}

    found = {}  # location url -> usn
    deadline = time.time() + timeout
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        readable, _, _ = select.select(sockets, [], [], min(remaining, 0.5))
        for sock in readable:
            try:
                data, _ = sock.recvfrom(65535)
            except socket.error:
                continue
            text = data.decode('latin1', 'replace')
            location = RE_LOCATION.search(text)
            if not location:
                continue
            url = location.group(1).strip()
            usn = RE_USN.search(text)
            found.setdefault(url, usn.group(1).strip() if usn else '')

    for sock in sockets:
        sock.close()
    return found


def fetch_device_description(url, retries=1):
    """Fetch a UPnP device description, retrying once as the app does."""
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    last_error = None
    for _ in range(retries + 1):
        try:
            with urllib.request.urlopen(request, timeout=DESCRIPTION_TIMEOUT) as resp:
                return resp.read()
        except (urllib.error.URLError, socket.error, OSError) as exc:
            last_error = exc
    log('  error fetching description for %s: %s' % (url, last_error))
    return None


def _first_text(root, tag_name):
    """Find a tag by local name, ignoring the UPnP XML namespace."""
    for element in root.iter():
        if element.tag.rsplit('}', 1)[-1].lower() == tag_name.lower():
            if element.text and element.text.strip():
                return element.text.strip()
    return None


def parse_device_description(xml_bytes):
    try:
        root = ElementTree.fromstring(xml_bytes)
    except ElementTree.ParseError:
        log('  invalid device description XML structure')
        return None
    return {
        'manufacturer': _first_text(root, 'manufacturer') or 'Unknown Manufacturer',
        'friendlyName': _first_text(root, 'friendlyName') or '',
        'modelName': _first_text(root, 'modelName') or '',
        'deviceType': _first_text(root, 'deviceType') or '',
    }


def discover_receivers(timeout=DISCOVERY_TIMEOUT):
    """Find Denon/Marantz receivers, mirroring A1 Evo Express's own logic.

    Returns a list of dicts with 'ip', 'manufacturer', 'modelName',
    'friendlyName' and 'location'.
    """
    log('Searching for AV receivers via UPnP (Timeout: %gs)...' % timeout)
    locations = _collect_ssdp_responses(timeout)
    log('Found %d distinct device description(s).' % len(locations))

    candidates = []
    for url in sorted(locations):
        body = fetch_device_description(url)
        if body is None:
            continue
        info = parse_device_description(body)
        if info is None:
            continue
        haystack = ' '.join([info['manufacturer'], info['friendlyName'],
                             info['modelName'], info['deviceType'], url])
        if not AVR_PATTERN.search(haystack):
            continue
        host = urllib.parse.urlparse(url).hostname
        if not host:
            continue
        info['ip'] = host
        info['location'] = url
        candidates.append(info)

    log('Filtered down to %d potential AVR description(s).' % len(candidates))

    unique = {}
    for info in candidates:
        unique.setdefault(info['ip'], info)
    log('Found %d unique IP address(es) associated with potential AVRs.'
        % len(unique))
    return [unique[ip] for ip in sorted(unique)]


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
    parser.add_argument('avr_ip', nargs='?',
                        help="the receiver's IP address, e.g. 192.168.1.50. "
                             'Omit it to search for the receiver automatically.')
    parser.add_argument('--listen', default='0.0.0.0',
                        help='address to listen on (default: 0.0.0.0)')
    parser.add_argument('--ports', default=','.join(str(p) for p in DEFAULT_PORTS),
                        help='comma-separated ports to forward (default: 23,80,1256)')
    parser.add_argument('--list', dest='list_only', action='store_true',
                        help='search for receivers, print what was found, and exit')
    parser.add_argument('--timeout', type=float, default=DISCOVERY_TIMEOUT,
                        help='discovery timeout in seconds (default: %g)'
                             % DISCOVERY_TIMEOUT)
    args = parser.parse_args(argv)

    avr_ip = args.avr_ip
    if args.list_only or not avr_ip:
        found = discover_receivers(args.timeout)
        for info in found:
            label = info['friendlyName'] or info['modelName'] or 'unnamed'
            log('  %-15s %s %s (%s)' % (info['ip'], info['manufacturer'],
                                        info['modelName'], label))
        if args.list_only:
            return 0 if found else 1
        if not found:
            log('UPnP discovery did not automatically identify a target AVR.')
            log('This can happen if the AVR is busy (e.g. an active HDMI link with')
            log('a TV) or due to limited network availability (firewall or VPN).')
            log('Re-run with the address directly:  python avrshim.py <AVR_IP>')
            return 1
        if len(found) > 1:
            log('More than one receiver found. Re-run naming the one you want:')
            for info in found:
                log('    python avrshim.py %s' % info['ip'])
            return 1
        avr_ip = found[0]['ip']
        log('Using discovered receiver at %s (%s %s)'
            % (avr_ip, found[0]['manufacturer'], found[0]['modelName']))

    ports = [int(p) for p in args.ports.split(',') if p.strip()]
    bound = []
    for port in ports:
        handler = type('Handler%d' % port, (Handler,),
                       {'port': port, 'avr': avr_ip})
        try:
            server = Server((args.listen, port), handler)
        except OSError as exc:
            log('could not bind port %d: %s (skipping)' % (port, exc))
            continue
        threading.Thread(target=server.serve_forever, daemon=True).start()
        bound.append(port)
        log('listening on %s:%d -> %s:%d' % (args.listen, port, avr_ip, port))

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
