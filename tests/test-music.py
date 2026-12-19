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

    def test_video_uses_music_id_and_desktop_profile(self):
        with patch.object(relay, "open_youtube_video", return_value=(200, {})) as video:
            self.assertEqual(music.endpoint(dict(kind="video", id="https://example.org"))[0], 400)
            video.assert_not_called()
            self.assertEqual(music.endpoint(dict(kind="video", id="abcdefghijk", profile="mpv"))[0], 200)
            video.assert_called_once_with("abcdefghijk", desktop=True)
            self.assertEqual(relay.open_stream("abcdefghijk", index={"links": {}})[0], 404)

    def test_artwork_is_restricted(self):
        for url in ("http://i.ytimg.com/image", "https://i.ytimg.com@localhost/test", "https://localhost/",
                    "https://i.ytimg.com.example.org/test", "https://i.ytimg.com:443/"):
            self.assertEqual(music.cover(url)[0], 400)
        url = "https://yt3.googleusercontent.com/cover"
        with patch.object(music.Session, "get") as get:
            reply = get.return_value.__enter__.return_value
            reply.status_code = 200
            reply.headers = {"Content-Type": "image/jpeg"}
            reply.iter_content.return_value = [b"abc", b"def"]
            self.assertEqual(music.cover(url), (200, b"abcdef", "image/jpeg"))
            self.assertFalse(get.call_args.kwargs["allow_redirects"])
            with patch.object(music, "IMAGE_LIMIT", 4):
                self.assertEqual(music.cover(url)[0], 502)
            reply.status_code = 302
            self.assertEqual(music.cover(url)[0], 502)
            reply.status_code = 200
            reply.headers = {"Content-Type": "text/html"}
            self.assertEqual(music.cover(url)[0], 502)

    def test_artist_cards(self):
        client = Mock()
        card = dict(resultType="artist", artists=[dict(name="Bedřich Smetana", id="UCuui-siN0wriwbeJH_uYIkA")])
        client.search.return_value = [card, dict(card, isAd=True), dict(card, artists=[])]
        for kind in ("search", "artistSearch"):
            rows = music.catalogue(client, kind, "Smetana")["sections"][0]["items"]
            self.assertEqual([(i["title"], i["id"]) for i in rows], [("Bedřich Smetana", "UCuui-siN0wriwbeJH_uYIkA")])
        client.search.assert_called_with("Smetana", filter="artists", limit=12)

    def test_uploader_without_artist_profile(self):
        client = Mock()
        client.get_artist.side_effect = KeyError("artist")
        client.get_user.return_value = dict(name="Channel", videos=dict(results=[
            dict(title="Concert", videoId="abcdefghijk", thumbnail=[dict(url="https://i.ytimg.com/test")])]))
        page = music.catalogue(client, "artist", "UCChannel")
        self.assertEqual(page["title"], "Channel")
        self.assertEqual(page["sections"][0]["items"][0]["image"], "https://i.ytimg.com/test")

    def test_radio_metadata(self):
        track = music.item(dict(videoId="abcdefghijk", title="Track", length="3:15",
                                artists=[dict(id="UCArtist", name="Artist")], album=dict(id="MPREalbum", name="Album")))
        self.assertEqual((track["artistID"], track["albumID"], track["albumTitle"], track["duration"]),
                         ("UCArtist", "MPREalbum", "Album", "3:15"))

    def test_every_artist_keeps_its_page(self):
        track = dict(title="Shallow", videoId="abcdefghijk", artists=[
            dict(name="Lady Gaga", id="UCgaga"), dict(name="Bradley Cooper", id="UCcooper"), dict(name="Guest", id=None)])
        result = music.item(track)
        self.assertEqual((result["subtitle"], result["artistID"]), ("Lady Gaga, Bradley Cooper, Guest", "UCgaga"))
        self.assertEqual(result["artists"], [dict(name="Lady Gaga", id="UCgaga"),
                                             dict(name="Bradley Cooper", id="UCcooper"), dict(name="Guest")])
        self.assertNotIn("artists", music.item(dict(title="Upload", videoId="abcdefghijk", author="Channel")))

    def test_whole_sections(self):
        client = Mock()
        song = dict(resultType="song", title="Track", videoId="abcdefghijk")
        client.search.return_value = [song, dict(song, videoId="bcdefghijkl"), dict(song, title="Again"),
                                      dict(resultType="episode", title="Talk", videoId="cdefghijklm")]
        more = music.catalogue(client, "search", "a: b")["sections"][0]["more"]
        self.assertEqual(more, "search:songs:a: b")
        page = music.catalogue(client, "section", more)
        client.search.assert_called_with("a: b", filter="songs", limit=200)
        self.assertEqual([(i["id"], i["title"]) for i in page["sections"][0]["items"]],
                         [("abcdefghijk", "Track"), ("bcdefghijkl", "Track")])

        album = dict(title="Album", browseId="MPREalbum")
        client.get_artist.return_value = dict(
            name="Artist", songs=dict(browseId="VLOLAK5uy_a", results=[song]),
            albums=dict(browseId="MPADUCartist", params="ggM%3D", results=[album]),
            singles=dict(browseId="MPADUCartist", params="bad/params", results=[album]),
            related=dict(browseId=None, results=[dict(title="Other", browseId="UCother")]))
        shelves = {s["title"]: s.get("more") for s in music.catalogue(client, "artist", "UCartist")["sections"]}
        self.assertEqual(shelves, {"Songs": "artist:songs:UCartist:OLAK5uy_a:Artist", "Albums": "albums:MPADUCartist:ggM%3D",
                                   "Singles": None, "Related": None})
        client.get_artist_albums.return_value = [album, dict(album, browseId="MPREother")]
        self.assertEqual(len(music.catalogue(client, "section", shelves["Albums"])["sections"][0]["items"]), 2)
        client.get_artist_albums.assert_called_once_with("MPADUCartist", "ggM%3D", limit=None)
        client.get_playlist.return_value = dict(tracks=[dict(title="Track", videoId="abcdefghijk")])
        self.assertEqual(len(music.catalogue(client, "section", shelves["Songs"])["sections"][0]["items"]), 1)
        client.get_playlist.assert_called_once_with("OLAK5uy_a", limit=1000)

        # The official list answers first, and its continuation adds what search credits to the artist.
        continuation = music.catalogue(client, "section", shelves["Songs"])["sections"][0]["more"]
        self.assertEqual(continuation, "artist:songs:UCartist::Artist")
        client.search.return_value = [
            dict(song, videoId="aaaaaaaaaaa", artists=[dict(name="Other", id="UCo"), dict(name="Artist", id="UCartist")]),
            dict(song, videoId="bbbbbbbbbbb", title="Artist - Live", artists=[dict(name="Archive", id="UCarchive")]),
            dict(song, videoId="ccccccccccc", title="The artist way", artists=[dict(name="Someone", id="UCsomeone")])]
        last = music.catalogue(client, "section", continuation)["sections"][0]
        self.assertEqual([i["id"] for i in last["items"]], ["aaaaaaaaaaa", "bbbbbbbbbbb"])
        self.assertNotIn("more", last)

        for value in ("", "search:songs:", "artist:songs:UCartist:../a:Artist", "artist:albums:UCartist::Artist", "artist:songs:UCartist", "search:uploads:a", "albums:UCartist:x", "albums:MPADUC:../a",
                      "playlist:../a", "home:a:b"):
            self.assertEqual(music.endpoint(dict(kind="section", id=value))[0], 400)

    def test_names_the_performer(self):
        for title, name in (('Serge Gainsbourg "Pauvre Lola" | Archive INA', "Serge Gainsbourg"),
                            ("Le boomerang - Serge Gainsbourg", "Serge Gainsbourg"), ("Beyonce - Halo", "Beyoncé"),
                            ("Air - Kelly Watch the Stars", "Air"), ("Bonnie and Clyde (feat. Serge Gainsbourg)", "Serge Gainsbourg")):
            self.assertTrue(music.names_artist(title, name), title)
        for title, name in (("Stéphane Blet plays Serge Gainsbourg", "Serge Gainsbourg"), ("Hommage à Serge Gainsbourg", "Serge Gainsbourg"),
                            ("Serge Gainsbourg - La Javanaise (cover)", "Serge Gainsbourg"), ("Walking on air", "Air"),
                            ("J.S. Bach - Air", "Air"), ("Au suivant (Jacques Brel) - Iris", "Jacques Brel"),
                            ("Icare - Quand on n'a que l'amour - Jacques Brel", "Jacques Brel"),
                            ("Serge Gainsbourg Greatest Hits", "Serge Gainsbourg")):
            self.assertFalse(music.names_artist(title, name), title)
        self.assertFalse(music.names_artist("Jacques Brel - Amsterdam", "Jacques Brel", "Muriel Karaoké"))

    def test_invalid_queries(self):
        for kind, value in (("search", " "), ("album", "../path"), ("stream", "https://example.org"), ("no", "ok")):
            self.assertEqual(music.endpoint(dict(kind=kind, id=value))[0], 400)

    def test_does_not_relax_podcast_validation(self):
        with patch.object(relay, "video_info", return_value={"id":"abcdefghijk", "channel_id":"other", "duration":20}):
            self.assertNotEqual(relay.open_audio_stream("abcdefghijk", "expected")[0], 200)
            self.assertNotEqual(relay.open_audio_stream("abcdefghijk", None)[0], 200)


if __name__ == "__main__":
    unittest.main()
