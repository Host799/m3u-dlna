import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

import media
import podcasts

RSS_URL = 'https://example.org/feed.xml'
AUDIO_URL = 'https://example.org/episode.m4a'
EPISODE = {'audio': AUDIO_URL, 'mime': 'audio/mp4', 'title': 'Episode & One', 'duration': 60, 'date': ''}


def m3u(payload, filename):
    return io.BytesIO(payload), filename


class MediaTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.file = Path(directory) / 'stations.json'
        self.enterContext(patch.object(media.dlna, 'STATE_FILE', str(self.file)))
        self.enterContext(patch.object(media.dlna, 'stations', {}))
        self.enterContext(patch.object(media.catalog, 'update_id', 1))
        self.client = media.app.test_client()

    def import_episode(self, url=RSS_URL):
        with patch.object(podcasts, 'read_feed', return_value={'title': 'Podcast', 'entries': [EPISODE]}):
            response = self.client.post('/api/rss/import', json={'url': url})
        self.assertEqual(response.status_code, 200)
        return response.json

    def browse(self, oid='0', flag='BrowseDirectChildren', first=0, count=0):
        body = (f'<Browse><ObjectID>{oid}</ObjectID><BrowseFlag>{flag}</BrowseFlag>'
                f'<StartingIndex>{first}</StartingIndex><RequestedCount>{count}</RequestedCount></Browse>')
        response = self.client.post('/dlna/cds/control', headers={
            'SOAPAction': f'"{media.dlna.CDS}#Browse"',
        }, data=body)
        self.assertEqual(response.status_code, 200)
        envelope = ET.fromstring(response.data)
        return envelope, ET.fromstring(envelope.findtext('.//{*}Result'))

    def test_health_and_home(self):
        self.assertEqual(self.client.get('/health').json, {'ok': True})
        page = self.client.get('/')
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        for fragment in ('id="rss"', 'id="m3u"', 'id="catalog"', '/api/playlists'):
            self.assertIn(fragment, html)
        device = self.client.get('/dlna/device.xml')
        self.assertEqual(device.status_code, 200)
        self.assertEqual(ET.fromstring(device.data).tag, '{urn:schemas-upnp-org:device-1-0}root')

    def test_files_and_rss_are_separate_and_persistent(self):
        shared = b'https://example.org/live.mp3\n'
        files = [m3u(b'#EXTM3U\n#EXTINF:-1,Radio\n' + shared + b'#EXTINF:-1,Second Station\nhttps://example.org/2.mp3\n', 'First.m3u'),
                 m3u(b'#EXTM3U\n#PLAYLIST:Second & Friends\n#EXTINF:-1,Another Name\n' + shared, 'Second.m3u8')]
        upload = self.client.post('/api/upload', data={'file': files})
        self.assertEqual(upload.status_code, 200)
        self.assertEqual(upload.json, {'added': 3, 'found': 3, 'playlists': 2, 'total': 3})
        self.assertEqual(self.import_episode()['added'], 1)
        self.assertEqual(self.import_episode()['added'], 0)
        playlists = self.client.get('/api/playlists').json
        self.assertEqual([p['title'] for p in playlists], ['First', 'Second & Friends', 'Podcast'])
        self.assertEqual([len(p['items']) for p in playlists], [2, 1, 1])
        a, b, podcast = playlists
        self.assertEqual(a['items'][0]['url'], b['items'][0]['url'])
        self.assertNotEqual(a['items'][0]['id'], b['items'][0]['id'])
        saved = json.loads(self.file.read_text(encoding='utf-8'))
        self.assertEqual(len(saved), 4)
        media.dlna.stations.clear()
        media.dlna.load_stations()
        self.assertEqual(self.client.get('/api/stations').json, saved)
        self.assertEqual(self.client.get('/api/playlists').json, playlists)

        root, listing = self.browse()
        self.assertEqual([node.attrib['id'] for node in listing.findall('{*}container')], [p['id'] for p in playlists])
        self.assertEqual(listing.findall('{*}item'), [])
        self.assertEqual(root.findtext('.//{*}TotalMatches'), '3')
        _, metadata = self.browse(flag='BrowseMetadata')
        self.assertEqual(metadata.find('{*}container').attrib['childCount'], '3')
        page, listing = self.browse(a['id'], first=1, count=1)
        self.assertEqual(page.findtext('.//{*}NumberReturned'), '1')
        self.assertEqual(page.findtext('.//{*}TotalMatches'), '2')
        self.assertEqual(listing.findtext('{*}item/{*}title'), 'Second Station')
        _, listing = self.browse(podcast['id'])
        episode = podcast['items'][0]
        item = listing.find('{*}item')
        self.assertEqual(item.attrib['parentID'], podcast['id'])
        self.assertEqual(item.findtext('{*}title'), 'Episode & One')
        resource = item.find('{*}res')
        self.assertEqual(resource.attrib['protocolInfo'], 'http-get:*:audio/mp4:*')
        self.assertTrue(resource.text.endswith('/stream/' + episode['id']))
        _, metadata = self.browse(episode['id'], flag='BrowseMetadata')
        self.assertEqual(metadata.find('{*}item').attrib['parentID'], podcast['id'])

        deleted = self.client.delete('/api/playlists/' + a['id'])
        self.assertEqual(deleted.json, {'ok': True, 'removed': 2})
        self.assertEqual(self.client.get('/api/playlists').json, [b, podcast])
        updated, _ = self.browse()
        self.assertGreater(int(updated.findtext('.//{*}UpdateID')), int(root.findtext('.//{*}UpdateID')))

    def test_url_refresh_and_equal_rss_titles(self):
        link = 'https://example.org/playlist.m3u?token=hidden'
        with patch.object(media, 'download_m3u', side_effect=[
            b'#EXTM3U\nhttps://example.org/live.mp3\n', b'#EXTM3U\nhttps://example.org/new.mp3\n',
        ]):
            self.assertEqual(self.client.post('/api/upload', data={'url': link}).status_code, 200)
            before = self.client.get('/api/playlists').json[0]
            self.assertEqual(self.client.post('/api/upload', data={'url': link}).status_code, 200)
        self.import_episode()
        self.import_episode('https://another.example.org/feed.xml')
        remote, a, b = self.client.get('/api/playlists').json
        self.assertEqual(before['id'], remote['id'])
        self.assertNotIn('hidden', remote['title'])
        self.assertEqual([item['url'] for item in remote['items']], ['https://example.org/new.mp3'])
        self.assertEqual(a['title'], b['title'])
        self.assertNotEqual(a['id'], b['id'])

    def test_legacy_items_still_visible(self):
        self.file.write_text(json.dumps([
            {'id': 'legacy-stream', 'name': 'Old station', 'url': 'https://example.org/old.mp3', 'logo': '', 'group': 'old'},
        ]), encoding='utf-8')
        media.dlna.load_stations()
        groups = self.client.get('/api/playlists').json
        self.assertEqual(groups[0]['id'], 'legacy-radio')
        _, folder = self.browse(groups[0]['id'])
        self.assertEqual(folder.find('{*}item').attrib['id'], 'legacy-stream')

    def test_podcast_range_and_head(self):
        self.import_episode()
        episode = self.client.get('/api/stations').json[0]
        path = '/stream/' + episode['id']
        headers = {'Content-Type': 'audio/mp4', 'Content-Length': '3', 'Accept-Ranges': 'bytes', 'Content-Range': 'bytes 2-4/10'}
        conn = Mock()
        upstream = Mock(status=206, read1=Mock(side_effect=[b'abc', b'']))
        upstream.getheader.side_effect = headers.get
        with patch.object(podcasts, 'open_public', return_value=(conn, upstream, AUDIO_URL)) as upstream_open:
            with self.client.get(path, headers={'Range': 'bytes=2-4'}) as response:
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response.get_data(), b'abc')
                self.assertEqual(response.headers['Content-Range'], 'bytes 2-4/10')
            upstream_open.assert_called_once_with(AUDIO_URL, 'GET', {'Range': 'bytes=2-4'})
            conn.close.assert_called()
        with patch.object(podcasts, 'open_public', return_value=(conn, upstream, AUDIO_URL)) as upstream_open:
            with self.client.head(path, headers={'Range': 'bytes=2-4'}) as response:
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response.get_data(), b'')
                self.assertEqual(response.headers['Content-Length'], '3')
            upstream_open.assert_called_once_with(AUDIO_URL, 'HEAD', {'Range': 'bytes=2-4'})
