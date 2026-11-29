import threading
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import Flask

import podcasts

RSS = b'''<?xml version="1.0"?>
<rss version="2.0"><channel><title>Test feed</title>
<item><title>Old</title><pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate>
<enclosure url="/older.mp3" type="audio/mpeg" length="123"/></item>
<item><title>Newer</title><pubDate>Tue, 02 Jan 2024 00:00:00 GMT</pubDate>
<enclosure url="https://media.example/new.m4a" type="audio/mp4" length="123"/></item>
<item><title>Video</title><enclosure url="https://media.example/video.mkv" type="video/x-matroska" length="123"/></item>
</channel></rss>'''
URL = 'https://feed.example/rss.xml'


class PodcastsTest(unittest.TestCase):
    def setUp(self):
        @contextmanager
        def fetch(_url):
            yield RSS, URL

        self.dlna = SimpleNamespace(stations={}, stations_lock=threading.Lock(), save_stations=Mock())
        app = Flask(__name__)
        app.register_blueprint(podcasts.create_blueprint(self.dlna))
        self.client = app.test_client()
        cache = patch.object(podcasts, '_cache', podcasts.OrderedDict())
        fetch_mock = patch.object(podcasts, 'fetch_feed', fetch)
        cache.start()
        fetch_mock.start()
        self.addCleanup(cache.stop)
        self.addCleanup(fetch_mock.stop)

    def test_preview_m3u_and_import(self):
        query = dict(url=URL, limit=1, sort='desc')
        preview = self.client.get('/api/entries', query_string=query).json
        self.assertEqual(preview['total'], 2)
        self.assertEqual(preview['entries'][0]['title'], 'Newer')
        m3u = self.client.get('/playlist.m3u', query_string=query).get_data(as_text=True)
        self.assertEqual(m3u, '#EXTM3U\n#EXTINF:0,Newer\nhttps://media.example/new.m4a\n')
        first = self.client.post('/api/rss/import', json=query)
        self.assertEqual(first.json, {'added': 1, 'found': 1, 'total': 1})
        self.assertEqual(self.client.post('/api/rss/import', json=query).json['added'], 0)
        self.assertEqual(next(iter(self.dlna.stations.values()))['mime'], 'audio/mp4')

    def test_relative_audio_and_oldest_first(self):
        response = self.client.get('/api/entries', query_string=dict(url=URL, sort='asc', limit=1))
        self.assertEqual(response.json['entries'][0]['audio'], 'https://feed.example/older.mp3')

    def test_invalid_limit_and_failed_save(self):
        res = self.client.get('/playlist.m3u', query_string=dict(url=URL, limit='bad'))
        self.assertEqual(res.status_code, 400)
        self.dlna.save_stations.side_effect = OSError('read only')
        res = self.client.post('/api/rss/import', json={'url': URL})
        self.assertEqual(res.status_code, 500)
        self.assertFalse(self.dlna.stations)

    def test_local_addresses_not_allowed(self):
        with self.assertRaises(ValueError):
            podcasts.public_connection(podcasts.http_url('http://127.0.0.1/feed.xml'))
