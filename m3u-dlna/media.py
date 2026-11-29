import re
import threading
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape, quoteattr

import requests
from flask import Flask, abort, jsonify, render_template, request

import discovery
import dlna
from catalog import Catalog, m3u_source, playlist_info
from podcasts import audio_mime, audio_response, create_blueprint

MAX_IMPORT_BYTES = 16 * 1024 * 1024
XML_INVALID = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')
EXTINF = re.compile(r'#EXTINF:\s*-?\d*(?:\.\d+)?(.*?),(.*)$')
M3U_ATTR = re.compile(r'([\w-]+)="([^"]*)"')

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = MAX_IMPORT_BYTES
catalog = Catalog(dlna)
app.register_blueprint(dlna.bp)
app.register_blueprint(create_blueprint(dlna, catalog))


@app.get('/')
def index():
    return render_template('media.html')


@app.get('/stream/<sid>')
def stream(sid):
    item = get_station(sid)
    if item is None:
        abort(404)
    if item.get('kind') == 'podcast':
        return audio_response(item)
    return dlna.stream_radio(item)


def get_station(sid):
    with dlna.stations_lock:
        return dlna.stations.get(sid)


def stream_url(sid):
    return f'{dlna.BASE_URL}/stream/{sid}'


def read_playlist_text(raw):
    try:
        return raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return raw.decode('cp1251', errors='ignore')


def parse_m3u(text):
    items = []
    name, attrs = '', {}
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith('#EXTINF'):
            info = EXTINF.match(line)
            name = info[2].strip() if info else ''
            attrs = dict(M3U_ATTR.findall(info[1])) if info else {}
        elif not line.startswith('#') and '://' in line:
            items.append(dict(url=line, name=name or line, logo=attrs.get('tvg-logo', ''),
                              group=attrs.get('group-title', '')))
            name, attrs = '', {}
    return items


def download_m3u(url):
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        raise ValueError('Для плейлиста нужна ссылка HTTP(S)')
    raw = bytearray()
    with requests.get(url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=(5, 15), stream=True) as remote:
        remote.raise_for_status()
        for chunk in remote.iter_content(65536):
            if len(raw) + len(chunk) > MAX_IMPORT_BYTES:
                raise ValueError('Плейлист больше 16 МиБ')
            raw.extend(chunk)
    return bytes(raw)


@app.post('/api/upload')
def api_upload():
    raw_sources = [(file.filename, file.read(), False) for file in request.files.getlist('file') if file.filename]
    url = (request.form.get('url') or '').strip()
    if not raw_sources and not url:
        return jsonify(error='Выберите файлы или укажите ссылку'), 400
    try:
        if url:
            raw_sources.append((url, download_m3u(url), True))
        sources = []
        for name, raw, remote in raw_sources:
            text = read_playlist_text(raw)
            sources.append((*m3u_source(name, raw, text, remote=remote), parse_m3u(text)))
        result = catalog.import_m3u(sources, replace_all=request.form.get('replace') == '1')
    except requests.RequestException:
        return jsonify(error='Не удалось загрузить плейлист по ссылке'), 400
    except ValueError as error:
        return jsonify(error=str(error)), 400
    except OSError:
        return jsonify(error='Не удалось сохранить каталог'), 500
    return jsonify(result)


@app.get('/api/stations')
def api_stations():
    with dlna.stations_lock:
        items = list(dlna.stations.values())
    return jsonify(items)


@app.get('/api/playlists')
def api_playlists():
    _, groups, _ = catalog.snapshot()
    return jsonify(list(groups.values()))


def delete_from_catalog(key, *, playlist=False):
    try:
        removed = catalog.delete(key, playlist=playlist)
    except OSError:
        return jsonify(error='Не удалось сохранить каталог'), 500
    if not removed:
        return jsonify(error='Плейлист не найден' if playlist else 'Запись не найдена'), 404
    return jsonify(ok=True, removed=removed)


@app.delete('/api/stations/<sid>')
def api_delete_station(sid):
    return delete_from_catalog(sid)


@app.delete('/api/playlists/<pid>')
def api_delete_playlist(pid):
    return delete_from_catalog(pid, playlist=True)


def find_devices():
    devices, diagnostics = discovery.discover(preferred=dlna.LOCAL_IP)
    print(f"[DLNA] интерфейсы: {diagnostics['interfaces']}; запросов: {diagnostics['sent']}; "
          f"ответов: {diagnostics['responses']}; устройств: {diagnostics['devices']}")
    for error in diagnostics['errors']:
        print(f'[DLNA] {error}')
    return devices, diagnostics


@app.get('/api/renderers')
def api_renderers():
    devices, _ = find_devices()
    return jsonify(devices)


@app.get('/api/ssdp/diagnostics')
def api_ssdp_diagnostics():
    devices, diagnostics = find_devices()
    return jsonify(dict(diagnostics, devices=devices))


def command_payload():
    data = request.get_json(force=True, silent=True)
    return data if isinstance(data, dict) else {}


@app.post('/api/play')
def api_play():
    data = command_payload()
    sid = data.get('station_id')
    item = get_station(sid) if isinstance(sid, str) else None
    if item is None:
        return jsonify(error='Запись не найдена'), 404
    control = data.get('control_url')
    if not isinstance(control, str) or not control:
        return jsonify(error='Устройство не выбрано'), 400
    try:
        dlna.soap_call(control, dlna.AVT, 'SetAVTransportURI', {
            'InstanceID': 0,
            'CurrentURI': stream_url(item['id']),
            'CurrentURIMetaData': dlna.didl_document(didl_item(item)),
        })
        dlna.soap_call(control, dlna.AVT, 'Play', {'InstanceID': 0, 'Speed': 1})
    except requests.RequestException as error:
        return jsonify(error=f'Ошибка управления устройством: {error}'), 502
    return jsonify(ok=True)


@app.post('/api/stop')
def api_stop():
    control = command_payload().get('control_url')
    if not isinstance(control, str) or not control:
        return jsonify(error='Устройство не выбрано'), 400
    try:
        dlna.soap_call(control, dlna.AVT, 'Stop', {'InstanceID': 0})
    except requests.RequestException as error:
        return jsonify(error=f'Ошибка управления устройством: {error}'), 502
    return jsonify(ok=True)


def xml_text(value):
    return escape(XML_INVALID.sub('', str(value)))


def didl_item(item):
    sid = item['id']
    parent, _, _ = playlist_info(item)
    podcast = item.get('kind') == 'podcast'
    mime = audio_mime(item.get('mime'), item['url']) if podcast else 'audio/mpeg'
    media_class = 'object.item.audioItem' if podcast else 'object.item.audioItem.audioBroadcast'
    art = f'<upnp:albumArtURI>{xml_text(item["logo"])}</upnp:albumArtURI>' if item.get('logo') else ''
    return (
        f'<item id={quoteattr(sid)} parentID={quoteattr(parent)} restricted="1">'
        f'<dc:title>{xml_text(item["name"])}</dc:title><upnp:class>{media_class}</upnp:class>'
        f'{art}<res protocolInfo="http-get:*:{mime}:*">{xml_text(stream_url(sid))}</res></item>'
    )


def didl_container(node):
    root = node['id'] == '0'
    parent = '-1' if root else '0'
    count = node['count'] if root else len(node['items'])
    return (
        f'<container id={quoteattr(node["id"])} parentID="{parent}" restricted="1" childCount="{count}">'
        f'<dc:title>{xml_text(node["title"])}</dc:title>'
        '<upnp:class>object.container</upnp:class></container>'
    )


def upnp_fault(code, message):
    return dlna.xml_response(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
        '<s:Body><s:Fault><faultcode>s:Client</faultcode><faultstring>UPnPError</faultstring>'
        '<detail><UPnPError xmlns="urn:schemas-upnp-org:control-1-0">'
        f'<errorCode>{code}</errorCode><errorDescription>{xml_text(message)}</errorDescription>'
        '</UPnPError></detail></s:Fault></s:Body></s:Envelope>', status=500,
    )


@app.post('/dlna/cds/control')
def dlna_cds_control():
    action = dlna.soap_action()
    if action == 'GetSystemUpdateID':
        with dlna.stations_lock:
            version = catalog.update_id
        return dlna.soap_response(action, dlna.CDS, f'<Id>{version}</Id>')
    if action == 'GetSearchCapabilities':
        return dlna.soap_response(action, dlna.CDS, '<SearchCaps></SearchCaps>')
    if action == 'GetSortCapabilities':
        return dlna.soap_response(action, dlna.CDS, '<SortCaps></SortCaps>')
    if action != 'Browse':
        return upnp_fault(401, 'Invalid Action')
    try:
        root = ET.fromstring(request.data)
        oid = root.findtext('.//{*}ObjectID', '0')
        flag = root.findtext('.//{*}BrowseFlag', 'BrowseDirectChildren')
        first = int(root.findtext('.//{*}StartingIndex', '0'))
        count = int(root.findtext('.//{*}RequestedCount', '0'))
        if flag not in ('BrowseMetadata', 'BrowseDirectChildren') or not (0 <= first < 2**32 and 0 <= count < 2**32):
            raise ValueError
    except (ValueError, ET.ParseError):
        return upnp_fault(402, 'Invalid Args')

    items, groups, version = catalog.snapshot()
    if oid == '0':
        node = dict(id='0', title=dlna.SERVER_NAME, count=len(groups))
        children = list(groups.values())
    elif oid in groups:
        node = groups[oid]
        children = node['items']
    elif oid in items:
        node = items[oid]
        children = []
    else:
        return upnp_fault(701, 'No Such Object')

    if flag == 'BrowseMetadata':
        page, total = [node], 1
    else:
        page = children[first:first + count] if count else children[first:]
        total = len(children)
    body = dlna.didl_document(''.join(didl_item(entry) if 'url' in entry else didl_container(entry) for entry in page))
    return dlna.soap_response(action, dlna.CDS,
                             f'<Result>{escape(body)}</Result><NumberReturned>{len(page)}</NumberReturned>'
                             f'<TotalMatches>{total}</TotalMatches><UpdateID>{version}</UpdateID>')


def main():
    threading.Thread(target=dlna.ssdp_server, name='ssdp', daemon=True).start()
    app.run(host='0.0.0.0', port=dlna.HTTP_PORT, threaded=True, use_reloader=False)


if __name__ == '__main__':
    main()
