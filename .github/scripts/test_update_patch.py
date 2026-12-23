from datetime import date, datetime, timezone
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

from PIL import Image

import update_patch as sync


def status_payload(post_id="123", day="12/24", photos=None):
    if photos is None:
        photos = [{
            "type": "photo",
            "url": "https://pbs.twimg.com/media/example.jpg?format=jpg&name=small",
            "width": 1080,
            "height": 1920,
        }]
    return {
        "type": "status",
        "id": post_id,
        "created_at": "2026-12-23T17:00:00Z",
        "created_timestamp": 1798045200,
        "author": {"screen_name": "AzurLane_EN"},
        "text": (
            "Dear Commander, Headquarters will carry out maintenance on "
            f"{day}, 12:00 A.M. (UTC-7). Highlights of the upcoming version:"
        ),
        "media": {"photos": photos},
    }


def rss_payload(items):
    entries = []
    for post_id, title, description in items:
        entries.append(
            f"<item><title><![CDATA[{title}]]></title>"
            f"<description><![CDATA[{description}]]></description>"
            f"<link>https://x.com/AzurLane_EN/status/{post_id}</link>"
            f"<guid>https://x.com/AzurLane_EN/status/{post_id}</guid>"
            "<pubDate>Wed, 23 Dec 2026 17:00:00 GMT</pubDate>"
            '<enclosure url="https://pbs.twimg.com/media/example.jpg" type="image/jpeg"/>'
            "</item>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0">'
        "<channel><title>Azur Lane</title>" + "".join(entries) + "</channel></rss>"
    ).encode("utf-8")


IMAGE_URL = "https://pbs.twimg.com/media/example.jpg"
BASE_DATA = (
    '    name: "Патчноут",\r\n'
    '    rows: [\r\n'
    '      ["", "", "", "", "", "Maintenance Notice – 12/16, 12 A.M (UTC-7)"],  // 32\r\n'
    '    ],\r\n'
)


class FeedTests(unittest.TestCase):
    def test_parse_feed_extracts_post_text_and_metadata(self):
        payload = rss_payload([
            ("100", "Title &amp; text", "<p>Headquarters &amp; details</p>"),
            ("101", "Second", "Description"),
        ])
        items = list(sync.parse_feed(payload))
        self.assertEqual([item.post_id for item in items], [100, 101])
        self.assertEqual(items[0].text, "Title & text Headquarters & details")
        self.assertEqual(items[0].enclosure, IMAGE_URL)
        self.assertEqual(items[0].created_at, datetime(2026, 12, 23, 17, tzinfo=timezone.utc))

    def test_recent_posts_sorts_and_falls_back_to_second_feed(self):
        payload = rss_payload([("100", "older", "one"), ("200", "newer", "two")])
        with patch.object(sync, "fetch_bytes", side_effect=[OSError("offline"), payload]) as fetch:
            items = sync.recent_posts()
        self.assertEqual(fetch.call_args_list[1].args[0], sync.FEEDS[1])
        self.assertEqual([item.post_id for item in items], [200, 100])

    def test_recent_posts_reports_both_feed_failures(self):
        with patch.object(sync, "fetch_bytes", side_effect=OSError("offline")):
            with self.assertRaisesRegex(RuntimeError, "fxtwitter.com.*fixupx.com"):
                sync.recent_posts()

    def test_parse_feed_rejects_invalid_xml(self):
        with self.assertRaises(ElementTree.ParseError):
            list(sync.parse_feed(b"<rss>"))

    def test_parse_timestamp_accepts_api_and_rss_formats(self):
        self.assertEqual(sync.parse_timestamp("2026-12-23T17:00:00Z"),
                         datetime(2026, 12, 23, 17, tzinfo=timezone.utc))
        self.assertEqual(sync.parse_timestamp("Wed, 23 Dec 2026 17:00:00 GMT"),
                         datetime(2026, 12, 23, 17, tzinfo=timezone.utc))
        self.assertIsNone(sync.parse_timestamp("invalid"))


class CandidateTests(unittest.TestCase):
    def test_valid_status_produces_candidate(self):
        result = sync.candidate_from_status(status_payload())
        self.assertEqual(
            result,
            (123, date(2026, 12, 24),
             "Maintenance Notice – 12/24, 12 A.M (UTC-7)",
             "https://pbs.twimg.com/media/example.jpg?format=jpg&name=small"),
        )

    def test_date_crosses_year_boundary(self):
        status = status_payload(day="1/01")
        status["created_at"] = "2026-12-31T20:00:00Z"
        status["created_timestamp"] = 1798747200
        status["text"] = status["text"].replace("(UTC-7)", "(UTC-8)")
        self.assertEqual(sync.candidate_from_status(status)[1], date(2027, 1, 1))

    def test_rejects_wrong_account_or_unrelated_text(self):
        other_account = status_payload()
        other_account["author"]["screen_name"] = "SomeoneElse"
        self.assertIsNone(sync.candidate_from_status(other_account))
        unrelated = status_payload()
        unrelated["text"] = "Highlights of the upcoming version: maintenance is complete."
        self.assertIsNone(sync.candidate_from_status(unrelated))

    def test_rejects_maintenance_more_than_seven_days_ahead(self):
        status = status_payload(day="1/10")
        status["created_at"] = "2026-12-20T17:00:00Z"
        self.assertIsNone(sync.candidate_from_status(status))

    def test_missing_landscape_or_ambiguous_portrait_requires_review(self):
        for photos in (
            [],
            [{"type": "photo", "url": IMAGE_URL, "width": 1920, "height": 1080}],
            [
                {"type": "photo", "url": IMAGE_URL, "width": 1080, "height": 1920},
                {"type": "photo", "url": IMAGE_URL + "?two", "width": 1080, "height": 1920},
            ],
        ):
            with self.subTest(photos=photos):
                with self.assertRaises(ValueError):
                    sync.candidate_from_status(status_payload(photos=photos))


class ApiTests(unittest.TestCase):
    def test_fetch_status_supports_v2_and_legacy_containers(self):
        payload = '{"code":200,"status":' + json.dumps(status_payload()) + '}'
        with patch.object(sync, "fetch_bytes", return_value=payload.encode()):
            status = sync.fetch_status(321)
        self.assertEqual(status["id"], "123")
        legacy = '{"code":200,"tweet":' + json.dumps(status_payload()) + '}'
        with patch.object(sync, "fetch_bytes", return_value=legacy.encode()):
            self.assertEqual(sync.fetch_status(321)["id"], "123")

    def test_fetch_status_rejects_api_error_and_skips_tombstone(self):
        with patch.object(sync, "fetch_bytes", return_value=b'{"code":404,"message":"not found"}'):
            with self.assertRaisesRegex(ValueError, "code 404"):
                sync.fetch_status(321)
        tombstone = b'{"code":200,"status":{"type":"tombstone","reason":"deleted"}}'
        with patch.object(sync, "fetch_bytes", return_value=tombstone):
            self.assertIsNone(sync.fetch_status(321))

    def test_find_latest_patch_skips_unrelated_feed_items(self):
        posts = [
            sync.FeedItem(400, "Regular announcement", None, None),
            sync.FeedItem(300, "Headquarters will carry out maintenance on 12/24", None, None),
        ]
        with patch.object(sync, "recent_posts", return_value=posts), \
                patch.object(sync, "fetch_status", return_value=status_payload("300")) as fetch:
            result = sync.find_latest_patch()
        fetch.assert_called_once_with(300)
        self.assertEqual(result[0], 300)

    def test_find_latest_patch_fails_if_matching_post_cannot_be_read(self):
        posts = [sync.FeedItem(300, "Headquarters will carry out maintenance", None, None)]
        with patch.object(sync, "recent_posts", return_value=posts), \
                patch.object(sync, "fetch_status", side_effect=OSError("timeout")):
            with self.assertRaisesRegex(RuntimeError, "300.*timeout"):
                sync.find_latest_patch()

    def test_find_latest_patch_returns_none_when_nothing_matches(self):
        posts = [sync.FeedItem(300, "Regular announcement", None, None)]
        with patch.object(sync, "recent_posts", return_value=posts), \
                patch.object(sync, "fetch_status") as fetch:
            self.assertIsNone(sync.find_latest_patch())
        fetch.assert_not_called()

    def test_download_photo_requests_original_and_rejects_other_hosts(self):
        with patch.object(sync, "fetch_bytes", return_value=b"image") as fetch:
            self.assertEqual(sync.download_photo(IMAGE_URL + "?format=jpg&name=small"), b"image")
        self.assertIn("name=orig", fetch.call_args.args[0])
        self.assertIn("format=jpg", fetch.call_args.args[0])
        for url in ("http://pbs.twimg.com/media/a.jpg", "https://example.com/media/a.jpg",
                    "https://pbs.twimg.com/profile_images/a.jpg"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                sync.download_photo(url)


class UpdateTests(unittest.TestCase):
    def test_edit_stays_on_row_32_and_does_not_roll_back(self):
        original = BASE_DATA
        today = date(2026, 12, 23)
        candidate = (123, date(2026, 12, 24),
                     "Maintenance Notice – 12/24, 12 A.M (UTC-7)", IMAGE_URL)
        updated = sync.update_data(original, candidate, today)
        edits = [(before, after) for before, after in zip(original.splitlines(), updated.splitlines())
                 if before != after]
        self.assertEqual(len(edits), 1)
        self.assertIn("Maintenance Notice", edits[0][0])
        self.assertIn("// 32 | X patch: 123 2026-12-24", edits[0][1])
        self.assertEqual(sync.update_data(updated, candidate, today), updated)
        rollback = (124, date(2026, 12, 23), candidate[2], IMAGE_URL)
        self.assertEqual(sync.update_data(updated, rollback, today), updated)

    def test_newer_post_can_replace_same_or_older_maintenance_date(self):
        candidate = (123, date(2026, 12, 24),
                     "Maintenance Notice – 12/24, 12 A.M (UTC-7)", IMAGE_URL)
        updated = sync.update_data(BASE_DATA, candidate, date(2026, 12, 23))
        newer = (124, date(2026, 12, 25),
                 "Maintenance Notice – 12/25, 1:30 A.M (UTC-7)", IMAGE_URL)
        result = sync.update_data(updated, newer, date(2026, 12, 24))
        self.assertIn("12/25, 1:30 A.M", result)
        self.assertIn("// 32 | X patch: 124 2026-12-25", result)

    def test_requires_one_row_32_heading(self):
        with self.assertRaises(ValueError):
            sync.update_data('    name: "Патчноут",\n    rows: [],', 
                             (123, date(2026, 12, 24), "Title", IMAGE_URL), date(2026, 12, 23))


class MainTests(unittest.TestCase):
    def setUp(self):
        picture = BytesIO()
        Image.new("RGB", (8, 16)).save(picture, "PNG")
        self.picture = picture.getvalue()
        self.original = BASE_DATA.encode("utf-8")

    def run_main(self, root, preview):
        candidate = (123, date(2026, 12, 24),
                     "Maintenance Notice – 12/24, 12 A.M (UTC-7)", IMAGE_URL)
        argv = ["update_patch.py"] + (["--preview"] if preview else [])
        with patch.object(sync, "ROOT", root), \
                patch.object(sync, "find_latest_patch", return_value=candidate), \
                patch.object(sync, "download_photo", return_value=self.picture), \
                patch.object(sync, "datetime") as mock_time, \
                patch("sys.argv", argv):
            mock_time.now.return_value = datetime(2026, 12, 23, 17, tzinfo=timezone.utc)
            sync.main()

    def test_preview_does_not_write_and_update_replaces_site_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = root / "data.js"
            data.write_bytes(self.original)
            image = root / "images/patch/r7.webp"
            image.parent.mkdir(parents=True)
            image.write_bytes(b"previous image")

            self.run_main(root, preview=True)
            self.assertEqual(data.read_bytes(), self.original)
            self.assertEqual(image.read_bytes(), b"previous image")

            self.run_main(root, preview=False)
            with Image.open(image) as result:
                self.assertEqual((result.format, result.size), ("WEBP", (8, 16)))
            self.assertIn(b"// 32 | X patch: 123 2026-12-24", data.read_bytes())

    def test_as_webp_rejects_landscape_image(self):
        picture = BytesIO()
        Image.new("RGB", (16, 8)).save(picture, "PNG")
        with self.assertRaises(ValueError):
            sync.as_webp(picture.getvalue())


if __name__ == "__main__":
    unittest.main()
