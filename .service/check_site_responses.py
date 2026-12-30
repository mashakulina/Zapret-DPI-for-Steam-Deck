#!/usr/bin/env python3
"""Compare HTTP responses on the system route and a physical IPv4 interface."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import ipaddress
import json
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import urlsplit


DEFAULT_SITES = (
    'https://open.spotify.com/',
    'https://rutor.info/',
    'https://rutor.is/',
    'https://console.anthropic.com/',
    'https://platform.claude.com/login',
    'https://listen.tidal.com/',
    'https://link.tidal.com/',
)
REDIRECTS = {301, 302, 303, 307, 308}
TEST_IP = '192.0.2.1'


def parse_url(value):
    p = urlsplit(value if '://' in value else 'https://' + value)
    if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password:
        raise ValueError('Укажите HTTP(S)-адрес без логина и пароля.')
    default_port = 443 if p.scheme == 'https' else 80
    if p.port not in (None, default_port):
        raise ValueError('Поддерживаются обычные порты HTTP и HTTPS.')
    hostname = p.hostname.encode('idna').decode('ascii')
    if not re.fullmatch(r'[a-z0-9][a-z0-9.-]*', hostname):
        raise ValueError('Некорректное имя сайта.')
    return p._replace(netloc=hostname, path=p.path or '/', fragment='')


def read_pins(values):
    pins = {}
    for value in values:
        host, sep, ip = value.partition('=')
        p = parse_url(host)
        if not sep or p.path != '/' or p.query:
            raise ValueError('--pin принимает значение ДОМЕН=IPv4.')
        address = ipaddress.IPv4Address(ip)
        if not address.is_global or address.is_multicast:
            raise ValueError('--pin принимает публичные IPv4.')
        pins[p.hostname] = str(address)
    return pins


def ip_json(*args):
    result = subprocess.run(['ip', '-j', '-4', *args], check=True, capture_output=True, timeout=4)
    return json.loads(result.stdout)


def pick_interface(requested):
    addresses = {
        row['ifname']: {item['local'] for item in row['addr_info'] if item['scope'] == 'global'}
        for row in ip_json('address', 'show', 'up')
    }
    if requested:
        if not addresses.get(requested):
            raise ValueError(f'На активном интерфейсе {requested} нет IPv4.')
        return requested, addresses[requested]
    physical = {name for name, ips in addresses.items()
                if ips and (Path('/sys/class/net') / name / 'device').exists()}
    routes = sorted(ip_json('route', 'show', 'default'), key=lambda route: route.get('metric', 0))
    for route in routes:
        if route.get('dev') in physical:
            name = route['dev']
            return name, addresses[name]
    if len(physical) == 1:
        name, = physical
        return name, addresses[name]
    raise ValueError('Интерфейс Ethernet/Wi-Fi не определён. Посмотрите ip -br -4 addr и укажите --interface ИМЯ.')


def head(url, timeout, interface=None, pin=None):
    p = parse_url(url)
    command = [
        'curl', '-q', '--noproxy', '*', '-4', '--head', '--silent', '--output', '/dev/null',
        '--proto', '=https,http', '--connect-timeout', str(min(timeout, 4)), '--max-time', str(timeout),
        '--write-out', '%{json}',
    ]
    if interface:
        command += ['--interface', interface]
    if pin:
        command += ['--resolve', f'{p.hostname}:{443 if p.scheme == "https" else 80}:{pin}']
    try:
        result = subprocess.run(command + [p.geturl()], capture_output=True, text=True, timeout=timeout + 2)
        try:
            reply = json.loads(result.stdout)
        except ValueError:
            reply = {}
        return {
            'url': p._replace(query='').geturl(),
            'status': reply.get('http_code', 0),
            'remote_ip': reply.get('remote_ip', ''),
            'local_ip': reply.get('local_ip', ''),
            'pin': pin,
            'tls_verified': p.scheme == 'https' and result.returncode == 0
                            and reply.get('ssl_verify_result') == 0,
            'curl_exit': result.returncode,
        }, reply.get('redirect_url')
    except subprocess.TimeoutExpired:
        return {'url': p._replace(query='').geturl(), 'status': 0, 'curl_exit': 28, 'pin': pin}, None


def compare_route(url, timeout, *, interface=None, addresses=(), pins=None):
    hops = []
    seen = set()
    controls = {}
    problem = None
    requested = parse_url(url).geturl()
    for _ in range(6):
        p = parse_url(url)
        if p.geturl() in seen:
            problem = 'Цикл перенаправлений'
            break
        seen.add(p.geturl())
        pin = (pins or {}).get(p.hostname) if interface else None
        hop, redirect = head(p.geturl(), timeout, interface, pin)
        hops.append(hop)
        if interface and hop['status']:
            if hop['local_ip'] not in addresses or (pin and hop['remote_ip'] != pin):
                problem = 'Не совпал исходный интерфейс или закреплённый IP'
                break
            key = p.hostname, p.scheme
            if key not in controls:
                # If a deliberately unroutable address answers for this hostname,
                # even a verified certificate may be coming from a proxy.
                probe, _ = head(p._replace(path='/', query='').geturl(), min(timeout, 3), interface, TEST_IP)
                controls[key] = probe
                if probe['status']:
                    problem = 'Ответил контрольный адрес TEST-NET. Прямой маршрут не подтверждён'
                    break
                if probe['curl_exit'] not in (7, 28):
                    problem = 'Не удалось однозначно проверить прямой маршрут'
                    break
        if hop['status'] not in REDIRECTS or not redirect:
            break
        try:
            url = parse_url(redirect).geturl()
        except (ValueError, UnicodeError):
            problem = 'Перенаправление ведёт на неподдерживаемый адрес'
            break
    else:
        problem = 'Достигнут предел перенаправлений'
    return {'site': parse_url(requested)._replace(query='').geturl(),
            'route': interface or 'system', 'requests': hops,
            'controls': list(controls.values()), 'problem': problem}


def usable_pins(check_result):
    hops = check_result['requests']
    if (check_result['problem'] or not 200 <= hops[-1]['status'] < 300
            or any(not hop.get('tls_verified') for hop in hops)):
        return set()
    return {(parse_url(hop['url']).hostname, hop['pin']) for hop in hops if hop['pin']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sites', nargs='*', help='Домены или URL. Без аргументов проверяет текущий список сервисов.')
    parser.add_argument('--interface', help='Физический интерфейс, например enp4s0f3u1u1 или wlan0.')
    parser.add_argument('--pin', action='append', default=[], metavar='ДОМЕН=IPv4',
                        help='Закрепить IP только для прямого маршрута. Можно указать несколько.')
    routes = parser.add_mutually_exclusive_group()
    routes.add_argument('--direct-only', action='store_true', help='Пропустить обычный системный маршрут.')
    routes.add_argument('--system-only', action='store_true', help='Проверить только системный маршрут.')
    parser.add_argument('--timeout', type=int, default=6, help='Таймаут одного запроса в секундах.')
    parser.add_argument('--json', type=Path, help='Сохранить отчёт без параметров URL.')
    parser.add_argument('--hosts-preview', type=Path,
                        help='Сохранить отдельным файлом явно заданные IP после двух успешных проверок.')
    args = parser.parse_args()
    if not shutil.which('curl'):
        parser.error('Для проверки нужен curl.')
    if not args.system_only and not shutil.which('ip'):
        parser.error('Для прямого маршрута нужен ip из iproute2.')
    if not 1 <= args.timeout <= 30:
        parser.error('--timeout должен быть от 1 до 30 секунд.')
    outputs = [path.resolve() for path in (args.json, args.hosts_preview) if path]
    if Path('/etc/hosts').resolve() in outputs or len(outputs) != len(set(outputs)):
        parser.error('Для отчёта и предпросмотра нужны отдельные файлы вне системного hosts.')
    if args.hosts_preview and not args.pin:
        parser.error('--hosts-preview требует хотя бы один --pin ДОМЕН=IPv4.')
    if args.system_only and (args.interface or args.pin):
        parser.error('--interface и --pin требуют прямого маршрута.')
    try:
        sites = [parse_url(site).geturl() for site in args.sites or DEFAULT_SITES]
        pins = read_pins(args.pin)
        interface, addresses = (None, ()) if args.system_only else pick_interface(args.interface)
    except (ValueError, UnicodeError, OSError, subprocess.SubprocessError) as error:
        parser.error(str(error))

    def check(url):
        checks = [] if args.direct_only else [compare_route(url, args.timeout)]
        if args.system_only:
            return checks, set()
        route = compare_route(url, args.timeout, interface=interface, addresses=addresses, pins=pins)
        checks.append(route)
        verified = set()
        if args.hosts_preview and usable_pins(route):
            repeat = compare_route(url, args.timeout, interface=interface, addresses=addresses, pins=pins)
            repeat['attempt'] = 2
            checks.append(repeat)
            verified = usable_pins(route) & usable_pins(repeat)
        return checks, verified

    if args.system_only:
        print('Системный маршрут. Только HTTP HEAD.', flush=True)
    else:
        print(f'Прямой маршрут: {interface} ({", ".join(sorted(addresses))}). Только HTTP HEAD.', flush=True)
    output = []
    preview = set()
    with ThreadPoolExecutor(max_workers=6) as pool:
        for checks, verified in pool.map(check, sites):
            output.extend(checks)
            preview.update(verified)
            print(f"\n{checks[0]['site']}")
            for check_result in checks:
                route = 'обычный' if check_result['route'] == 'system' else f'прямой через {interface}'
                if check_result.get('attempt') == 2:
                    route += ', повтор'
                hops = ' → '.join(
                    f"{hop['url']} (HTTP {hop['status']}, {hop['remote_ip']})" if hop['status'] else
                    f"{hop['url']} (нет HTTP, curl {hop['curl_exit']})"
                    for hop in check_result['requests']
                )
                print(f'  {route}: {hops}')
                if check_result['problem']:
                    print(f"    {check_result['problem']}")
    if args.json:
        args.json.write_text(json.dumps({'interface': interface, 'results': output},
                                        ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print(f'\nОтчёт: {args.json}')
    if args.hosts_preview:
        lines = ['# Кандидаты после двух успешных HTTPS-проверок через физический интерфейс.']
        lines.extend(f'{ip} {host}' for host, ip in sorted(preview))
        args.hosts_preview.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        print(f'Кандидаты для hosts: {args.hosts_preview} ({len(preview)} записей)')


if __name__ == '__main__':
    main()
