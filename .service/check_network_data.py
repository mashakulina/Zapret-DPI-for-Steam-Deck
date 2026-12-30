#!/usr/bin/env python3
"""Read-only DNS/hosts audit. No sudo, system changes, or automatic catalogue edits."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
from html.parser import HTMLParser
import ipaddress
import json
import re
from pathlib import Path
import shutil
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.dns_data import DNS_DOH, DNS_SERVERS, DNS_SOURCES, RETIRED_DNS
from core.network_probe import query_doh, query_dot, query_plain
from core.service_data import HOST_SOURCE_URLS, PROXY_DOMAINS, SERVICE_PROVENANCE, iter_host_mappings


FALLBACK_DOH = {
    'DNS-AI': HOST_SOURCE_URLS['dns-ai-live'],
    'БезМежаў': HOST_SOURCE_URLS['bezmezhau-live'],
}
FALLBACK_SECONDS = 180
FALLBACK_IPS_PER_SOURCE = 2
NORMAL_REDIRECTS = {301, 302, 303, 307, 308}


class VisibleText(HTMLParser):
    """Hidden HTML comments and script payloads must not revive withdrawn addresses."""
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ('script', 'style'):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def visible_text(html):
    parser = VisibleText()
    parser.feed(html)
    return ' '.join(parser.parts)


def source_confirms(configured, html):
    text = visible_text(html)
    addresses = set(re.findall(r'(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])', text))
    for token in configured.split():
        try:
            ipaddress.ip_address(token)
        except ValueError:
            if not re.search(r'(?<![\w.-])' + re.escape(token) + r'(?![\w.-])', text):
                return False
        else:
            if token not in addresses:
                return False
    return True


def good_reply(probe):
    return bool(probe.get('ok') and probe['result']['rcode'] == 0 and probe['result']['addresses'])


def parse_hosts(text):
    result = {}
    for line in text.splitlines():
        fields = line.split('#', 1)[0].split()
        if len(fields) < 2:
            continue
        try:
            address = ipaddress.ip_address(fields[0])
        except ValueError:
            continue
        if not address.is_global:
            continue
        for domain in fields[1:]:
            result.setdefault(domain.lower().rstrip('.'), set()).add(str(address))
    return result


def fetch_text(url, timeout):
    request = urllib.request.Request(url, headers={'User-Agent': 'Zapret-network-data-audit/1.0'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(2_000_001)
        encoding = response.headers.get_content_charset() or 'utf-8'
    if len(data) > 2_000_000:
        raise ValueError('Source exceeds size limit')
    if data.startswith(b'\x1f\x8b'):
        data = gzip.decompress(data)
    return data.decode(encoding)


def safe_call(callback):
    try:
        return {'ok': True, 'result': callback()}
    except Exception as error:
        return {'ok': False, 'error': f'{type(error).__name__}: {error}'}


def dns_code(probe):
    return probe['result']['rcode'] if probe and probe['ok'] else None


def host_dns_endpoint(provider):
    if provider in ('verified-ip', 'user-supplied'):
        return HOST_SOURCE_URLS['public-dns']
    source = f'{provider}-live' if provider in ('geohide', 'malw') else provider
    return HOST_SOURCE_URLS[source]


def compare_host(domain, address, provider, snapshots, live, public=None, corroboration=None):
    """A CDN difference is a review item; transport failure is never proof of stale data."""
    row = {'domain': domain, 'address': address, 'provider': provider, 'live': live}
    if public is not None:
        row['public_dns'] = public
    if corroboration is not None:
        row['public_dns_corroboration'] = corroboration
    if provider in ('geohide', 'malw'):
        snapshot = snapshots.get(provider)
        if snapshot is None:
            row['status'] = 'inconclusive'
            row['reason'] = 'Operator source unavailable'
            return row
        published = snapshot.get(domain, set())
        row['published_addresses'] = sorted(published)
        if address not in published:
            row['status'] = 'changed'
            row['reason'] = 'Stored mapping is no longer published by the operator'
            return row
    if dns_code(public) == 3:
        corroborated = dns_code(corroboration) == 3
        row['status'] = 'changed' if corroborated else 'review'
        row['reason'] = ('NXDOMAIN from Google and Cloudflare' if corroborated else
                         'Public NXDOMAIN was not corroborated; verify the hostname')
        return row
    if public is not None and dns_code(public) != 0:
        row['status'] = 'inconclusive'
        row['reason'] = 'Independent public DNS did not return a usable response'
        return row
    if provider.endswith('-live') and public is not None and not good_reply(public):
        row['status'] = 'review'
        row['reason'] = 'Public DNS has no IPv4 answer; a proxy answer alone does not confirm the hostname'
        return row
    if not live['ok']:
        row['status'] = 'inconclusive'
    elif live['result']['rcode'] != 0:
        row['status'] = 'review'
        row['reason'] = 'Resolver returned a DNS error; verify service support'
    elif address not in live['result']['addresses']:
        row['status'] = 'review'
        row['reason'] = 'Live DNS differs; CDN geography or operator routing may have changed'
    else:
        row['status'] = 'confirmed'
    return row


def https_head(domain, address, timeout, *, interface=None, control=False):
    ip = ipaddress.IPv4Address(address)
    allowed_ip = address == '192.0.2.1' if control else ip.is_global and not ip.is_multicast
    if not allowed_ip or not re.fullmatch(r'[a-z0-9.-]+', domain):
        raise ValueError('Expected a catalogue hostname and a public IPv4 address')
    interface_args = ['--interface', interface] if interface else []
    result = subprocess.run(
        ['curl', '-q', '--noproxy', '*', '--proto', '=https', '--head', '--max-time', str(timeout),
         '--silent', '--output', '/dev/null', *interface_args, '--resolve', f'{domain}:443:{address}',
         '--write-out', '%{http_code} %{ssl_verify_result} %{remote_ip}', f'https://{domain}/'],
        capture_output=True, text=True, timeout=timeout + 2,
    )
    fields = result.stdout.split()
    status = int(fields[0]) if fields else 0
    return {'http_status': status, 'curl_exit': result.returncode,
            'confirmed': result.returncode == 0 and 100 <= status <= 599 and fields[1:] == ['0', address]}


def needs_fallback(row):
    return ('https' in row and dns_code(row.get('public_dns')) != 3
            and (row['status'] == 'changed' or not row['https'].get('result', {}).get('confirmed')))


def fallback_candidates(domain, current_address, *, timeout, interface=None, deadline=None):
    """Return only alternate public IPv4 addresses with two successful hostname-specific probes."""
    def time_left():
        return deadline is None or time.monotonic() < deadline

    if not time_left():
        return None

    ips = {}
    for source, endpoint in FALLBACK_DOH.items():
        if not time_left():
            return []
        reply = safe_call(lambda: query_doh(endpoint, domain, timeout=timeout))
        if not good_reply(reply):
            continue
        usable = []
        for value in dict.fromkeys(reply['result']['addresses']):
            try:
                address = ipaddress.IPv4Address(value)
            except ValueError:
                continue
            if address.is_global and not address.is_multicast and str(address) != current_address:
                usable.append(str(address))
        for address in usable[:FALLBACK_IPS_PER_SOURCE]:
            ips.setdefault(address, []).append(source)

    confirmed = []
    for address, sources in ips.items():
        statuses = []
        for _ in range(2):
            if not time_left():
                break
            probe = safe_call(lambda: https_head(domain, address, timeout, interface=interface))
            result = probe.get('result', {})
            status = result.get('http_status', 0)
            if not result.get('confirmed') or not (200 <= status < 300 or status in NORMAL_REDIRECTS):
                break
            statuses.append(status)
        if len(statuses) == 2:
            confirmed.append({'domain': domain, 'address': address, 'sources': sources, 'http_statuses': statuses})

    if not confirmed or not time_left():
        return []
    # A network can intercept only selected hostnames. Check this hostname too.
    control = safe_call(lambda: https_head(domain, '192.0.2.1', timeout, interface=interface, control=True))
    result = control.get('result', {})
    if result.get('http_status') != 0 or result.get('curl_exit') not in (7, 28):
        return []
    return confirmed


def audit_fallbacks(hosts, *, workers, timeout, interface, intercepted):
    configured = {}
    eligible = {}
    for row in hosts:
        domain = row['domain']
        if 'address' in row:
            configured.setdefault(domain, set()).add(row['address'])
        if needs_fallback(row):
            eligible.setdefault(domain, row)
    report = {'sources': FALLBACK_DOH, 'eligible_domains': len(eligible), 'checked_domains': 0, 'candidates': []}
    if intercepted:
        report['skipped'] = 'HTTPS control received an HTTP response'
        return report
    deadline = time.monotonic() + FALLBACK_SECONDS

    def check(row):
        return fallback_candidates(row['domain'], row['address'], timeout=min(timeout, 4),
                                   interface=interface, deadline=deadline)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for result in pool.map(check, eligible.values()):
            if result is not None:
                report['checked_domains'] += 1
                report['candidates'].extend(candidate for candidate in result
                                            if candidate['address'] not in configured[candidate['domain']])
    if time.monotonic() >= deadline:
        report['time_limit_reached'] = True
    return report


def audit(*, workers=4, timeout=8, check_https=False, https_interface=None):
    report = {'checked_at': datetime.now(timezone.utc).isoformat(), 'read_only': True,
              'limits': ['Network location affects results; DNS/HTTPS success does not prove account-region compatibility.',
                         'A CDN address difference requires review and never triggers automatic replacement.'],
              'sources': {}, 'dns': [], 'hosts': [], 'retired_dns': RETIRED_DNS}
    urls = dict(DNS_SOURCES)
    urls.update({key: value for key, value in HOST_SOURCE_URLS.items() if key in ('geohide', 'malw')})

    def fetch(item):
        key, url = item
        return key, safe_call(lambda: fetch_text(url, timeout))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        fetched = dict(pool.map(fetch, urls.items()))
    snapshots = {}
    for key, value in fetched.items():
        report['sources'][key] = {'url': urls[key], 'ok': value['ok']}
        if not value['ok']:
            report['sources'][key]['error'] = value['error']
        elif key in ('geohide', 'malw'):
            snapshots[key] = parse_hosts(value['result'])

    # Responses from TEST-NET addresses expose transparent interception. They cannot validate DNS IPs.
    controls = [safe_call(lambda ip=ip: query_plain(ip, timeout=min(timeout, 2)))
                for ip in ('192.0.2.1', '198.51.100.1')]
    intercepted = any(row['ok'] for row in controls)
    report['plain_dns_control'] = {'intercepted': intercepted, 'results': controls}
    if check_https:
        controls = {domain: safe_call(lambda: https_head(domain, '192.0.2.1', min(timeout, 4),
                                                         interface=https_interface, control=True))
                    for domain in ('chatgpt.com', 'open.spotify.com')}
        report['https_control'] = {
            'intercepted': any(probe.get('result', {}).get('http_status') for probe in controls.values()),
            'probes': controls,
        }

    def check_dns(name):
        value = DNS_SERVERS[name]
        row = {'name': name, 'configured': value, 'source': DNS_SOURCES[name]}
        source = fetched[name]
        row['source_status'] = ('confirmed' if source['ok'] and source_confirms(value, source['result'])
            else 'review' if source['ok'] else 'inconclusive')
        row['doh'] = safe_call(lambda: query_doh(DNS_DOH[name], 'example.com', timeout=timeout))
        if name == 'Comss DNS (DoT)':
            row['transport'] = 'DoT'
            row['dot'] = safe_call(lambda: query_dot(value, timeout=timeout))
        else:
            row['transport'] = 'UDP/TCP'
            row['plain'] = {ip: {
                'udp': safe_call(lambda ip=ip: query_plain(ip, timeout=min(timeout, 3))),
                'tcp': safe_call(lambda ip=ip: query_plain(ip, tcp=True, timeout=min(timeout, 3))),
            } for ip in value.split()}
            row['plain_status'] = ('confirmed' if all(
                good_reply(probe) for protocols in row['plain'].values() for probe in protocols.values())
                else 'inconclusive: a configured address or protocol did not return a usable DNS answer')
            if intercepted:
                row['plain_status'] = 'inconclusive: transparent interception detected'
        return row

    with ThreadPoolExecutor(max_workers=workers) as pool:
        report['dns'] = list(pool.map(check_dns, DNS_SOURCES))

    def check_host(item):
        domain, address = item
        provider = SERVICE_PROVENANCE[domain]
        if provider == 'local-block':
            return [{'domain': domain, 'address': address, 'provider': provider, 'status': 'confirmed',
                     'reason': 'Preserved intentional local block; never replace it with a resolved address',
                     'live': {'ok': True, 'result': {'rcode': 0, 'addresses': [address]}}}]
        endpoint = host_dns_endpoint(provider)
        live = safe_call(lambda: query_doh(endpoint, domain, timeout=timeout))
        public = live if endpoint == DNS_DOH['Google'] else safe_call(
            lambda: query_doh(DNS_DOH['Google'], domain, timeout=timeout))
        corroboration = safe_call(lambda: query_doh(DNS_DOH['Cloudflare'], domain, timeout=timeout)) \
            if dns_code(public) == 3 else None
        rows = []
        for _, address in iter_host_mappings({domain: address}):
            row = compare_host(domain, address, provider, snapshots, live, public, corroboration)
            if check_https:
                row['https'] = safe_call(lambda: https_head(domain, address, min(timeout, 5),
                                                           interface=https_interface))
            rows.append(row)
        return rows

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for count, rows in enumerate(pool.map(check_host, sorted(PROXY_DOMAINS.items())), start=1):
            report['hosts'].extend(rows)
            if count % 50 == 0:
                print(f"Checked {count}/{len(PROXY_DOMAINS)} domains", flush=True)
    report['summary'] = {status: sum(row['status'] == status for row in report['hosts'])
                         for status in ('confirmed', 'changed', 'review', 'inconclusive')}
    if check_https:
        probes = [row['https'] for row in report['hosts'] if 'https' in row]
        confirmed = sum(probe['ok'] and probe['result']['confirmed'] for probe in probes)
        intercepted = report['https_control']['intercepted']
        report['https_summary'] = {'confirmed': 0 if intercepted else confirmed,
                                   'unverified': len(probes) if intercepted else len(probes) - confirmed}
        report['fallback'] = audit_fallbacks(report['hosts'], workers=workers, timeout=timeout,
                                            interface=https_interface, intercepted=intercepted)
    return report


def markdown_summary(report):
    lines = ['# DNS and hosts audit', '', f"Checked: {report['checked_at']}", '',
             'This check never changes hosts, profiles, or catalogue files.', '',
             '| Hosts result | Count |', '| --- | ---: |']
    lines += [f'| {key} | {value} |' for key, value in report['summary'].items()]
    if 'https_summary' in report:
        https = report['https_summary']
        lines += ['', f"HTTPS through configured IPs: {https['confirmed']} confirmed, "
                       f"{https['unverified']} unverified from this runner. "
                       "HTTP errors can still confirm TLS; timeouts alone do not mark an IP as stale."]
        if report['https_control']['intercepted']:
            lines += ['', 'HTTPS checks are inconclusive: even the TEST-NET control received an HTTP response.']
    if report['plain_dns_control']['intercepted']:
        lines += ['', 'Plain DNS results are inconclusive: TEST-NET controls received DNS replies.']
    lines += ['', '| DNS | Source | DoH | DoT |', '| --- | --- | --- | --- |']
    for row in report['dns']:
        doh = row['doh']['ok'] and row['doh']['result']['rcode'] == 0
        dot = row.get('dot', {})
        lines.append(f"| {row['name']} | {row['source_status']} | {'OK' if doh else 'unavailable'} | "
                     f"{'OK' if dot.get('ok') else 'unavailable' if dot else '—'} |")
    lines += ['', '## Changes requiring review', '']
    for row in report['hosts']:
        if row['status'] in ('changed', 'review'):
            lines.append(f"- `{row['domain']}` (configured: `{row['address']}`, {row['status']}). "
                         f"{row.get('reason', '')}")
    if 'fallback' in report:
        fallback = report['fallback']
        lines += ['', '## Verified fallback addresses', '',
                  f"Sources: {', '.join(fallback['sources'])}. "
                  f"Checked {fallback['checked_domains']}/{fallback['eligible_domains']} eligible domains.",
                  'Verification requires two HTTPS responses (2xx or a redirect) on the same IP with valid TLS. '
                  'Account access and regional availability are outside this check.']
        if fallback.get('skipped'):
            lines += ['', f"Skipped: {fallback['skipped']}."]
        elif fallback.get('time_limit_reached'):
            lines += ['', 'The fallback time limit was reached; the results may be incomplete.']
        if fallback['candidates']:
            lines += ['', '| Domain | IP | Sources | HTTPS responses |', '| --- | --- | --- | --- |']
            for candidate in fallback['candidates']:
                statuses = ', '.join(map(str, candidate['http_statuses']))
                sources = ', '.join(candidate['sources'])
                lines.append(f"| `{candidate['domain']}` | `{candidate['address']}` | {sources} | {statuses} |")
        else:
            lines += ['', 'No fallback address was verified twice.']
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path('network-audit.json'))
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--timeout', type=float, default=8)
    parser.add_argument('--https', action='store_true',
                        help='Check configured hosts IPs and verify alternate IPs for unavailable mappings')
    parser.add_argument('--https-interface', help='Bind HTTPS checks to a local interface, for example Ethernet')
    args = parser.parse_args()
    if not 1 <= args.workers <= 8 or not 1 <= args.timeout <= 30:
        parser.error('workers must be 1..8; timeout must be 1..30 seconds')
    if args.https and not shutil.which('curl'):
        parser.error('--https requires curl')
    if args.https_interface and not args.https:
        parser.error('--https-interface requires --https')
    report = audit(workers=args.workers, timeout=args.timeout, check_https=args.https,
                   https_interface=args.https_interface)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    args.output.with_suffix('.md').write_text(markdown_summary(report))
    print(json.dumps(report['summary']))
    # Operator withdrawals and corroborated NXDOMAIN fail the job. CDN variations are advisory.
    if report['summary']['changed']:
        return 1
    dns_incomplete = any(row['source_status'] != 'confirmed' or not good_reply(row['doh'])
                         or ('dot' in row and not good_reply(row['dot']))
                         or row.get('plain_status', '').startswith('inconclusive') for row in report['dns'])
    if (report['summary']['inconclusive'] or dns_incomplete or report.get('https_control', {}).get('intercepted')
            or any(not r['ok'] for r in report['sources'].values())):
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
