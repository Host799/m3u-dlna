"""
Минимальный HLS-клиент: превращает HLS-плейлист в непрерывный поток байтов,
который можно отдать DLNA-устройству через HTTP.
"""
import re
import time
from urllib.parse import urljoin

import requests

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except ImportError:          # нужно только для зашифрованных (AES-128) станций
    Cipher = None

UA = {"User-Agent": "Mozilla/5.0"}
TIMEOUT = (5, 15)
ATTR_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


class HLSError(Exception):
    pass


def _attrs(s):
    return {k: v.strip('"') for k, v in ATTR_RE.findall(s)}


def parse_playlist(text, base):
    lines = [l.strip() for l in text.splitlines() if l.strip()]

    # Master-плейлист: список вариантов
    if any(l.startswith("#EXT-X-STREAM-INF") for l in lines):
        variants, bw = [], None
        for l in lines:
            if l.startswith("#EXT-X-STREAM-INF"):
                bw = int(_attrs(l.split(":", 1)[1]).get("BANDWIDTH") or 0)
            elif not l.startswith("#") and bw is not None:
                variants.append((bw, urljoin(base, l)))
                bw = None
        return {"master": True, "variants": variants}

    # Media-плейлист: сегменты
    pl = {"master": False, "segments": [], "target": 6.0,
          "endlist": False, "init": None}
    media_seq, key = 0, None
    for l in lines:
        if l.startswith("#EXT-X-TARGETDURATION:"):
            pl["target"] = float(l.split(":", 1)[1])
        elif l.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            media_seq = int(l.split(":", 1)[1])
        elif l.startswith("#EXT-X-KEY:"):
            a = _attrs(l.split(":", 1)[1])
            method = a.get("METHOD", "NONE")
            key = None if method == "NONE" else {
                "method": method,
                "uri": urljoin(base, a.get("URI", "")),
                "iv": a.get("IV"),
            }
        elif l.startswith("#EXT-X-MAP:"):
            pl["init"] = urljoin(base, _attrs(l.split(":", 1)[1]).get("URI", ""))
        elif l.startswith("#EXT-X-ENDLIST"):
            pl["endlist"] = True
        elif not l.startswith("#"):
            pl["segments"].append({
                "url": urljoin(base, l),
                "key": key,
                "seq": media_seq + len(pl["segments"]),
            })
    return pl


def sniff(data):
    """Определяет MIME-тип по первым байтам, чтобы выставить Content-Type."""
    if data[:1] == b"\x47":                                   # MPEG-TS
        return "video/mp2t"
    if data[:3] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg"
    if data[:2] in (b"\xff\xf1", b"\xff\xf9"):                # AAC ADTS
        return "audio/aac"
    if data[4:8] in (b"ftyp", b"styp", b"moof"):              # fMP4
        return "audio/mp4"
    return "application/octet-stream"


class HLSStream:
    def __init__(self, url):
        self.url = url
        self.session = requests.Session()
        self.session.headers.update(UA)
        self.keys = {}
        self.media_url = None
        self.target = 6.0
        self.last_seq = None
        self.init_sent = False
        self._head = b""
        self._rest = []
        self._endlist = False

    # ---- сетевые помощники -------------------------------------------------
    def _get(self, url):
        r = self.session.get(url, timeout=TIMEOUT)
        r.raise_for_status()
        return r

    def _key(self, info):
        if info["method"] != "AES-128":
            raise HLSError(f"шифрование {info['method']} не поддерживается")
        if info["uri"] not in self.keys:
            self.keys[info["uri"]] = self._get(info["uri"]).content
        return self.keys[info["uri"]]

    def _decrypt(self, data, seg):
        info = seg["key"]
        if not info:
            return data
        if Cipher is None:
            raise HLSError("для шифрованных станций установите: pip install cryptography")
        # Если IV не задан, используется номер сегмента (по спецификации HLS)
        iv = (bytes.fromhex(info["iv"][2:]) if info["iv"]
              else seg["seq"].to_bytes(16, "big"))
        dec = Cipher(algorithms.AES(self._key(info)), modes.CBC(iv)).decryptor()
        out = dec.update(data) + dec.finalize()
        pad = out[-1] if out else 0            # снимаем PKCS#7
        return out[:-pad] if 1 <= pad <= 16 else out

    def _segment(self, seg):
        return self._decrypt(self._get(seg["url"]).content, seg)

    # ---- плейлисты ----------------------------------------------------------
    def _resolve_media(self):
        """Идёт по master-плейлисту до media-плейлиста с сегментами."""
        url = self.url
        for _ in range(3):
            r = self._get(url)
            pl = parse_playlist(r.text, r.url)
            if not pl["master"]:
                self.media_url = r.url
                return pl
            if not pl["variants"]:
                raise HLSError("пустой master-плейлист")
            url = max(pl["variants"], key=lambda v: v[0])[1]
        raise HLSError("слишком глубокая вложенность плейлистов")

    def _refresh(self):
        r = self._get(self.media_url)
        self.media_url = r.url
        pl = parse_playlist(r.text, r.url)
        if pl["master"]:
            raise HLSError("плейлист стал master-плейлистом")
        self.target = pl["target"]
        return pl

    def _init_bytes(self, pl):
        """fMP4: init-сегмент (EXT-X-MAP) отправляем один раз, в начале."""
        if pl["init"] and not self.init_sent:
            self.init_sent = True
            return self._get(pl["init"]).content
        return b""

    # ---- публичное API -----------------------------------------------------
    def open(self):
        """Загружает первый сегмент до начала ответа, чтобы определить Content-Type."""
        pl = self._resolve_media()
        segs = pl["segments"]
        if not segs:
            raise HLSError("в плейлисте нет сегментов")
        self.target = pl["target"]
        self._endlist = pl["endlist"]

        if pl["endlist"]:                       # VOD: с начала
            start = 0
        else:                                   # live: около эфира (последние 3)
            start = max(0, len(segs) - 3)

        first = segs[start]
        self._head = self._init_bytes(pl) + self._segment(first)
        self.last_seq = first["seq"]
        self._rest = segs[start + 1:]
        return sniff(self._head)

    def chunks(self):
        """Генератор непрерывного потока. Завершается при клиенте/VOD-конце."""
        yield self._head
        pending, endlist, errors = self._rest, self._endlist, 0
        while True:
            for seg in pending:
                try:
                    data = self._segment(seg)
                except (requests.RequestException, HLSError) as e:
                    # Один битый сегмент не должен обрывать эфир: пропускаем его
                    print(f"[hls] сегмент {seg['seq']} пропущен: {e}")
                    self.last_seq = seg["seq"]
                    continue
                yield data
                self.last_seq = seg["seq"]
            if endlist:
                return
            if not pending:
                time.sleep(max(0.5, self.target / 2))
            try:
                pl = self._refresh()
                errors = 0
            except (requests.RequestException, HLSError):
                errors += 1
                if errors > 10:
                    raise
                pending = []
                time.sleep(1)
                continue
            endlist = pl["endlist"]
            pending = [s for s in pl["segments"] if s["seq"] > self.last_seq]
