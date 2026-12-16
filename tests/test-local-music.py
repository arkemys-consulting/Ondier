from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
import local_music as music


class LocalMusic(unittest.TestCase):
    def test_denied_before_contacting_server(self):
        handler = Mock()
        handler.api_account.return_value = None
        with patch.object(music, 'request') as remote:
            music.serve(handler, 'local', '')
            remote.assert_not_called()
        self.assertEqual(handler.reply.call_args.args[0], 403)

    def test_pcm_range(self):
        handler = Mock(wfile=BytesIO())
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'track.flac'
            path.write_bytes(b'fLaCdata')
            music.send_pcm(handler, path, 'bytes=1-3')
        handler.send_response.assert_called_once_with(206)
        handler.send_header.assert_any_call('Content-Range', 'bytes 1-3/8')
        self.assertEqual(handler.wfile.getvalue(), b'LaC')

    def test_source(self):
        with TemporaryDirectory() as folder, patch.object(music, 'CACHE', Path(folder) / 'music-pcm'):
            self.assertIsNone(music.album_source('album'))
            (Path(folder) / 'music-sources.json').write_text('{"album":"BD","other":"FLAC"}')
            self.assertEqual(music.album_source('album'), 'BD')
            self.assertIsNone(music.album_source('other'))
            self.assertIsNone(music.album_source('absent'))

    def test_metadata(self):
        song = dict(id='123', title='Track', artist='Artist', albumId='456',
                    duration=125, discNumber=2, track=1, suffix='flac', samplingRate=192000, bitDepth=24)
        track = music.item(song)
        self.assertEqual((track['discNumber'], track['trackNumber']), (2, 1))
        self.assertEqual(track['duration'], '2:05')
        self.assertEqual(track['localFormat'], 'FLAC · 24-bit · 192 kHz')
        self.assertEqual(track['albumID'], 'local-456')
        track = music.item(dict(song, suffix='dsf', samplingRate=2822400))
        self.assertIn('DSD64', track['localFormat'])
        self.assertEqual(track['localExtension'], 'flac')


if __name__ == '__main__':
    unittest.main()
