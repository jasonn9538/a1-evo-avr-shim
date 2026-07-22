"""Check that GET_AVRSTS / GET_AVRINF parse correctly through the shim.

    python selftest.py 127.0.0.1      # through the shim  -> should PASS
    python selftest.py 192.168.1.50   # straight to the AVR -> may FAIL, which
                                      #   is the bug this repo works around
"""
import binascii
import json
import socket
import sys
import time

COMMANDS = {
    'GET_AVRSTS': binascii.unhexlify('54001300004745545f41565253545300000089'),
    'GET_AVRINF': binascii.unhexlify('54001300004745545f415652494e460000006c'),
}

HEADER_LEN = 18  # 'R' + total_len(2) + 00 00 + command(10) + flag(1) + payload_len(2)


def split_frames(buf):
    """Split a buffer into complete 'R' frames.

    A receiver that is mid-measurement also pushes unsolicited event frames
    (e.g. START_CHNL {"Comm":"INPROGRESS"}), so the reply to our command is not
    necessarily the only thing in the buffer.
    """
    frames = []
    off = 0
    while off + 3 <= len(buf):
        if buf[off:off + 1] != b'R':
            break
        total_len = int.from_bytes(buf[off + 1:off + 3], 'big')
        if total_len < 4 or off + total_len > len(buf):
            break
        frames.append(buf[off:off + total_len])
        off += total_len
    return frames


def probe(host, name, packet, port=1256, timeout=10):
    sock = socket.socket()
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        sock.sendall(packet)
        time.sleep(1.5)
        data = sock.recv(65536)
    finally:
        sock.close()

    if len(data) < HEADER_LEN + 1:
        print('%s: FAIL - short response (%d bytes)' % (name, len(data)))
        return False

    # Pick out the frame that answers the command we sent; ignore event frames.
    frames = split_frames(data)
    wanted = packet[5:15].rstrip(b'\x00')
    match = [f for f in frames if f[5:15].rstrip(b'\x00') == wanted]
    if not match:
        print('%s: FAIL - no %s frame in %d bytes (%d frames)'
              % (name, wanted.decode('latin1'), len(data), len(frames)))
        return False
    extra = len(frames) - len(match)
    if extra:
        print('%s: (ignoring %d unsolicited event frame(s) - receiver is busy)'
              % (name, extra))
    data = match[0]

    total_len = int.from_bytes(data[1:3], 'big')
    payload_len = int.from_bytes(data[16:18], 'big')
    low = payload_len & 0xFF
    first_brace = data.decode('latin1').find('{')
    checksum_ok = (sum(data[:-1]) & 0xFF) == data[-1]

    print('%s:' % name)
    print('   total_len=%d  payload_len=%d (0x%04x)  low byte=0x%02x %r'
          % (total_len, payload_len, payload_len, low, chr(low)))
    print('   received %d bytes, first brace at offset %d (want %d)'
          % (len(data), first_brace, HEADER_LEN))
    print('   checksum %s' % ('VALID' if checksum_ok else 'BROKEN'))

    problems = []
    if first_brace != HEADER_LEN:
        problems.append('first brace at %d, not %d -- the app will misparse this'
                        % (first_brace, HEADER_LEN))
    if not checksum_ok:
        problems.append('checksum mismatch')
    try:
        parsed = json.loads(data[first_brace:data.rfind(b'}') + 1].decode('latin1'))
        print('   JSON parses, keys: %s' % ', '.join(list(parsed)[:6]))
    except ValueError as exc:
        problems.append('JSON does not parse: %s' % exc)

    if problems:
        for p in problems:
            print('   FAIL: %s' % p)
        return False
    print('   PASS')
    return True


def main(argv):
    if len(argv) != 2:
        print(__doc__)
        return 2
    host = argv[1]
    print('testing %s:1256\n' % host)
    results = [probe(host, name, pkt) for name, pkt in COMMANDS.items()]
    print()
    if all(results):
        print('RESULT: PASS - A1 Evo Express can parse these responses.')
        return 0
    print('RESULT: FAIL - responses will trip the GET_AVRSTS timeout bug.')
    print('If you tested the receiver directly, rerun against the shim instead.')
    return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv))
