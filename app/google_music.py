"""Google authorization with optional playlist editing for the Ondier owner and their native clients."""
from base64 import urlsafe_b64encode
from hashlib import sha256
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode
import hmac
import json
import re
import secrets
import threading
import time

from Cryptodome.Cipher import AES
import requests

import music

CALLBACK = '/auth/google/callback'
SCOPE = 'https://www.googleapis.com/auth/youtube.readonly'


EDIT_SCOPE = 'https://www.googleapis.com/auth/youtube.force-ssl'


def duration(value):
    match = re.fullmatch(r'P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?', value or '')
    if not match:
        return ''
    days, hours, minutes, seconds = map(int, match.groups('0'))
    hours += days * 24
    return f'{hours}:{minutes:02}:{seconds:02}' if hours else f'{minutes}:{seconds:02}'


def add_durations(access, tracks):
    for start in range(0, len(tracks), 50):
        batch = tracks[start:start + 50]
        try:
            response = requests.get('https://www.googleapis.com/youtube/v3/videos',
                                    params=dict(part='contentDetails', id=','.join(t['id'] for t in batch),
                                                fields='items(id,contentDetails/duration)'),
                                    headers={'Authorization': 'Bearer ' + access}, timeout=5, allow_redirects=False)
            if response.status_code != 200:
                break
            times = {v['id']: duration(v['contentDetails'].get('duration')) for v in response.json()['items']}
            for track in batch:
                track['duration'] = times.get(track['id'], '')
        except (requests.RequestException, ValueError, KeyError, TypeError):
            break  # Keep the playlist playable when metadata is unavailable.


class ConsentRequired(Exception):
    pass


class GoogleMusic:
    def __init__(self, origin, root, key):
        self.redirect = origin + CALLBACK
        self.path = root / 'google-music.enc'
        self.client_file = root / 'google-music-client.json'
        self.key = hmac.digest(key.encode(), b'ondier/google-music/v1', 'sha256')
        self.lock = threading.RLock()
        self.pending = {}
        self.reset()

    def reset(self):
        self.access = None
        self.refresh_at = self.reload_at = 0
        self.lists = []
        self.pending.clear()

    def read(self):
        if not self.path.exists():
            return {}
        raw = self.path.read_bytes()
        cipher = AES.new(self.key, AES.MODE_GCM, nonce=raw[:12])
        return json.loads(cipher.decrypt_and_verify(raw[28:], raw[12:28]))

    def save(self, data):
        nonce = secrets.token_bytes(12)
        cipher = AES.new(self.key, AES.MODE_GCM, nonce=nonce)
        payload, tag = cipher.encrypt_and_digest(json.dumps(data).encode())
        with NamedTemporaryFile(dir=self.path.parent, delete_on_close=False) as f:
            f.write(nonce + tag + payload)
            f.close()
            Path(f.name).replace(self.path)

    def application(self, saved):
        # The operator provisions one web client. Existing installations can
        # also reuse their encrypted client without reauthorizing the user.
        if self.client_file.exists():
            try:
                client = json.loads(self.client_file.read_bytes())['web']
                uris = client.get('redirect_uris')
                if not isinstance(uris, list) or self.redirect not in uris:
                    return None
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                return None
        else:
            client = saved
        cid, secret = client.get('client_id'), client.get('client_secret')
        if not (isinstance(cid, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,250}\.apps\.googleusercontent\.com', cid)
                and isinstance(secret, str) and 1 <= len(secret.strip()) <= 512):
            return None
        return dict(client_id=cid, client_secret=secret)

    def start(self, session, client, scope=SCOPE):
        verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
        challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip('=')
        # One pending grant per signed-in session. Never overwrite a working grant on cancellation.
        now = time.monotonic()
        self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
        self.pending[session] = (now + 600, state, verifier, client, scope)
        return {'url': 'https://accounts.google.com/o/oauth2/v2/auth?' + urlencode(dict(
            client_id=client['client_id'], redirect_uri=self.redirect, response_type='code', scope=scope,
            state=state, code_challenge=challenge, code_challenge_method='S256',
            access_type='offline', prompt='select_account consent'))}

    def token(self, client, **params):
        response = requests.post('https://oauth2.googleapis.com/token', data={
            'client_id': client['client_id'], 'client_secret': client['client_secret'], **params
        }, timeout=12, allow_redirects=False)
        answer = response.json()
        if response.status_code == 400 and answer.get('error') == 'invalid_grant':
            raise ConsentRequired
        if response.status_code != 200 or not answer.get('access_token'):
            raise RuntimeError
        return answer

    def finish(self, session, body):
        pending = self.pending.get(session)
        if not pending or pending[0] <= time.monotonic() or pending[1] != body.get('state'):
            return 400, {'error': 'This sign-in expired. Connect Google again.'}
        _, _, verifier, client, scope = self.pending.pop(session)
        if not body.get('code') or not isinstance(body['code'], str):
            return 400, {'error': 'Google connection cancelled.'}
        answer = self.token(client, grant_type='authorization_code', code=body['code'],
                            redirect_uri=self.redirect, code_verifier=verifier)
        if not answer.get('refresh_token') or scope not in answer.get('scope', '').split():
            return 400, {'error': 'Allow the requested YouTube playlist access.'}
        # Confirm API access before committing the new identity.
        lists = self.playlists(answer['access_token'])
        self.save(dict(client, refresh_token=answer['refresh_token'], can_edit=scope == EDIT_SCOPE))
        self.reset()
        self.cache_token(answer)
        self.lists, self.reload_at = lists, time.monotonic() + 60
        return 200, {'connected': True}

    def cache_token(self, answer):
        self.access = answer['access_token']
        self.refresh_at = time.monotonic() + int(answer['expires_in']) - 90

    def account(self, method, action, session, body=None):
        with self.lock:
            try:
                saved = self.read()
                if method == 'GET' and not action:
                    return 200, dict(configured=bool(self.application(saved)), connected=bool(saved.get('refresh_token')),
                                     **({'canEdit': True} if saved.get('can_edit') else {}))
                if method == 'DELETE' and not action:
                    if saved and not self.client_file.exists():
                        self.save(dict(client_id=saved['client_id'], client_secret=saved['client_secret'], disconnected=True))
                    else:
                        self.path.unlink(missing_ok=True)
                    self.reset()
                    return 200, {'connected': False}
                if method == 'POST' and isinstance(body, dict):
                    identity = sha256(session.encode()).digest()
                    if action == '/start':
                        if body and (set(body) != {'editing'} or body['editing'] is not True):
                            return 400, {'error': 'Reload Ondier and try again.'}
                        client = self.application(saved)
                        if not client:
                            return 503, {'error': 'Google sign-in is not configured on this server.'}
                        return 200, self.start(identity, client, EDIT_SCOPE if body else SCOPE)
                    if action == '/finish':
                        return self.finish(identity, body)
                return 400, {'error': 'Invalid Google connection request.'}
            except ConsentRequired:
                return 400, {'error': 'Google authorization expired. Please reconnect.'}
            except Exception:
                return 502, {'error': 'Could not connect to Google. Try again later.'}

    @staticmethod
    def rows(access, resource, **params):
        query = dict(part='snippet', maxResults=50, **params)
        seen = set()
        for _ in range(100):
            response = requests.get('https://www.googleapis.com/youtube/v3/' + resource, params=query,
                                    headers={'Authorization': 'Bearer ' + access}, timeout=10,
                                    allow_redirects=False)
            if response.status_code != 200:
                raise RuntimeError
            page = response.json()
            for item in page['items']:
                snippet = item['snippet']
                thumbnails = snippet.get('thumbnails', {})
                row = dict(title=snippet['title'], author=snippet.get('videoOwnerChannelTitle') or
                           snippet.get('channelTitle'), thumbnails=[thumbnails[k] for k in
                           ('default','medium','high') if k in thumbnails])
                if resource == 'playlists':
                    row['playlistId'] = item['id']
                else:
                    if not snippet.get('videoOwnerChannelTitle'):
                        continue  # Unavailable or deleted video.
                    row['videoId'] = snippet['resourceId']['videoId']
                if result := music.item(row):
                    if resource == 'playlists' and snippet.get('description'):
                        result['playlistDescription'] = snippet['description']
                    if resource == 'playlistItems' and snippet.get('publishedAt'):
                        try:
                            result['addedAt'] = datetime.fromisoformat(snippet['publishedAt']).timestamp()
                        except (ValueError, TypeError):
                            pass
                    channel = snippet.get('videoOwnerChannelId')
                    if resource == 'playlistItems' and channel and music.IDENTIFIER.fullmatch(channel):
                        result['artistID'] = channel
                    yield result
            token = page.get('nextPageToken')
            if not token or token in seen:
                break
            seen.add(token)
            query['pageToken'] = token

    def playlists(self, access):
        return list(self.rows(access, 'playlists', mine='true'))

    def add_track(self, playlist, video):
        if not (isinstance(playlist, str) and music.IDENTIFIER.fullmatch(playlist)
                and isinstance(video, str) and music.podcast_videos.VIDEO_ID.fullmatch(video)):
            return 400, {'error': 'Invalid playlist or track.'}
        with self.lock:
            status, state = self.native('library', '')
            if status != 200:
                return status, state
            if not state.get('canEdit'):
                return 409, {'error': 'Allow playlist editing in Ondier first.'}
            if not any(item['id'] == playlist for item in self.lists):
                return 404, {'error': 'Playlist unavailable.'}
            try:
                response = requests.post('https://www.googleapis.com/youtube/v3/playlistItems',
                                         params={'part': 'snippet'}, headers={'Authorization': 'Bearer ' + self.access},
                                         json={'snippet': {'playlistId': playlist,
                                               'resourceId': {'kind': 'youtube#video', 'videoId': video}}},
                                         timeout=12, allow_redirects=False)
                if response.status_code in (200, 201):
                    return 200, {'added': True}
            except requests.RequestException:
                return 502, {'error': 'Check the playlist before trying again. YouTube did not confirm the addition.'}
            return 502, {'error': 'YouTube could not add this track to the playlist.'}

    def native(self, kind, value):
        with self.lock:
            try:
                saved = self.read()
                if saved.get('refresh_token'):
                    if time.monotonic() >= self.refresh_at:
                        answer = self.token(saved, grant_type='refresh_token', refresh_token=saved['refresh_token'])
                        self.cache_token(answer)
                        if answer.get('refresh_token'):
                            self.save(dict(saved, refresh_token=answer['refresh_token']))
                    if time.monotonic() >= self.reload_at:
                        self.lists = self.playlists(self.access)
                        self.reload_at = time.monotonic() + 60
                    if kind == 'personal':
                        entry = next((p for p in self.lists if p['id'] == value), None)
                        if not entry:
                            return 404, {'error': 'Playlist unavailable.'}
                        tracks = list(self.rows(self.access, 'playlistItems', playlistId=value))
                        add_durations(self.access, tracks)
                        return 200, dict(entry, sections=[dict(title='Songs', items=tracks)])
                    return 200, dict(connected=True, needsConsent=False, canEdit=bool(saved.get("can_edit")), playlists=self.lists)
            except ConsentRequired:
                self.reset()
                self.save({k: saved[k] for k in ('client_id', 'client_secret')})
            except Exception:
                # A failed catalogue request must not remove a working refresh grant.
                self.refresh_at = 0
                return 502, {'error': 'Google playlists are temporarily unavailable.'}
            if kind == 'personal':
                return 409, {'error': 'Connect Google in Ondier.'}
            return 200, dict(connected=False, needsConsent=bool(saved) and not saved.get('disconnected', False), playlists=[])
