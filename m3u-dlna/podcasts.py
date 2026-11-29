import http.client
import ipaddress
import os
import re
import socket
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

import feedparser
from flask import Blueprint, Response, abort, jsonify, request

from catalog import Catalog

MAX_FEED_BYTES = 8 * 1024 * 1024
MAX_EPISODES = 500
CACHE_TTL = max(0, int(os.getenv('CACHE_TTL', '900')))
CACHE_LIMIT = 24
_cache = OrderedDict()
_cache_lock = threading.Lock()
NETWORK_ERRORS = (OSError, ValueError, http.client.HTTPException)
MIME_BY_SUFFIX = {
    'mp3': 'audio/mpeg', 'm4a': 'audio/mp4', 'mp4': 'audio/mp4',
    'aac': 'audio/aac', 'ogg': 'audio/ogg', 'opus': 'audio/ogg',
    'wav': 'audio/wav', 'flac': 'audio/flac', 'webm': 'audio/webm',
}


def http_url(value):
    if not isinstance(value, str) or not value or len(value) > 4096:
        raise ValueError('Некорректный URL')
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c == '\\' for c in value):
        raise ValueError('Некорректный URL')
    parts = urlsplit(value)
    if (parts.scheme not in ('http', 'https') or not parts.hostname
            or parts.username is not None or '%' in parts.hostname
            or parts.port not in (None, 80 if parts.scheme == 'http' else 443)):
        raise ValueError('Нужен HTTP(S)-адрес со стандартным портом')
    return parts


def public_connection(parts):
    host = parts.hostname.encode('idna').decode('ascii')
    secure = parts.scheme == 'https'
    port = 443 if secure else 80
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips = [ipaddress.ip_address(result[4][0]) for result in addresses]
    if not ips or any(not ip.is_global or ip.is_multicast or getattr(ip, 'ipv4_mapped', None) is not None for ip in ips):
        raise ValueError('Доступны только публичные адреса')
    cls = http.client.HTTPSConnection if secure else http.client.HTTPConnection
    conn = cls(host, port=port, timeout=10)

    def connect(_address, timeout, source_address):
        last_error = None
        for ip in dict.fromkeys(ips):
            try:
                return socket.create_connection((str(ip), port), timeout, source_address)
            except OSError as exc:
                last_error = exc
        raise last_error or OSError('Не удалось подключиться')

    # IP закреплён за запросом; Host, SNI и проверка сертификата используют исходное имя.
    conn._create_connection = connect
    return conn


def open_public(url, method='GET', headers=None):
    for _ in range(6):
        parts = http_url(url)
        conn = public_connection(parts)
        target = parts.path or '/'
        if parts.query:
            target += '?' + parts.query
        try:
            conn.request(method, target, headers={
                'User-Agent': 'Media-DLNA/1.0', 'Accept-Encoding': 'identity', **(headers or {}),
            })
            response = conn.getresponse()
            if response.status not in (301, 302, 303, 307, 308):
                return conn, response, url
            location = response.getheader('Location')
            response.close()
            if not location:
                raise ValueError('Перенаправление без адреса')
            url = urljoin(url, location)
        except BaseException:
            conn.close()
            raise
        conn.close()
    raise ValueError('Слишком много перенаправлений')


@contextmanager
def fetch_feed(url):
    conn, response, final_url = open_public(url)
    try:
        if response.status != 200:
            raise ValueError(f'Лента вернула HTTP {response.status}')
        if response.getheader('Content-Encoding', 'identity').lower() != 'identity':
            raise ValueError('Лента вернула неподдерживаемое сжатие')
        data = bytearray()
        deadline = time.monotonic() + 25
        while len(data) <= MAX_FEED_BYTES:
            if time.monotonic() > deadline:
                raise TimeoutError('Истекло время загрузки ленты')
            chunk = response.read1(min(65536, MAX_FEED_BYTES + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if len(data) > MAX_FEED_BYTES:
            raise ValueError('Лента больше 8 МиБ')
        yield bytes(data), final_url
    finally:
        response.close()
        conn.close()


def m3u_text(value):
    return ' '.join(''.join(c for c in str(value or '') if ord(c) >= 32 or c in '\r\n\t').split())[:512]


def audio_mime(mime, url):
    mime = str(mime or '').split(';', 1)[0].strip().lower()
    if re.fullmatch(r'audio/[a-z0-9.+-]+', mime):
        return mime
    suffix = urlsplit(url).path.rsplit('.', 1)[-1].lower()
    return MIME_BY_SUFFIX.get(suffix, 'audio/mpeg')


def episode_date(entry):
    for key in ('published_parsed', 'updated_parsed', 'created_parsed'):
        if entry.get(key):
            try:
                return datetime(*entry[key][:6], tzinfo=timezone.utc).isoformat()
            except (TypeError, ValueError, OverflowError):
                pass
    return ''


def duration(entry):
    try:
        parts = str(entry.get('itunes_duration', 0)).split(':')
        if len(parts) > 3:
            return 0
        seconds = 0.0
        for part in parts:
            seconds = seconds * 60 + float(part)
        return max(0, min(int(seconds), 7 * 86400))
    except (TypeError, ValueError, OverflowError):
        return 0


def extract_audio(entry, base_url):
    candidates = [*entry.get('enclosures', []), *entry.get('media_content', []),
                  *(link for link in entry.get('links', []) if link.get('rel') == 'enclosure')]
    for media in candidates:
        mime = str(media.get('type') or '').split(';', 1)[0].strip().lower()
        try:
            raw = media.get('href') or media.get('url')
            if not raw:
                continue
            url = urljoin(base_url, raw)
            path = http_url(url).path.lower()
        except (TypeError, ValueError):
            continue
        if mime.startswith('audio/') or (mime in ('', 'application/octet-stream', 'video/mp4', 'video/webm', 'application/ogg') and path.rsplit('.', 1)[-1] in MIME_BY_SUFFIX):
            return url, audio_mime(mime, url)
    return None


def read_feed(url, force=False):
    http_url(url)
    with _cache_lock:
        cached = _cache.get(url)
        if not force and cached and time.monotonic() - cached[0] < CACHE_TTL:
            _cache.move_to_end(url)
            return cached[1]
    with fetch_feed(url) as (data, final_url):
        feed = feedparser.parse(data, response_headers={'content-location': final_url})
    if not feed.version and not feed.entries:
        raise ValueError('Ответ не похож на RSS или Atom')
    episodes = {}
    for entry in feed.entries:
        audio = extract_audio(entry, final_url)
        if not audio or audio[0] in episodes:
            continue
        src, mime = audio
        episodes[src] = dict(audio=src, mime=mime, title=m3u_text(entry.get('title')) or 'Без названия',
                             date=episode_date(entry), duration=duration(entry))
        if len(episodes) == MAX_EPISODES:
            break
    result = dict(title=m3u_text(feed.feed.get('title')) or http_url(final_url).hostname,
                  entries=list(episodes.values()))
    if CACHE_TTL:
        with _cache_lock:
            _cache[url] = (time.monotonic(), result)
            _cache.move_to_end(url)
            while len(_cache) > CACHE_LIMIT:
                _cache.popitem(last=False)
    return result


def selection(args):
    url = str(args.get('url') or '').strip()
    http_url(url)
    limit = int(args.get('limit') or 0)
    order = args.get('sort', 'desc')
    if not 0 <= limit <= MAX_EPISODES or order not in ('asc', 'desc'):
        raise ValueError('Некорректная сортировка или лимит')
    return url, limit, order


def selected(feed, limit, order):
    dated = sorted((e for e in feed['entries'] if e['date']), key=lambda e: e['date'], reverse=order == 'desc')
    entries = dated + [e for e in feed['entries'] if not e['date']]
    return entries[:limit] if limit else entries


def audio_response(item):
    headers = {}
    byte_range = request.headers.get('Range', '')
    if byte_range and re.fullmatch(r'bytes=(?:[0-9]+-[0-9]*|-[0-9]+)', byte_range):
        headers['Range'] = byte_range
    try:
        conn, upstream, _ = open_public(item['url'], request.method, headers)
    except NETWORK_ERRORS:
        abort(502)

    def close():
        upstream.close()
        conn.close()

    status = upstream.status
    content_range = upstream.getheader('Content-Range')
    if status == 416:
        close()
        response = Response(status=416)
        if content_range:
            response.headers['Content-Range'] = content_range
        return response
    upstream_mime = upstream.getheader('Content-Type', '').split(';', 1)[0].strip().lower()
    encoding = upstream.getheader('Content-Encoding', 'identity').lower()
    if status not in (200, 206) or encoding != 'identity' or (upstream_mime and not (
            upstream_mime.startswith('audio/') or upstream_mime in ('application/octet-stream', 'application/ogg', 'video/mp4', 'video/webm'))):
        close()
        abort(502)

    def chunks():
        try:
            while chunk := upstream.read1(65536):
                yield chunk
        finally:
            close()

    response = Response(chunks() if request.method != 'HEAD' else (), status=status,
                        content_type=audio_mime(upstream_mime or item.get('mime'), item['url']))
    response.automatically_set_content_length = False
    response.headers['X-Content-Type-Options'] = 'nosniff'
    for key in ('Content-Length', 'Content-Range', 'Accept-Ranges'):
        value = upstream.getheader(key)
        if value:
            response.headers[key] = value
    response.call_on_close(close)
    if request.method == 'HEAD':
        close()
    return response


def create_blueprint(dlna, catalog=None):
    if catalog is None:
        catalog = Catalog(dlna)
    bp = Blueprint('podcasts', __name__)

    @bp.get('/health')
    def health():
        return jsonify(ok=True)

    @bp.get('/api/entries')
    @bp.get('/playlist.m3u')
    @bp.post('/api/rss/import')
    def rss():
        payload = request.get_json(silent=True) if request.method == 'POST' else request.args
        if payload is None or not hasattr(payload, 'get'):
            return jsonify(error='Ожидается JSON-объект'), 400
        try:
            url, limit, order = selection(payload)
        except (ValueError, TypeError, OverflowError):
            return jsonify(error='Проверьте URL RSS, сортировку и лимит (0–500)'), 400
        try:
            feed = read_feed(url, force=payload.get('force') == '1')
        except NETWORK_ERRORS as exc:
            return jsonify(error=f'Не удалось загрузить RSS: {exc}'), 502
        entries = selected(feed, limit, order)

        if request.path == '/api/entries':
            return jsonify(title=feed['title'], entries=entries, total=len(feed['entries']))
        if request.path == '/playlist.m3u':
            lines = ['#EXTM3U']
            for entry in entries:
                lines.extend((f'#EXTINF:{entry["duration"]},{entry["title"]}', entry['audio']))
            return Response('\n'.join(lines) + '\n', content_type='audio/x-mpegurl; charset=utf-8',
                            headers={'Content-Disposition': 'attachment; filename="podcasts.m3u"'})
        if not entries:
            return jsonify(error='В ленте нет аудиоэпизодов'), 400
        try:
            result = catalog.import_rss(url, feed['title'], entries)
        except OSError:
            return jsonify(error='Не удалось сохранить каталог'), 500
        return jsonify(result)

    return bp
