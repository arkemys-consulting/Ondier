"""Regression checks for YouTube channel catalogues."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import podcast_youtube_audio as youtube


class ChannelCatalogueTests(unittest.TestCase):
    def test_scheduled_upload_does_not_break_the_catalogue_and_appears_after_release(self):
        channel = "UC" + "a" * 22
        scheduled = {
            "id": "a" * 11,
            "snippet": {"channelId": channel, "title": "Premiere", "liveBroadcastContent": "upcoming",
                        "publishedAt": "2026-11-17T10:00:00Z"},
            "status": {"privacyStatus": "public"},
            "contentDetails": {},
        }
        published = {
            **scheduled,
            "id": "b" * 11,
            "snippet": {**scheduled["snippet"], "title": "Interview", "liveBroadcastContent": "none",
                        "publishedAt": "2026-11-16T10:00:00Z"},
            "contentDetails": {"duration": "PT23M"},
        }
        incomplete = {**published, "id": "c" * 11, "contentDetails": {}}
        responses = {
            "channels": {"items": [{"snippet": {"title": "Bookshop"}, "contentDetails": {
                "relatedPlaylists": {"uploads": "uploads"}
            }}]},
            "playlistItems": {"items": [{"contentDetails": {"videoId": item["id"]}}
                                       for item in (scheduled, published, incomplete)]},
            "videos": {"items": [scheduled, published, incomplete]},
        }

        with patch.object(youtube.podcast_videos, "key_at", return_value="test"), \
             patch.object(youtube, "api", side_effect=lambda key, resource, **params: responses[resource]):
            initial = youtube.refresh(channel, {}, 1_800_000_000)
            self.assertEqual([published["id"]], [item["youtubeAudioID"] for item in initial["feed"]["episodes"]])
            scheduled["snippet"]["liveBroadcastContent"] = "none"
            scheduled["contentDetails"]["duration"] = "PT30M"
            refreshed = youtube.refresh(channel, initial, 1_800_003_600)

        self.assertEqual([scheduled["id"], published["id"]],
                         [item["youtubeAudioID"] for item in refreshed["feed"]["episodes"]])
        self.assertEqual(initial["feed"]["episodes"][0]["id"], refreshed["feed"]["episodes"][1]["id"])


    def test_preview_reads_one_page_without_replacing_the_full_catalogue(self):
        channel = "UC" + "a" * 22
        latest, older = "a" * 11, "b" * 11
        calls = []

        def api(key, resource, **params):
            calls.append(resource)
            if resource == "channels":
                return {"items": [{"snippet": {"title": "Bookshop"}, "contentDetails": {
                    "relatedPlaylists": {"uploads": "uploads"}
                }}]}
            if resource == "playlistItems":
                if params.get("pageToken"):
                    return {"items": [{"contentDetails": {"videoId": older}}]}
                return {"nextPageToken": "older", "items": [{"contentDetails": {"videoId": latest}}]}
            video = params["id"]
            return {"items": [{
                "id": video,
                "snippet": {"channelId": channel, "title": video, "liveBroadcastContent": "none",
                            "publishedAt": "2026-11-17T10:00:00Z" if video == latest else "2026-11-16T10:00:00Z"},
                "status": {"privacyStatus": "public"},
                "contentDetails": {"duration": "PT23M"},
            }]}

        with TemporaryDirectory() as directory, \
             patch.object(youtube.podcasts, "ROOT", Path(directory)), \
             patch.object(youtube.podcast_videos, "key_at", return_value="test"), \
             patch.object(youtube, "api", side_effect=api):
            cache_path = Path(directory) / "youtube-audio" / (channel + ".json")
            status, feed = youtube.preview(channel)
            self.assertEqual(status, 200)
            self.assertEqual([episode["youtubeAudioID"] for episode in feed["episodes"]], [latest])
            self.assertEqual(calls, ["channels", "playlistItems", "videos"])
            self.assertFalse(cache_path.exists())

            status, full = youtube.endpoint(channel)
            self.assertEqual(status, 200)
            self.assertEqual([episode["youtubeAudioID"] for episode in full["episodes"]], [latest, older])
            cache = json.loads(cache_path.read_text())
            cache["checkedAt"] = 0
            cache_path.write_text(json.dumps(cache))
            calls.clear()
            # A full rebuild for this channel must not delay a cached preview.
            with youtube.LOCKS[hash(channel) % len(youtube.LOCKS)]:
                self.assertEqual(youtube.preview(channel), (200, full))
            self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
