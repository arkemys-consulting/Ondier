"""Google is simulated, Ondier sessions and native API requests are real."""
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch, Mock
import json
import os
import secrets
import threading
import unittest

os.environ['ONDIER_ORIGIN'] = 'https://ondier.test'
os.environ['ONDIER_OWNER'] = 'owner@example.test'
os.environ['ONDIER_ACCESS_KEY'] = secrets.token_hex(32)

import server
from accounts import Accounts
from google_music import GoogleMusic, SCOPE, EDIT_SCOPE, duration


def response(payload, status=200):
    return Mock(status_code=status, json=lambda: payload)


class TestGoogle(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        accounts = Accounts(directory.name)
        self.enterContext(patch.object(server, 'ACCOUNTS', accounts))
        self.enterContext(patch.object(server, 'GOOGLE_MUSIC', self.connection()))
        self.client_file = server.GOOGLE_MUSIC.client_file
        self.client = dict(client_id='abc.apps.googleusercontent.com', client_secret='test-secret',
                           redirect_uris=[server.GOOGLE_MUSIC.redirect])
        self.client_file.write_text(json.dumps({'web':self.client}))
        _, session = accounts.create('owner', secrets.token_urlsafe(22))
        self.cookie = {'Cookie': f'{server.ACCOUNT_COOKIE}={session}', 'Origin': server.ORIGIN}
        self.key = {'Authorization': 'Bearer ' + accounts.new_key('Roan', 0)['key']}
        self.http = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)

    def connection(self):
        return GoogleMusic(server.ORIGIN, self.root, server.KEY)

    def call(self, path, headers=None, status=200, data=None, method=None):
        with closing(HTTPConnection(*self.http.server_address, timeout=5)) as http:
            http.request(method or ('POST' if data is not None else 'GET'), path,
                         json.dumps(data) if data is not None else None, headers or {})
            r = http.getresponse()
            body = r.read()
            self.assertEqual(status, r.status, path)
            return json.loads(body) if 'application/json' in r.getheader('Content-Type') else body

    def start(self):
        result = self.call('/api/account/music/start', self.cookie, data={})
        url = urlsplit(result['url'])
        params = parse_qs(url.query)
        self.assertEqual(url.hostname, 'accounts.google.com')
        self.assertEqual(params['scope'], [SCOPE])
        self.assertEqual(params['client_id'], [self.client['client_id']])
        self.assertEqual(params['redirect_uri'], [server.GOOGLE_MUSIC.redirect])
        self.assertIn('select_account', params['prompt'][0].split())
        self.assertEqual(params['code_challenge_method'], ['S256'])
        self.assertNotIn('test-secret', result['url'])
        return dict(state=params['state'][0], code='test-code')

    def test_browser_never_supplies_application_credentials(self):
        path = '/api/account/music'
        self.assertEqual(self.call(path, self.cookie), dict(configured=True, connected=False))
        self.call(path+'/start', self.cookie, 400, {'client':self.client})
        self.client_file.unlink()
        self.assertEqual(self.call(path, self.cookie), dict(configured=False, connected=False))
        self.call(path+'/start', self.cookie, 503, {})
        for content in ('invalid', '{}', '{"web":null}', json.dumps({'web':dict(self.client,redirect_uris=['https://other.test'])})):
            self.client_file.write_text(content)
            self.call(path+'/start', self.cookie, 503, {})
        self.assertFalse(server.GOOGLE_MUSIC.pending)
        self.client_file.write_text(json.dumps({'web':self.client}))
        self.start()

    def test_legacy_client_survives_disconnect(self):
        self.client_file.unlink()
        server.GOOGLE_MUSIC.save(dict(self.client, refresh_token='existing-grant'))
        path = '/api/account/music'
        self.assertEqual(self.call(path, self.cookie), dict(configured=True, connected=True))
        self.call(path, self.cookie, method='DELETE')
        self.assertEqual(self.call(path, self.cookie), dict(configured=True, connected=False))
        self.assertNotIn('refresh_token', server.GOOGLE_MUSIC.read())
        self.assertFalse(self.call('/music?kind=library', self.key)['needsConsent'])
        self.start()

    def test_owner_only_and_state_binding(self):
        self.call('/music?kind=library', status=401)
        self.call('/api/account/music', self.key, 401)
        self.call('/api/account/music/start', dict(self.cookie, Origin='https://other.test'), 403, {})
        self.assertIn(b'/app.js', self.call('/auth/google/callback?state=test'))
        params = self.start()
        finish = '/api/account/music/finish'
        self.call(finish, self.cookie, 400, dict(params, state='wrong'))
        self.call(finish, self.cookie, 400, dict(params, code=None))
        self.call(finish, self.cookie, 400, params)
        self.assertFalse(self.call('/music?kind=library', self.key)['connected'])

    @patch('google_music.requests.get')
    @patch('google_music.requests.post')
    def test_automatic_reuse_after_restart_and_disconnect(self, post, get):
        self.enterContext(patch('google_music.requests.Session.get', get))
        grant = dict(access_token='test-access', refresh_token='test-refresh', expires_in=3600, scope=SCOPE)
        post.return_value = response(grant)
        playlist = dict(id='PLabc', snippet=dict(title='Private', description='A playlist'))
        track = dict(id='occurrence', snippet=dict(title='Song', publishedAt='2026-01-01T00:00:00Z', videoOwnerChannelTitle='Artist', resourceId=dict(videoId='abcdefghijk')))
        get.side_effect = [response(dict(items=[], nextPageToken='two')), response(dict(items=[playlist])),
                           response(dict(items=[playlist])), response(dict(items=[track, track])),
                           response(dict(items=[dict(id='abcdefghijk', contentDetails=dict(duration='PT2M42S'),
                               snippet=dict(description='Provided to YouTube by Label\n\nNocturne · Lang Lang\n\nAlbum\n\nPiano: Lang Lang\nComposer: Frédéric Chopin\nProducer: X\n\nAuto-generated by YouTube.'))]))]
        params = self.start()
        path = '/api/account/music'
        self.call(path+'/finish', self.cookie, data=params)
        self.call(path+'/finish', self.cookie, 400, params)
        storage = server.GOOGLE_MUSIC.path
        self.assertEqual(storage.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(b'test-refresh', storage.read_bytes())
        server.GOOGLE_MUSIC = self.connection()
        library = self.call('/music?kind=library', self.key)
        self.assertTrue(library['connected'])
        self.assertEqual(library['playlists'][0]['title'], 'Private')
        self.assertEqual(post.call_args.kwargs['data']['grant_type'], 'refresh_token')
        self.assertNotIn('test-', json.dumps([library, self.call(path, self.cookie)]))
        self.call('/music?kind=personal&id=other', self.key, 404)
        page = self.call('/music?kind=personal&id=PLabc', self.key)
        self.assertEqual(page['playlistDescription'], 'A playlist')
        tracks = page['sections'][0]['items']
        self.assertEqual(tracks[0]['playlistEntryID'], 'occurrence')
        self.assertEqual(tracks[0]['addedAt'], 1767225600)
        self.assertEqual(tracks[0]['composers'], ['Frédéric Chopin'])
        self.assertEqual(tracks[0]['performers'], ['Lang Lang'])
        self.assertNotIn('description', tracks[0])
        self.assertEqual([x['duration'] for x in tracks], ['2:42', '2:42'])
        self.call('/music?kind=add', self.key, 409, dict(video='abcdefghijk', playlist='PLabc'))
        self.assertEqual([x['id'] for x in tracks], ['abcdefghijk'] * 2)
        server.GOOGLE_MUSIC = self.connection()
        get.side_effect = [response({}, 401)]
        self.call('/music?kind=library', self.key, 502)
        self.assertTrue(self.call(path, self.cookie)['connected'])
        post.return_value = response(dict(error='invalid_grant'), 400)
        self.assertTrue(self.call('/music?kind=library', self.key)['needsConsent'])
        self.call(path, self.cookie, method='DELETE')
        self.assertFalse(storage.exists())
        self.assertEqual(self.call(path, self.cookie), dict(configured=True, connected=False))
        self.start()
        self.assertEqual(self.call('/music?kind=library', self.key)['playlists'], [])


    def test_playlist_overlap_and_fresh_membership(self):
        music = self.connection()
        music.access = 'fixture'
        started = threading.Event()
        ids = [str(n).zfill(11) for n in range(51)]
        def rows(*args, **kwargs):
            for key in ids[:50]:
                yield dict(id=key)
            self.assertTrue(started.wait(1))
            yield dict(id=ids[50])
        def details(url, params, **kwargs):
            started.set()
            return response(dict(items=[dict(id=k, contentDetails=dict(duration='PT42S'))
                                        for k in params['id'].split(',')]))
        with patch.object(music, 'rows', rows), patch('requests.Session.get', side_effect=details) as get:
            tracks = music.playlist_tracks('fixture')
            self.assertEqual([t['id'] for t in tracks], ids)
            self.assertEqual(get.call_count, 2)
            with patch.object(music, 'rows', return_value=[dict(id=ids[50]), dict(id=ids[0])]):
                fresh = music.playlist_tracks('fixture')
                self.assertEqual(fresh, [dict(id=k, duration='0:42') for k in (ids[50], ids[0])])
                self.assertEqual(get.call_count, 2)
            music.reset()
            self.assertFalse(music.details)

    @patch('google_music.requests.get')
    @patch('google_music.requests.post')
    def test_edit_opt_in(self, post, get):
        self.assertEqual(duration('PT1H2M3S'), '1:02:03')
        self.assertEqual(duration('PT41S'), '0:41')
        path = '/api/account/music'
        url = self.call(path+'/start', self.cookie, data={'editing': True})['url']
        params = parse_qs(urlsplit(url).query)
        self.assertEqual(params['scope'], [EDIT_SCOPE])
        post.return_value = response(dict(access_token='access', refresh_token='refresh', expires_in=3600, scope=EDIT_SCOPE))
        get.return_value = response(dict(items=[dict(id='PLabc', snippet=dict(title='Private', description='A playlist'))]))
        self.call(path+'/finish', self.cookie, data=dict(code='test', state=params['state'][0]))
        self.assertTrue(self.call('/music?kind=library', self.key)['canEdit'])
        post.reset_mock()
        route = '/music?kind=add'
        body = dict(video='abcdefghijk', playlist='PLabc')
        self.call(route, self.cookie, 401, body)
        self.call(route, self.key, 404, dict(body, playlist='PLother'))
        self.call(route, self.key, 400, dict(body, video='bad'))
        post.assert_not_called()
        post.return_value = response({'id':'created'})
        self.assertTrue(self.call(route, self.key, data=body)['added'])
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs['json']['snippet']['resourceId']['videoId'], body['video'])

        playlist = dict(id='PLabc', snippet=dict(title='Renamed'))
        get.return_value = response(dict(items=[playlist]))
        library = self.call('/music?kind=library&id=refresh', self.key)
        self.assertEqual(library['playlists'][0]['title'], 'Renamed')
        remove = '/music?kind=remove'
        target = dict(body, entry='entry2')
        with patch('google_music.requests.delete') as delete:
            self.call(remove, self.key, 400, body)
            snippet = dict(playlistId='PLwrong', resourceId=dict(videoId=body['video']))
            get.return_value = response(dict(items=[dict(id='entry2', snippet=snippet)]))
            self.call(remove, self.key, 409, target)
            delete.assert_not_called()
            snippet['playlistId'] = 'PLabc'
            get.return_value = response(dict(items=[dict(id='entry2', snippet=snippet)]))
            delete.return_value = response({}, 204)
            self.assertTrue(self.call(remove, self.key, data=target)['removed'])
            self.assertEqual(delete.call_args.kwargs['params'], {'id':'entry2'})
            delete.return_value = response({}, 403)
            self.call(remove, self.key, 502, target)

    def test_mixed(self):
        google = server.GOOGLE_MUSIC
        google.lists = [dict(id='PLabc', title='Mixed')]
        google.refresh_at = google.reload_at = float('inf')
        song = dict(id='0123456789', title='Local', suffix='flac', albumId='album')
        body = dict(playlist='PLabc', video='local-' + song['id'])
        with patch.object(google, 'read', return_value={'refresh_token':'mock'}), patch('local_music.call', return_value={'song':song}), patch('google_music.requests.delete') as delete, patch('google_music.requests.post') as post, patch.object(google, 'rows', return_value=[]):
            for _ in range(2):
                self.call('/music?kind=addLocal', self.key, data=body)
            tracks = self.call('/music?kind=personal&id=PLabc', self.key)['sections'][0]['items']
            self.assertEqual(len(tracks), 2)
            self.assertEqual(self.connection().local_entries('PLabc')[1], tracks)
            self.assertEqual(google.local_entries('PLother')[1], [])
            body['entry'] = tracks[1]['playlistEntryID']
            self.call('/music?kind=remove', self.key, data=body)
            self.assertEqual(google.local_entries('PLabc')[1], tracks[:1])
            self.call('/music?kind=remove', self.key, 409, body)
            delete.assert_not_called()
            post.assert_not_called()


if __name__ == '__main__':
    unittest.main()
