"""Bounded, certificate-verified DNS probes shared by settings and maintenance."""
import base64
import secrets
import shutil
import socket
import ssl
import struct
import subprocess
import urllib.error
import urllib.parse
import urllib.request


def dns_question(name):
    ident = secrets.randbelow(65536)
    labels = name.encode('idna').split(b'.')
    if any(not label or len(label) > 63 for label in labels):
        raise ValueError('Invalid DNS name')
    packet = struct.pack('!HHHHHH', ident, 0x100, 1, 0, 0, 0)
    packet += b''.join(bytes([len(label)]) + label for label in labels) + b'\0\0\1\0\1'
    return ident, packet


def _skip_name(data, pos):
    for _ in range(128):
        length = data[pos]
        if length == 0:
            return pos + 1
        if length & 0xC0 == 0xC0:
            if pos + 1 >= len(data):
                raise ValueError('Truncated DNS name')
            return pos + 2
        if length > 63:
            raise ValueError('Invalid DNS label')
        pos += length + 1
    raise ValueError('Invalid DNS name')


def dns_answer(data, ident):
    reply_id, flags, questions, count, _, _ = struct.unpack('!HHHHHH', data[:12])
    if reply_id != ident or not flags & 0x8000 or flags & 0x200:
        raise ValueError('Invalid or truncated DNS response')
    pos = 12
    for _ in range(questions):
        pos = _skip_name(data, pos) + 4
    addresses = []
    for _ in range(count):
        pos = _skip_name(data, pos)
        kind, cls, _, size = struct.unpack('!HHIH', data[pos:pos + 10])
        pos += 10
        value = data[pos:pos + size]
        if len(value) != size:
            raise ValueError('Truncated DNS record')
        if kind == cls == 1 and size == 4:
            addresses.append(socket.inet_ntoa(value))
        pos += size
    return {'rcode': flags & 15, 'addresses': sorted(set(addresses))}


def _read_exact(sock, size):
    chunks = bytearray()
    while len(chunks) < size:
        data = sock.recv(size - len(chunks))
        if not data:
            raise ValueError('Incomplete DNS response')
        chunks.extend(data)
    return bytes(chunks)


def query_dot(hostname, *, address=None, name='example.com', timeout=6):
    ident, packet = dns_question(name)
    with socket.create_connection((address or hostname, 853), timeout=timeout) as raw:
        with ssl.create_default_context().wrap_socket(raw, server_hostname=hostname) as sock:
            sock.sendall(struct.pack('!H', len(packet)) + packet)
            size = struct.unpack('!H', _read_exact(sock, 2))[0]
            return dns_answer(_read_exact(sock, size), ident)


def query_doh(endpoint, name, *, timeout=8):
    ident, packet = dns_question(name)
    query = base64.urlsafe_b64encode(packet).decode().rstrip('=')
    url = endpoint + ('&' if '?' in endpoint else '?') + urllib.parse.urlencode({'dns': query})
    request = urllib.request.Request(url, headers={'Accept': 'application/dns-message'})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            content_type = response.headers.get_content_type()
            data = response.read(65536)
            if content_type != 'application/dns-message':
                raise ValueError('Expected application/dns-message')
    except urllib.error.HTTPError as error:
        # Quad9 and some other operators require HTTP/2. Never disable TLS verification.
        if error.code != 505 or not shutil.which('curl'):
            raise
        result = subprocess.run(
            ['curl', '--http2', '--fail', '--silent', '--show-error',
             '--max-time', str(timeout), '--header', 'Accept: application/dns-message', url],
            capture_output=True, timeout=timeout + 2, check=True,
        )
        data = result.stdout
    return dns_answer(data, ident)


def query_plain(address, name='example.com', *, tcp=False, timeout=3, interface=None):
    ident, packet = dns_question(name)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        if interface:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b'\0')
        sock.connect((address, 53))
        if tcp:
            sock.sendall(struct.pack('!H', len(packet)) + packet)
            size = struct.unpack('!H', _read_exact(sock, 2))[0]
            data = _read_exact(sock, size)
        else:
            sock.send(packet)
            data = sock.recv(65536)
    return dns_answer(data, ident)
