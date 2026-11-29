import hashlib
import re
from urllib.parse import unquote, urlsplit


LEGACY_RADIO = 'legacy-radio'


def digest(value):
    return hashlib.sha256(value).hexdigest()[:24]


def text(value):
    return ' '.join(str(value or '').split())[:160]


def source_name(name):
    return name.replace('\\', '/').rsplit('/', 1)[-1]


def m3u_source(name, content, playlist_text, *, remote=False):
    if remote:
        parts = urlsplit(name)
        key = 'm3u-url-' + digest(name.encode())
        stem = text(re.sub(r'\.m3u8?$', '', source_name(unquote(parts.path)), flags=re.I))
        host = parts.hostname or 'M3U'
        fallback = f'{host} · {stem}' if stem else host
    else:
        filename = source_name(name)
        key = 'm3u-file-' + digest(filename.encode() + b'\0' + hashlib.sha256(content).digest())
        fallback = text(re.sub(r'\.m3u8?$', '', filename, flags=re.I)) or 'Плейлист M3U'
    for line in playlist_text.splitlines():
        label, _, value = line.strip().partition(':')
        if label.upper() == '#PLAYLIST' and (title := text(value)):
            return key, title
    return key, fallback


def playlist_info(item):
    if key := item.get('playlist_id'):
        return key, item['playlist_title'], 'rss' if item.get('kind') == 'podcast' else 'm3u'
    if item.get('kind') == 'podcast':
        title = text(item.get('group')) or 'Ранее импортированные подкасты'
        return 'legacy-rss-' + digest(title.encode()), title, 'legacy'
    return LEGACY_RADIO, 'Ранее импортированные станции', 'legacy'


def partition(items):
    groups = {}
    for item in items:
        key, title, kind = playlist_info(item)
        if key not in groups:
            groups[key] = dict(id=key, title=title, kind=kind, items=[])
        groups[key]['items'].append(item)
    return groups


class Catalog:
    def __init__(self, dlna):
        self.dlna = dlna
        self.update_id = 1

    def snapshot(self):
        with self.dlna.stations_lock:
            items = self.dlna.stations.copy()
            version = self.update_id
        return items, partition(items.values()), version

    def _commit(self, items):
        current = self.dlna.stations
        if len(current) == len(items) and all(a == b for a, b in zip(current.items(), items.items())):
            return
        previous = current.copy()
        current.clear()
        current.update(items)
        try:
            self.dlna.save_stations()
        except OSError:
            current.clear()
            current.update(previous)
            raise
        self.update_id = (self.update_id + 1) % (2**32)

    def import_m3u(self, sources, replace_all=False):
        imported = {}
        for key, title, entries in sources:
            items = imported.setdefault(key, {})
            items.clear()
            for entry in entries:
                sid = 'station-' + digest(f'{key}\0{entry["url"]}'.encode())
                items[sid] = dict(entry, id=sid, playlist_id=key, playlist_title=title)
        imported = {key: items for key, items in imported.items() if items}
        if not imported:
            raise ValueError('В плейлистах не найдено ни одной станции')
        additions = {sid: item for group in imported.values() for sid, item in group.items()}
        with self.dlna.stations_lock:
            current = self.dlna.stations
            updated = {}
            pending = dict(imported)
            if not replace_all:
                for sid, item in current.items():
                    key = item.get('playlist_id')
                    if key in imported:
                        updated.update(pending.pop(key, {}))
                    else:
                        updated[sid] = item
            for items in pending.values():
                updated.update(items)
            added = len(additions) if replace_all else sum(sid not in current for sid in additions)
            self._commit(updated)
            return dict(found=len(additions), added=added, total=len(updated), playlists=len(imported))

    def import_rss(self, url, title, entries):
        key = 'playlist-rss-' + digest(url.encode())
        incoming = {}
        for entry in entries:
            sid = 'rss-' + digest(f'{url}\0{entry["audio"]}'.encode())
            incoming[sid] = dict(id=sid, kind='podcast', name=entry['title'], url=entry['audio'],
                                 mime=entry['mime'], logo='', group=title, playlist_id=key, playlist_title=title)
        with self.dlna.stations_lock:
            current = self.dlna.stations
            updated = {
                sid: dict(item, group=title, playlist_title=title) if item.get('playlist_id') == key else item
                for sid, item in current.items()
            }
            added = sum(sid not in current for sid in incoming)
            updated.update(incoming)
            self._commit(updated)
            return dict(found=len(incoming), added=added, total=len(updated))

    def delete(self, key, *, playlist=False):
        with self.dlna.stations_lock:
            current = self.dlna.stations
            if playlist:
                updated = {sid: item for sid, item in current.items() if playlist_info(item)[0] != key}
            elif key in current:
                updated = current.copy()
                del updated[key]
            else:
                return 0
            removed = len(current) - len(updated)
            if removed:
                self._commit(updated)
            return removed
