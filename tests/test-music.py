import unittest
from unittest.mock import Mock, patch

import music
import podcast_streams as relay


class MusicTests(unittest.TestCase):
    def test_only_catalogue_items(self):
        track = dict(title="Track", videoId="abcdefghijk", artists=[{"name":"Artist"}])
        rows = [track, dict(track, isAd=True), dict(track, isSponsored=True), dict(track, isAvailable=False),
                dict(track, resultType="promotion"), {"adSlotRenderer": {}}, dict(track, videoId="x")]
        rows[0]["thumbnails"] = [{"url": "https://i.ytimg.com/cover"}, {"url": "https://ads.example/banner"}]
        result = music.shelf("Songs", rows)["items"]
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["image"], "https://i.ytimg.com/cover")
        self.assertEqual(result[0]["subtitle"], "Artist")

    def test_links_and_playlist_order(self):
        client = Mock()
        client.search.return_value = [dict(resultType="playlist", browseId="VLPL123", title="List")]
        result = music.catalogue(client, "search", "List")
        self.assertEqual(result["sections"][0]["items"][0]["id"], "PL123")
        client.get_playlist.return_value = dict(title="List", tracks=[
            dict(title=v, videoId=v) for v in ("bcdefghijkl", "abcdefghijk", "bcdefghijkl")])
        self.assertEqual([i["id"] for i in music.catalogue(client, "playlist", "PL123")["sections"][0]["items"]],
                         ["bcdefghijkl", "abcdefghijk", "bcdefghijkl"])

    def test_ad_hosts_and_endpoints_blocked(self):
        for url in ("https://doubleclick.net/", "https://music.youtube.com/pagead/a",
                    "https://music.youtube.com.evil.example/youtubei/v1/search"):
            with self.assertRaises(music.RequestException):
                music.CatalogueSession().send(Mock(url=url))

    def test_invalid_queries(self):
        for kind, value in (("search", " "), ("album", "../path"), ("stream", "https://example.org"), ("no", "ok")):
            self.assertEqual(music.endpoint(dict(kind=kind, id=value))[0], 400)

    def test_does_not_relax_podcast_validation(self):
        with patch.object(relay, "video_info", return_value={"id":"abcdefghijk", "channel_id":"other", "duration":20}):
            self.assertNotEqual(relay.open_audio_stream("abcdefghijk", "expected")[0], 200)
            self.assertNotEqual(relay.open_audio_stream("abcdefghijk", None)[0], 200)


if __name__ == "__main__":
    unittest.main()
