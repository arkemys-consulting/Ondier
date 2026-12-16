"""Private Navidrome catalogue and byte-range relay."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import threading
import requests

KEY = Path('/run/ondier/navidrome')
CACHE = Path(os.getenv('ONDIER_DATA', '/data')) / 'music-pcm'
DSD = frozenset(('dsf', 'dff'))
PCM_BUDGET = 9 * 1024**3
conversion = threading.Lock()


def request(method, byte_range=None, **params):
    salt = secrets.token_hex(16)
    token = hashlib.md5(KEY.read_bytes().strip() + salt.encode()).hexdigest()
    data = dict(u='roan', t=token, s=salt, c='Roan', v='1.16.1', f='json', **params)
    return requests.post('http://navidrome:4533/rest/' + method, data=data,
                         headers={'Range': byte_range} if byte_range else {},
                         allow_redirects=False, stream=True, timeout=(4, 35))


def call(method, **params):
    with request(method, **params) as response:
        response.raise_for_status()
        result = response.json()['subsonic-response']
        if result['status'] != 'ok':
            raise LookupError
        return result


def item(row, album=False):
    cover = row.get('coverArt')
    result = dict(id='local-' + row['id'], kind='album' if album else 'song',
                  title=row['name' if album else 'title'], subtitle=row.get('artist') or '',
                  image='roan-cover://local/' + cover if cover else None, duration='')
    if album:
        return result
    seconds = int(row.get('duration') or 0)
    suffix = row['suffix'].lower()
    details = [suffix.upper()]
    if suffix in DSD:
        details += ['DSD' + str(row['samplingRate'] // 44100), '→ PCM 24-bit / 88.2 kHz']
    else:
        if row.get('bitDepth'):
            details.append(str(row['bitDepth']) + '-bit')
        if row.get('samplingRate'):
            details.append(f"{row['samplingRate']/1000:g} kHz")
        if suffix == 'mp3':
            details.append(str(row.get('bitRate', 0)) + ' kbps')
    result.update(duration=f'{seconds//60}:{seconds%60:02}', localSeconds=seconds,
                  localFormat=' · '.join(details), localExtension='flac' if suffix in DSD else suffix,
                  discNumber=row.get('discNumber'), trackNumber=row.get('track'),
                  albumID='local-' + row['albumId'], albumTitle=row.get('album'))
    return result


def album_source(identifier):
    # Subsonic mediaType describes the song, not the physical release.
    # An optional library-side index of MEDIA tags keeps provenance separate from codec.
    try:
        index = json.loads((CACHE.parent / 'music-sources.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    source = index.get(identifier) if isinstance(index, dict) else None
    return source if source in ('SACD', 'BD', 'CD', 'WEB', 'Vinyle') else None


def page(identifier=None):
    if identifier:
        album = call('getAlbum', id=identifier)['album']
        items = [item(song) for song in album.get('song', [])]
        if source := album_source(identifier):
            for track in items:
                track['localSource'] = source
        header = item(album, True)
        return dict(title=header['title'], subtitle=header['subtitle'], image=header['image'],
                    sections=[dict(title='Songs', items=items)])
    items = []
    while True:
        rows = call('getAlbumList2', type='alphabeticalByName', size=500,
                    offset=len(items))['albumList2'].get('album') or []
        items.extend(item(row, True) for row in rows)
        if len(rows) < 500:
            break
    return dict(title='Local', subtitle='', image=None, sections=[dict(title='Albums', items=items)])


def cached(path):
    # Never create an empty cache entry if eviction races a hit.
    try:
        os.utime(path, None)
        return True
    except FileNotFoundError:
        return False


def prune_pcm(current):
    files = []
    for path in CACHE.glob('*.flac'):
        if path != current and re.fullmatch('[a-f0-9]{64}', path.stem):
            stat = path.stat()
            files.append((stat.st_mtime_ns, path, stat.st_size))
    used = current.stat().st_size
    for _, path, size in sorted(files, reverse=True):
        if used + size > PCM_BUDGET:
            path.unlink(missing_ok=True)
        else:
            used += size


def pcm(song):
    # AVFoundation needs PCM. Keep DSD originals untouched and publish only complete conversions.
    key = hashlib.sha256(str((song['id'], song['size'], song.get('created'))).encode()).hexdigest()
    CACHE.mkdir(exist_ok=True)
    target = CACHE / (key + '.flac')
    # A cached range must not queue behind another track's ffmpeg job.
    if cached(target):
        return target
    with conversion:
        if cached(target):
            return target
        with tempfile.TemporaryDirectory(dir=CACHE) as folder:
            source = Path(folder) / ('source.' + song['suffix'].lower())
            dest = Path(folder) / 'track.flac'
            with request('stream', id=song['id'], format='raw') as response, source.open('wb') as output:
                response.raise_for_status()
                for chunk in response.iter_content(262144):
                    output.write(chunk)
            if source.stat().st_size != song['size']:
                raise OSError('Incomplete DSD file')
            subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-i', str(source),
                            '-map', '0:a:0', '-af', 'aresample=88200:filter_size=128',
                            '-sample_fmt', 's32', '-c:a', 'flac', '-compression_level', '2', str(dest)],
                           check=True, timeout=180)
            dest.replace(target)
        prune_pcm(target)
        return target


def send_pcm(handler, path, byte_range):
    with path.open('rb') as src:
        size = os.fstat(src.fileno()).st_size
        first, last = 0, size - 1
        if byte_range:
            a, b = byte_range[6:].split('-')
            first = int(a) if a else max(0, size - int(b))
            if a and b:
                last = min(last, int(b))
            if first > last:
                return handler.reply(416, {'error': 'Invalid range'})
        handler.send_response(206 if byte_range else 200)
        if byte_range:
            handler.send_header('Content-Range', f'bytes {first}-{last}/{size}')
        handler.send_header('Accept-Ranges', 'bytes')
        handler.send_header('Cache-Control', 'private, no-store')
        handler.send_header('Content-Type', 'audio/flac')
        remaining = last - first + 1
        handler.send_header('Content-Length', str(remaining))
        handler.end_headers()
        src.seek(first)
        while remaining:
            chunk = src.read(min(remaining, 262144))
            if not chunk:
                break
            handler.wfile.write(chunk)
            remaining -= len(chunk)


def serve(handler, kind, identifier):
    if not handler.api_account():
        return handler.reply(403, {'error': 'Use an Ondier account API key.'})
    if kind == 'local':
        return handler.reply(200, page())
    if not re.fullmatch(r'local-[a-zA-Z0-9_-]{1,160}', identifier):
        raise LookupError
    key = identifier[6:]
    if kind == 'localAlbum':
        return handler.reply(200, page(key))
    if kind == 'localCover':
        with request('getCoverArt', id=key, size=600) as cover:
            mime = cover.headers.get('Content-Type', '')
            if mime not in ('image/jpeg', 'image/png', 'image/webp'):
                raise LookupError
            return handler.send_body(200, cover.content, mime)
    if kind != 'localStream':
        raise LookupError
    value = handler.headers.get('Range')
    if value and not re.fullmatch(r'bytes=(?:[0-9]{1,18}-[0-9]{0,18}|-[0-9]{1,18})', value):
        return handler.reply(416, {'error': 'Invalid range'})
    song = call('getSong', id=key)['song']
    if song['suffix'].lower() in DSD:
        try:
            path = pcm(song)
        except subprocess.SubprocessError:
            return handler.reply(503, {'error': 'DSD conversion failed.'})
        return send_pcm(handler, path, value)
    with request('stream', value, id=key, format='raw') as src:
        if src.status_code not in (200, 206) or 'Content-Length' not in src.headers:
            return handler.reply(416 if src.status_code == 416 else 502, {'error': 'Stream unavailable'})
        handler.send_response(src.status_code)
        handler.send_header('Cache-Control', 'private, no-store')
        for field in ('Content-Type', 'Content-Length', 'Content-Range', 'Accept-Ranges'):
            if field in src.headers:
                handler.send_header(field, src.headers[field])
        handler.end_headers()
        try:
            for chunk in src.iter_content(131072):
                handler.wfile.write(chunk)
        except OSError:
            handler.close_connection = True

