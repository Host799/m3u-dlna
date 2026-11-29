"""Поиск DLNA-рендереров через SSDP (M-SEARCH) по всем локальным интерфейсам."""
import os
import select
import socket
import time
from urllib.parse import urljoin
from xml.etree import ElementTree as ET

import requests

SSDP_ADDR = ('239.255.255.250', 1900)
RENDERER_ST = 'urn:schemas-upnp-org:device:MediaRenderer:1'
SEARCH_TARGETS = (RENDERER_ST, 'ssdp:all')
SEARCH_SECONDS = max(1.0, float(os.getenv('DLNA_SEARCH_SECONDS', '4')))
MAX_RESPONSES = 200
MAX_ERRORS = 12


def is_lan_ip(ip):
    parts = str(ip).split('.')
    if len(parts) != 4 or not all(part.isdigit() and len(part) <= 3 for part in parts):
        return False
    octets = [int(part) for part in parts]
    if any(octet > 255 for octet in octets):
        return False
    return octets[0] not in (0, 127) and not (octets[0] == 169 and octets[1] == 254)


def interfaces(preferred=None):
    """Все IPv4-адреса хоста, кроме loopback и link-local."""
    ips = {preferred} if preferred else set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_DGRAM):
            ips.add(info[4][0])
    except OSError:
        pass
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(('8.8.8.8', 80))
        ips.add(probe.getsockname()[0])
    except OSError:
        pass
    finally:
        probe.close()
    return sorted(ip for ip in ips if ip and is_lan_ip(ip))


def search_message(target, mx=2):
    return ('M-SEARCH * HTTP/1.1\r\n'
            'HOST: 239.255.255.250:1900\r\n'
            'MAN: "ssdp:discover"\r\n'
            f'MX: {mx}\r\n'
            f'ST: {target}\r\n\r\n').encode('ascii')


def parse_headers(text):
    headers = {}
    for line in text.split('\r\n')[1:]:
        name, separator, value = line.partition(':')
        if separator and name.strip():
            headers[name.strip().upper()] = value.strip()
    return headers


def collect(wait=None, preferred=None):
    """Шлёт M-SEARCH с каждого интерфейса и собирает ответы."""
    wait = SEARCH_SECONDS if wait is None else wait
    ips = interfaces(preferred)
    diagnostics = dict(interfaces=ips, sent=0, responses=0, errors=[], wait=wait)
    sockets = []
    for ip in ips:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
            sock.bind((ip, 0))
        except OSError as exc:
            diagnostics['errors'].append(f'{ip}: {exc}')
            sock.close()
            continue
        sock.setblocking(False)
        sockets.append(sock)

    responses = {}
    try:
        for sock in sockets:
            for target in SEARCH_TARGETS:
                try:
                    sock.sendto(search_message(target), SSDP_ADDR)
                    diagnostics['sent'] += 1
                except OSError as exc:
                    diagnostics['errors'].append(str(exc))
        deadline = time.monotonic() + wait
        while sockets and time.monotonic() < deadline and len(responses) < MAX_RESPONSES:
            ready, _, _ = select.select(sockets, [], [], 0.2)
            for sock in ready:
                try:
                    data, address = sock.recvfrom(65535)
                except OSError:
                    continue
                headers = parse_headers(data.decode('utf-8', 'replace'))
                location = headers.get('LOCATION')
                if not location:
                    continue
                key = f'{headers.get("USN", "")}|{location}'
                if key not in responses:
                    responses[key] = dict(headers, address=address[0])
    finally:
        for sock in sockets:
            sock.close()
    diagnostics['responses'] = len(responses)
    return list(responses.values()), diagnostics


def services_in(root):
    """AVTransport-сервисы корневого и вложенных устройств (без дублей по службам)."""
    for device in root.findall('.//{*}device'):
        name = (device.findtext('{*}friendlyName') or '').strip()
        for service in device.findall('{*}serviceList/{*}service'):
            service_type = service.findtext('{*}serviceType') or ''
            control = service.findtext('{*}controlURL') or ''
            if 'AVTransport' in service_type and control:
                yield name, control
                break


def describe(location, session, errors):
    try:
        response = session.get(location, timeout=4)
        response.raise_for_status()
        root = ET.fromstring(response.content)
    except (requests.RequestException, ET.ParseError, ValueError, OSError) as exc:
        if len(errors) < MAX_ERRORS:
            errors.append(f'{location}: {exc}')
        return []
    base = (root.findtext('{*}URLBase') or '').strip() or location
    return [dict(name=name or location, control_url=urljoin(base, control), location=location)
            for name, control in services_in(root)]


def discover(wait=None, preferred=None):
    responses, diagnostics = collect(wait, preferred)
    session = requests.Session()
    session.trust_env = False          # локальные адреса не должны идти через прокси из окружения
    devices, seen = [], set()
    for headers in responses:
        for device in describe(headers['LOCATION'], session, diagnostics['errors']):
            if device['control_url'] in seen:
                continue
            seen.add(device['control_url'])
            devices.append(device)
    diagnostics['devices'] = len(devices)
    diagnostics['errors'] = diagnostics['errors'][:MAX_ERRORS]
    return devices, diagnostics
