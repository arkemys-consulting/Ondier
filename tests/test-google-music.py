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
from google_music import GoogleMusic, SCOPE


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
        result = self.call('/api/account/music/start', self.cookie, data={
            'client': dict(client_id='abc.apps.googleusercontent.com', client_secret='test-secret')})
        url = urlsplit(result['url'])
        params = parse_qs(url.query)
        self.assertEqual(url.hostname, 'accounts.google.com')
        self.assertEqual(params['scope'], [SCOPE])
        self.assertEqual(params['code_challenge_method'], ['S256'])
        self.assertNotIn('test-secret', result['url'])
        return dict(state=params['state'][0], code='test-code')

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
        grant = dict(access_token='test-access', refresh_token='test-refresh', expires_in=3600, scope=SCOPE)
        post.return_value = response(grant)
        playlist = dict(id='PLabc', snippet=dict(title='Private'))
        track = dict(snippet=dict(title='Song', videoOwnerChannelTitle='Artist', resourceId=dict(videoId='abcdefghijk')))
        get.side_effect = [response(dict(items=[], nextPageToken='two')), response(dict(items=[playlist])),
                           response(dict(items=[playlist])), response(dict(items=[track, track]))]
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
        tracks = self.call('/music?kind=personal&id=PLabc', self.key)['sections'][0]['items']
        self.assertEqual([x['id'] for x in tracks], ['abcdefghijk'] * 2)
        server.GOOGLE_MUSIC = self.connection()
        get.side_effect = [response({}, 401)]
        self.call('/music?kind=library', self.key, 502)
        self.assertTrue(self.call(path, self.cookie)['connected'])
        post.return_value = response(dict(error='invalid_grant'), 400)
        self.assertTrue(self.call('/music?kind=library', self.key)['needsConsent'])
        self.call(path, self.cookie, method='DELETE')
        self.assertFalse(storage.exists())
        self.assertEqual(self.call('/music?kind=library', self.key)['playlists'], [])


if __name__ == '__main__':
    unittest.main()
