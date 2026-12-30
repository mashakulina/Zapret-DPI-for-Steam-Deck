"""DNS catalogue audited 2026-12-30. Addresses and supported transport are distinct."""

DNS_SERVERS = {
    'Автоматический': '',
    'Cloudflare': '1.1.1.1 1.0.0.1',
    'Google': '8.8.8.8 8.8.4.4',
    'Dns.SB': '185.222.222.222 45.11.45.11',
    'Quad9': '9.9.9.9 149.112.112.112',
    'AdGuard': '94.140.14.14 94.140.15.15',
    'GeoHide DNS': '37.221.93.128 37.221.93.141',
    'Malw DNS': '179.254.166.171 164.5.224.81',
    'Comss DNS (DoT)': 'dns.comss.one',
}

DNS_SOURCES = {
    'Cloudflare': 'https://developers.cloudflare.com/1.1.1.1/ip-addresses/',
    'Google': 'https://developers.google.com/speed/public-dns/docs/using',
    'Dns.SB': 'https://dns.sb/',
    'Quad9': 'https://quad9.net/service/service-addresses-and-features/',
    'AdGuard': 'https://adguard-dns.io/en/public-dns.html',
    'GeoHide DNS': 'https://status.dns.geohide.ru/ru',
    'Malw DNS': 'https://info.dns.malw.link/',
    'Comss DNS (DoT)': 'https://www.comss.ru/page.php?id=7315',
}

DNS_DOH = {
    'Cloudflare': 'https://cloudflare-dns.com/dns-query',
    'Google': 'https://dns.google/dns-query',
    'Dns.SB': 'https://doh.dns.sb/dns-query',
    'Quad9': 'https://dns.quad9.net/dns-query',
    'AdGuard': 'https://dns.adguard-dns.com/dns-query',
    'GeoHide DNS': 'https://eu.geohide.ru/dns-query',
    'Malw DNS': 'https://dns.malw.link/dns-query',
    'Comss DNS (DoT)': 'https://dns.comss.one/dns-query',
}

# Kept for audit and migration; these are not selectable plain-DNS presets.
RETIRED_DNS = {
    'Mafioznik': {'addresses': '103.27.157.38 103.27.157.100',
                 'reason': 'Provider hostname does not resolve; no current verified source.'},
    'Comss plain DNS': {'addresses': '83.220.169.155 212.109.195.93',
                        'reason': 'Provider withdrew plain DNS on 2026-11-09; use DoT.'},
    'Xbox DNS': {'addresses': '111.88.96.54 111.88.96.55',
                 'reason': 'Official site reports service temporarily unavailable.'},
}
