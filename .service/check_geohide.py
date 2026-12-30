#!/usr/bin/env python3
"""Проверка GeoHide DNS и публичных страниц Spotify на Steam Deck."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import http.client
from html.parser import HTMLParser
from ipaddress import IPv4Address
import json
from pathlib import Path
import re
import socket
import ssl
import struct
import subprocess
import sys
from urllib.parse import urljoin, urlsplit

script_dir = Path(__file__).resolve().parent
sys.path[:0] = [str(script_dir.parent), str(script_dir)]
from core.dns_data import DNS_DOH, DNS_SERVERS
from core.network_probe import query_doh, query_plain
from check_site_responses import REDIRECTS, TEST_IP, pick_interface

PAGES = (
    'https://open.spotify.com/',
    'https://accounts.spotify.com/ru/login',
    'https://www.spotify.com/',
)
PATHS = {
    'open.spotify.com': re.compile(r'/(?:intl-[a-z]{2}(?:-[a-z]{2})?/?)?', re.I),
    'accounts.spotify.com': re.compile(r'/(?:[a-z]{2}(?:-[a-z]{2})?/)?login/?', re.I),
    'www.spotify.com': re.compile(r'/(?:[a-z]{2}(?:-[a-z]{2})?/?|international/?)?', re.I),
}
DOMAINS = (*PATHS, 'api-partner.spotify.com', 'spclient.wg.spotify.com')
DNS_DOMAINS = ('example.com', *DOMAINS)
REGION_NOTICE = re.compile(
    r"(?:not|isn['’]t) (?:currently |yet )?available in (?:your|this) (?:country|region)"
    r'|не\s*доступ\w*\s+(?:в|для)\s+(?:вашей|вашего|этой|этом)\s+(?:стран\w*|регион\w*)',
    re.I,
)
NO_RESPONSE = {'TimeoutError', 'ConnectionRefusedError'}
MAX_HTML_BYTES = 192 * 1024
MAX_IPS_PER_PAGE = 12
TLS = ssl.create_default_context()


class VisiblePage(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = set()
        self.text = []

    def handle_starttag(self, tag, _attrs):
        if tag in {'script', 'style', 'noscript', 'template', 'svg'}:
            self.hidden.add(tag)

    def handle_endtag(self, tag):
        self.hidden.discard(tag)

    def handle_data(self, data):
        if not self.hidden:
            self.text.append(data)


def spotify_page_kind(host, status, html):
    if not html:
        return 'http_only'
    page = VisiblePage()
    page.feed(html)
    text = ' '.join(' '.join(page.text).split())
    if REGION_NOTICE.search(text):
        return 'region_unavailable'
    if status == 200 and host == 'accounts.spotify.com' and re.search(
            r'continue with google|войти через google|welcome back|с возвращением', text, re.I):
        return 'login_page'
    if status == 200 and host == 'open.spotify.com' and re.search(
            r'<title[^>]*>[^<]*spotify[^<]*</title>', html, re.I):
        return 'web_player_page'
    return 'html_received'


def allowed_page(url):
    try:
        parsed = urlsplit(url)
        pattern = PATHS.get(parsed.hostname)
        return (parsed.scheme == 'https' and pattern is not None and parsed.port in (None, 443)
                and not parsed.username and not parsed.password and pattern.fullmatch(parsed.path or '/') is not None)
    except ValueError:
        return False


def public_url(url):
    parsed = urlsplit(url)
    return f'https://{parsed.hostname}{parsed.path or "/"}'


def system_dns_view():
    try:
        result = subprocess.run(['resolvectl', 'dns'], capture_output=True, text=True, timeout=4, check=True)
        return {'configured_resolvers': result.stdout.splitlines()}
    except (OSError, subprocess.SubprocessError) as error:
        return {'error': type(error).__name__}


def read_hosts_entries():
    found = {host: [] for host in DOMAINS}
    try:
        text = Path('/etc/hosts').read_text(encoding='utf-8', errors='replace')
    except OSError as error:
        return {'error': type(error).__name__}
    for line in text.splitlines():
        fields = line.partition('#')[0].split()
        for host in fields[1:]:
            host = host.lower().rstrip('.')
            if host in found:
                found[host].append(fields[0])
    return {host: addresses for host, addresses in found.items() if addresses}


def resolve_system(host, timeout):
    try:
        reply = subprocess.run(['getent', 'ahostsv4', host], capture_output=True, text=True, timeout=timeout)
        ips = list(dict.fromkeys(line.split()[0] for line in reply.stdout.splitlines() if line.split()))
        return host, {'addresses': ips, 'exit': reply.returncode}
    except (OSError, subprocess.SubprocessError) as error:
        return host, {'addresses': [], 'error': type(error).__name__}


def dns_job(job, timeout):
    route, interface, transport, endpoint, host, source = job
    record = {'route': route, 'transport': transport, 'server': endpoint, 'domain': host, 'source': source}
    try:
        if transport == 'DoH':
            record.update(query_doh(endpoint, host, timeout=timeout))
        else:
            record.update(query_plain(endpoint, host, tcp=transport == 'TCP', timeout=timeout, interface=interface))
    except (OSError, ValueError, IndexError, struct.error, subprocess.SubprocessError) as error:
        record['error'] = type(error).__name__
    return record


def accepted_geohide_addresses(rows, controls):
    addresses = {host: {} for host in DOMAINS}
    for row in rows:
        if row['source'] != 'GeoHide' or row.get('rcode') != 0 or row['domain'] not in addresses:
            continue
        if row['transport'] != 'DoH' and not controls.get((row['route'], row['transport']), False):
            continue
        for address in row['addresses']:
            ip = IPv4Address(address)
            if ip.is_global and not ip.is_multicast:
                addresses[row['domain']].setdefault(address, []).append(
                    {'route': row['route'], 'transport': row['transport'], 'server': row['server']})
    return addresses


def web_request(url, address, interface, timeout, *, control=False):
    parsed = urlsplit(url)
    result = {'url': public_url(url), 'ip': address}
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    connection = http.client.HTTPSConnection(parsed.hostname, timeout=timeout, context=TLS)
    try:
        sock.settimeout(timeout)
        if interface:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b'\0')
        sock.connect((address, 443))
        connection.sock = TLS.wrap_socket(sock, server_hostname=parsed.hostname)
        result['tls_verified'] = True
        path = parsed.path or '/'
        if parsed.query:
            path += '?' + parsed.query
        connection.request('HEAD' if control else 'GET', path, headers={
            'Accept': 'text/html,application/xhtml+xml', 'Accept-Encoding': 'identity',
            'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) Zapret-DNS-Check',
        })
        response = connection.getresponse()
        result['status'] = response.status
        if response.status in REDIRECTS and response.headers.get('Location'):
            return result, urljoin(url, response.headers['Location'])
        mime = response.headers.get_content_type()
        if not control and mime in ('text/html', 'application/xhtml+xml'):
            if response.headers.get('cf-mitigated') == 'challenge':
                result['page'] = 'challenge'
            else:
                charset = response.headers.get_content_charset() or 'utf-8'
                html = response.read(MAX_HTML_BYTES).decode(charset, errors='replace')
                result['page'] = spotify_page_kind(parsed.hostname, response.status, html)
    except (OSError, ValueError, LookupError, http.client.HTTPException) as error:
        result['error'] = type(error).__name__
    finally:
        connection.close()
        sock.close()
    return result, None


def check_page(job, geohide, system, timeout, web_controls):
    url, route, interface, source, address = job
    output = {'route': route, 'source': source, 'url': url, 'requests': []}
    seen = set()
    for _ in range(4):
        if url in seen or not allowed_page(url):
            output['stop'] = 'unexpected_redirect'
            break
        if not address:
            output['stop'] = 'unresolved'
            break
        seen.add(url)
        request, redirect = web_request(url, address, interface, timeout)
        host = urlsplit(url).hostname
        request['pin_confirmed'] = bool(source == 'GeoHide' and request.get('tls_verified')
                                        and web_controls.get((route, host), False))
        output['requests'].append(request)
        if not redirect:
            break
        if not allowed_page(redirect):
            output['stop'] = 'redirect_outside_public_pages'
            break
        target = urlsplit(redirect).hostname
        if target != host:
            known = geohide[target] if source == 'GeoHide' else system[target]['addresses']
            address = address if address in known else next(iter(known), None)
        url = redirect
    else:
        output['stop'] = 'redirect_limit'
    return output


def summarize(report):
    transport_labels = {'system': 'обычный маршрут', 'direct': 'прямой маршрут'}
    for row in report['dns_controls']:
        state = ('ответил контрольный адрес' if 'rcode' in row else
                 'ответа на контрольный адрес нет' if row['error'] in NO_RESPONSE else row['error'])
        print(f"DNS {row['transport']}, {transport_labels[row['route']]}: {state}")
    for host in PATHS:
        addresses = report['geohide_addresses'][host]
        print(f'{host}: GeoHide — {", ".join(addresses) or "IP не подтверждены"}')
    labels = {'web_player_page': 'открылась страница Spotify', 'login_page': 'открылась форма входа',
              'region_unavailable': 'страница сообщила об ограничении региона', 'challenge': 'проверка браузера'}
    for group in ('system_web', 'geohide_web'):
        print('\nСистемный маршрут' if group == 'system_web' else '\nПроверка адресов GeoHide')
        for row in report[group]:
            if not row['requests']:
                print(f"  {row['url']}: {row['stop']}")
                continue
            first, last = row['requests'][0], row['requests'][-1]
            status = f"HTTP {last['status']}" if 'status' in last else last.get('error', 'нет ответа')
            label = labels.get(last.get('page'), row.get('stop', ''))
            pin_note = ''
            if group == 'geohide_web' and any(not hop['pin_confirmed'] for hop in row['requests']):
                pin_note = ' (IP не подтверждён контролем)'
            print(f"  {row['url']} [{first['ip']}, {transport_labels[row['route']]}]: {status} {label}{pin_note}")


def collect_report(interface, timeout):
    routes = [('system', None)]
    if interface:
        routes.append(('direct', interface))
    plain = DNS_SERVERS['GeoHide DNS'].split()
    dns_jobs = [(route, device, transport, ip, host, 'GeoHide') for route, device in routes
                for transport in ('UDP', 'TCP') for ip in plain for host in DNS_DOMAINS]
    dns_jobs += [('system', None, 'DoH', DNS_DOH[label], host, source)
                 for label, source in [('GeoHide DNS', 'GeoHide'), ('Cloudflare', 'Cloudflare')] for host in DNS_DOMAINS]
    dns_jobs += [(route, device, transport, TEST_IP, host, 'TEST-NET')
                 for route, device in routes for transport in ('UDP', 'TCP') for host in DNS_DOMAINS[:2]]
    with ThreadPoolExecutor(max_workers=10) as pool:
        system_future = [pool.submit(resolve_system, host, timeout) for host in DNS_DOMAINS]
        dns = list(pool.map(lambda job: dns_job(job, timeout), dns_jobs))
        system = dict(task.result() for task in system_future)
    dns_controls = [row for row in dns if row['source'] == 'TEST-NET']
    controlled_dns = {}
    for row in dns_controls:
        key = row['route'], row['transport']
        controlled_dns[key] = controlled_dns.get(key, True) and row.get('error') in NO_RESPONSE
    addresses = accepted_geohide_addresses(dns, controlled_dns)

    control_jobs = [(route, device, url) for route, device in routes for url in PAGES]
    system_jobs = [(url, 'system', None, 'system', next(iter(system[urlsplit(url).hostname]['addresses']), None))
                   for url in PAGES]
    geohide_jobs = [(url, route, device, 'GeoHide', ip) for route, device in routes for url in PAGES
                    for ip in list(addresses[urlsplit(url).hostname])[:MAX_IPS_PER_PAGE]]
    with ThreadPoolExecutor(max_workers=8) as pool:
        controls = list(pool.map(lambda job: web_request(job[2], TEST_IP, job[1], min(timeout, 3), control=True)[0],
                                 control_jobs))
        web_controls = {(route, urlsplit(url).hostname): outcome.get('error') in NO_RESPONSE
                        and not outcome.get('tls_verified')
                        for (route, _, url), outcome in zip(control_jobs, controls)}
        checks = list(pool.map(lambda job: check_page(job, addresses, system, timeout, web_controls),
                               system_jobs + geohide_jobs))

    return {'version': 1, 'checked_at': datetime.now().astimezone().isoformat(), 'direct_interface': interface,
            'system_dns': system_dns_view(), 'spotify_hosts_entries': read_hosts_entries(),
            'system_resolution': system, 'dns': [row for row in dns if row['source'] != 'TEST-NET'],
            'dns_controls': dns_controls, 'geohide_addresses': addresses,
            'https_controls': [dict(outcome, route=job[0]) for job, outcome in zip(control_jobs, controls)],
            'system_web': checks[:len(system_jobs)], 'geohide_web': checks[len(system_jobs):],
            'max_ips_per_page': MAX_IPS_PER_PAGE}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--json', type=Path, help='Путь к новому файлу отчёта. По умолчанию в домашней папке.')
    routes = parser.add_mutually_exclusive_group()
    routes.add_argument('--interface', help='Имя Ethernet или Wi-Fi, если автоматическое определение не сработало.')
    routes.add_argument('--system-only', action='store_true', help='Проверить только системный маршрут.')
    parser.add_argument('--timeout', type=int, default=5, help='Таймаут одного запроса в секундах.')
    args = parser.parse_args()
    if not 1 <= args.timeout <= 20:
        parser.error('--timeout должен быть от 1 до 20 секунд.')
    output = args.json or Path.home() / f'geohide-report-{datetime.now():%Y%m%d-%H%M%S}.json'
    output = output.expanduser()
    if output.exists():
        parser.error(f'Файл уже существует: {output}. Укажите новый путь.')
    interface = interface_error = None
    if not args.system_only:
        try:
            interface, _ = pick_interface(args.interface)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            interface_error = str(error) if isinstance(error, ValueError) else type(error).__name__
            print(f'Прямой маршрут недоступен: {interface_error}. Проверяю обычный маршрут.')
    print(f'Проверяю DNS и публичные страницы Spotify. Прямой интерфейс: {interface or "не определён"}.', flush=True)
    report = collect_report(interface, args.timeout)
    if interface_error:
        report['direct_interface_error'] = interface_error
    try:
        with output.open('x', encoding='utf-8') as file:
            json.dump(report, file, ensure_ascii=False, indent=2)
            file.write('\n')
    except OSError as error:
        parser.exit(1, f'Не удалось сохранить отчёт: {error}\n')
    summarize(report)
    print(f'\nПришлите файл: {output.resolve()}')


if __name__ == '__main__':
    main()
