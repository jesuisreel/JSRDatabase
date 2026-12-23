from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

from PIL import Image

import update_patch as sync


ACCOUNT = "AzurLane_EN"
IMAGE_URL = "https://pbs.twimg.com/media/example.jpg"
PATCH_TEXT = (
    "Dear Commander, Headquarters will carry out maintenance on "
    "12/24, 12:00 A.M. (UTC-7) for approximately 6 hours. "
    "Highlights of the upcoming version are shown below."
)
CREATED_AT = datetime(2026, 12, 23, 17, tzinfo=timezone.utc)
BASE_DATA = (
    '    name: "Патчноут",\r\n'
    '    rows: [\r\n'
    '      ["", "", "", "", "", "Maintenance Notice – 12/16, 12 A.M (UTC-7)"],  // 32\r\n'
    '    ],\r\n'
)


def image_bytes(width, height, image_format="PNG"):
    output = BytesIO()
    Image.new("RGB", (width, height), (30, 100, 180)).save(output, image_format)
    return output.getvalue()


def status_payload(post_id="123", day="12/24", photos=None):
    if photos is None:
        photos = [{
            "type": "photo",
            "url": IMAGE_URL + "?format=jpg&name=small",
            "width": 1080,
            "height": 1920,
        }]
    return {
        "type": "status",
        "id": post_id,
        "created_at": "2026-12-23T17:00:00Z",
        "created_timestamp": int(CREATED_AT.timestamp()),
        "author": {"screen_name": ACCOUNT},
        "text": PATCH_TEXT.replace("12/24", day),
        "media": {"photos": photos},
    }


def fx_rss_payload(items):
    entries = []
    for post_id, title, description in items:
        entries.append(
            f"<item><title><![CDATA[{title}]]></title>"
            f"<description><![CDATA[{description}]]></description>"
            f"<link>https://x.com/{ACCOUNT}/status/{post_id}</link>"
            f"<guid>https://x.com/{ACCOUNT}/status/{post_id}</guid>"
            "<pubDate>Wed, 23 Dec 2026 17:00:00 GMT</pubDate>"
            f'<enclosure url="{IMAGE_URL}" type="image/jpeg"/>'
            "</item>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0">'
        "<channel><title>Azur Lane</title>" + "".join(entries) + "</channel></rss>"
    ).encode("utf-8")


def nitter_rss_payload():
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<channel><title>Azur Lane Official</title><item>"
        "<title><![CDATA[Headquarters will carry out maintenance]]></title>"
        "<description><![CDATA[<p>Dear Commander &amp; friends</p>"
        '<img src="/pic/enc/first.jpg">'
        '<img class="emoji" src="/emoji/smile.svg">'
        '<img src="/pic/second.png">]]></description>'
        "<dc:creator><![CDATA[@AzurLane_EN]]></dc:creator>"
        "<pubDate>Wed, 23 Dec 2026 17:00:00 GMT</pubDate>"
        "<guid>https://teapawt.org/AzurLane_EN/status/2132456789012345678</guid>"
        "<link>https://teapawt.org/AzurLane_EN/status/2132456789012345678</link>"
        "</item></channel></rss>"
    ).encode("utf-8")


def timeline_page(tweets):
    payload = {
        "props": {
            "pageProps": {
                "timeline": {
                    "entries": [{"content": {"tweet": tweet}} for tweet in tweets]
                }
            }
        }
    }
    return (
        '<html><script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(payload)
        + "</script></html>"
    )


def timeline_tweet(post_id="500", media_key="extended"):
    tweet = {
        "id_str": post_id,
        "created_at": "2026-12-23T17:00:00Z",
        "full_text": 'A &quot;quoted&quot; note',
        "user": {"screen_name": ACCOUNT},
    }
    photo = {
        "type": "photo",
        "media_url_https": IMAGE_URL,
        "width": 1080,
        "height": 1920,
    }
    if media_key == "extended":
        tweet["extended_entities"] = {"media": [photo]}
        tweet["entities"] = {"media": [{
            "type": "photo",
            "media_url_https": "https://pbs.twimg.com/media/fallback.jpg",
        }]}
    elif media_key == "entities":
        tweet["entities"] = {"media": [photo]}
    else:
        tweet["mediaDetails"] = [photo]
    return tweet


def patch_item(post_id=300, *, photos=(IMAGE_URL,), author=ACCOUNT,
               created_at=CREATED_AT, complete=True, text=PATCH_TEXT):
    return sync.FeedItem(
        post_id=post_id,
        text=text,
        created_at=created_at,
        photos=tuple(photos),
        author=author,
        complete=complete,
    )


class FeedTests(unittest.TestCase):
    def test_parse_nitter_rss_resolves_photos_and_ignores_emoji(self):
        items = list(sync.parse_feed(
            nitter_rss_payload(),
            complete=True,
            feed_url="https://teapawt.org/AzurLane_EN/rss",
        ))
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item.post_id, 2132456789012345678)
        self.assertEqual(item.text, "Dear Commander & friends")
        self.assertEqual(item.author, ACCOUNT)
        self.assertTrue(item.complete)
        self.assertEqual(item.created_at, CREATED_AT)
        self.assertEqual(item.photos, (
            "https://teapawt.org/pic/enc/first.jpg",
            "https://teapawt.org/pic/second.png",
        ))

    def test_parse_fx_rss_keeps_enclosure_without_author(self):
        payload = fx_rss_payload([
            ("100", "Maintenance &amp; update", "<p>Headquarters &amp; details</p>"),
        ])
        items = list(sync.parse_feed(payload))
        self.assertEqual(items[0].post_id, 100)
        self.assertEqual(items[0].text, "Maintenance & update Headquarters & details")
        self.assertEqual(items[0].photos, (IMAGE_URL,))
        self.assertIsNone(items[0].author)
        self.assertFalse(items[0].complete)

    def test_parse_timeline_supports_all_media_shapes_and_preserves_json(self):
        for media_key in ("extended", "entities", "details"):
            with self.subTest(media_key=media_key):
                items = sync.parse_syndication_timeline(
                    timeline_page([timeline_tweet(media_key=media_key)])
                )
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0].post_id, 500)
                self.assertEqual(items[0].text, 'A "quoted" note')
                self.assertEqual(items[0].author, ACCOUNT)
                self.assertTrue(items[0].complete)
                self.assertEqual(items[0].photos, (IMAGE_URL,))

    def test_parse_timeline_rejects_page_without_next_data(self):
        with self.assertRaisesRegex(ValueError, "timeline data"):
            sync.parse_syndication_timeline("<html><body>rate limited</body></html>")

    def test_recent_posts_sorts_and_falls_back_to_second_feed(self):
        payload = fx_rss_payload([("100", "older", "one"), ("200", "newer", "two")])
        with patch.object(
            sync, "fetch_bytes", side_effect=[OSError("offline"), payload]
        ) as fetch:
            items = sync.recent_posts()
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(fetch.call_args_list[1].args[0], sync.RSS_FEEDS[1])
        self.assertEqual([item.post_id for item in items], [200, 100])

    def test_recent_posts_falls_back_to_anonymous_syndication_timeline(self):
        page = timeline_page([timeline_tweet("600")]).encode("utf-8")

        def fake_fetch(url, *args, **kwargs):
            if url == sync.SYNDICATION_TIMELINE:
                return page
            raise OSError("RSS unavailable")

        with patch.object(sync, "fetch_bytes", side_effect=fake_fetch) as fetch:
            items = sync.recent_posts()
        self.assertEqual(items[0].post_id, 600)
        self.assertEqual(fetch.call_args_list[-1].args[0], sync.SYNDICATION_TIMELINE)
        self.assertEqual(fetch.call_count, len(sync.RSS_FEEDS) + 1)

    def test_recent_posts_reports_every_unavailable_source(self):
        with patch.object(sync, "fetch_bytes", side_effect=OSError("offline")):
            with self.assertRaisesRegex(
                RuntimeError, r"teapawt\.org.*syndication\.twitter\.com"
            ):
                sync.recent_posts()

    def test_parse_feed_rejects_invalid_xml(self):
        with self.assertRaises(ElementTree.ParseError):
            list(sync.parse_feed(b"<rss>"))

    def test_parse_timestamp_accepts_api_rss_and_millisecond_formats(self):
        self.assertEqual(sync.parse_timestamp("2026-12-23T17:00:00Z"), CREATED_AT)
        self.assertEqual(
            sync.parse_timestamp("Wed, 23 Dec 2026 17:00:00 GMT"), CREATED_AT
        )
        self.assertEqual(
            sync.parse_timestamp(int(CREATED_AT.timestamp() * 1000)), CREATED_AT
        )
        self.assertIsNone(sync.parse_timestamp("invalid"))


class CandidateTests(unittest.TestCase):
    def test_valid_values_produce_candidate(self):
        result = sync.candidate_from_values(
            123, PATCH_TEXT, ACCOUNT, CREATED_AT, (IMAGE_URL,)
        )
        self.assertEqual(result, (
            123,
            date(2026, 12, 24),
            "Maintenance Notice – 12/24, 12 A.M (UTC-7)",
            (IMAGE_URL,),
        ))

    def test_date_crosses_year_boundary(self):
        result = sync.candidate_from_values(
            123,
            PATCH_TEXT.replace("12/24", "1/01").replace("UTC-7", "UTC-8"),
            ACCOUNT,
            datetime(2026, 12, 31, 20, tzinfo=timezone.utc),
            (IMAGE_URL,),
        )
        self.assertEqual(result[1], date(2027, 1, 1))
        self.assertIn("UTC-8", result[2])

    def test_rejects_wrong_account_or_missing_exact_wording(self):
        self.assertIsNone(sync.candidate_from_values(
            123, PATCH_TEXT, "SomeoneElse", CREATED_AT, (IMAGE_URL,)
        ))
        unrelated = "Highlights of the upcoming version: maintenance is complete."
        self.assertIsNone(sync.candidate_from_values(
            123, unrelated, ACCOUNT, CREATED_AT, (IMAGE_URL,)
        ))

    def test_rejects_maintenance_outside_date_window(self):
        self.assertIsNone(sync.candidate_from_values(
            123, PATCH_TEXT.replace("12/24", "1/10"), ACCOUNT, CREATED_AT, ()
        ))
        self.assertIsNone(sync.candidate_from_values(
            123, PATCH_TEXT.replace("12/24", "12/20"), ACCOUNT, CREATED_AT, ()
        ))

    def test_missing_publication_time_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "publication time"):
            sync.candidate_from_values(123, PATCH_TEXT, ACCOUNT, None, ())


class ApiTests(unittest.TestCase):
    def test_fetch_fx_status_supports_status_and_tweet_containers(self):
        for container in ("status", "tweet"):
            with self.subTest(container=container):
                payload = {"code": 200, container: status_payload()}
                with patch.object(
                    sync, "fetch_bytes", return_value=json.dumps(payload).encode()
                ):
                    item = sync.fetch_fx_status(321)
                self.assertEqual(item.post_id, 123)
                self.assertEqual(item.author, ACCOUNT)
                self.assertEqual(item.photos, (IMAGE_URL + "?format=jpg&name=small",))
                self.assertEqual(item.created_at, CREATED_AT)

    def test_fetch_fx_status_rejects_an_error_code(self):
        with patch.object(
            sync, "fetch_bytes", return_value=b'{"code":404,"message":"not found"}'
        ):
            with self.assertRaisesRegex(ValueError, "code 404"):
                sync.fetch_fx_status(321)

    def test_fetch_status_falls_back_to_syndication_post_result(self):
        failed_fx = b'{"code":404,"message":"not found"}'
        syndication = {
            "__typename": "Tweet",
            "id_str": "321",
            "created_at": "2026-12-23T17:00:00Z",
            "user": {"screen_name": ACCOUNT},
            "text": PATCH_TEXT,
            "photos": [IMAGE_URL],
        }
        with patch.object(
            sync,
            "fetch_bytes",
            side_effect=[failed_fx, json.dumps(syndication).encode()],
        ) as fetch:
            item = sync.fetch_status(321)
        self.assertEqual(fetch.call_count, 2)
        self.assertIn("cdn.syndication.twimg.com/tweet-result?", fetch.call_args_list[1].args[0])
        self.assertEqual(item.post_id, 321)
        self.assertEqual(item.photos, (IMAGE_URL,))

    def test_fetch_status_skips_tombstones_and_reports_both_failures(self):
        tombstone = b'{"code":200,"status":{"type":"tombstone","reason":"deleted"}}'
        unavailable = b'{"__typename":"TweetUnavailable"}'
        with patch.object(sync, "fetch_bytes", side_effect=[tombstone, unavailable]):
            self.assertIsNone(sync.fetch_status(321))

        failed_fx = b'{"code":404,"message":"not found"}'
        with patch.object(
            sync, "fetch_bytes", side_effect=[failed_fx, OSError("offline")]
        ):
            with self.assertRaisesRegex(RuntimeError, "FxTwitter.*syndication"):
                sync.fetch_status(321)

    def test_download_photo_uses_original_pbs_image(self):
        with patch.object(sync, "fetch_bytes", return_value=b"image") as fetch:
            result = sync.download_photo(IMAGE_URL + "?format=jpg&name=small")
        self.assertEqual(result, b"image")
        requested = fetch.call_args.args[0]
        self.assertIn("format=jpg", requested)
        self.assertIn("name=orig", requested)

    def test_download_photo_upgrades_nitter_pic_urls(self):
        cases = {
            "https://teapawt.org/pic/abc.jpg?size=small": "https://teapawt.org/pic/orig/abc.jpg",
            "https://teapawt.org/pic/orig/abc.jpg": "https://teapawt.org/pic/orig/abc.jpg",
            "https://teapawt.org/pic/enc/abc.jpg": "https://teapawt.org/pic/orig/enc/abc.jpg",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                with patch.object(sync, "fetch_bytes", return_value=b"image") as fetch:
                    sync.download_photo(source)
                self.assertEqual(fetch.call_args.args[0], expected)

    def test_download_photo_rejects_http_and_unexpected_hosts_or_paths(self):
        for url in (
            "http://pbs.twimg.com/media/a.jpg",
            "https://example.com/media/a.jpg",
            "https://pbs.twimg.com/profile_images/a.jpg",
            "https://teapawt.org/emoji/a.svg",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                sync.download_photo(url)

    def test_download_patch_photo_uses_only_the_single_portrait(self):
        landscape = image_bytes(16, 8)
        portrait = image_bytes(8, 16)
        with patch.object(
            sync, "download_photo", side_effect=[landscape, portrait]
        ) as download:
            result = sync.download_patch_photo(("https://one", "https://two"))
        self.assertEqual(download.call_count, 2)
        with Image.open(BytesIO(result)) as photo:
            self.assertEqual((photo.format, photo.size), ("WEBP", (8, 16)))

    def test_download_patch_photo_rejects_missing_landscape_or_ambiguous_photos(self):
        landscape = image_bytes(16, 8)
        portrait = image_bytes(8, 16)
        scenarios = [
            ((), []),
            (("https://one",), [landscape]),
            (("https://one", "https://two"), [portrait, portrait]),
        ]
        for urls, downloads in scenarios:
            with self.subTest(urls=urls):
                with patch.object(sync, "download_photo", side_effect=downloads):
                    with self.assertRaises(ValueError):
                        sync.download_patch_photo(urls)


class FindLatestTests(unittest.TestCase):
    def test_complete_feed_item_with_photo_avoids_post_api(self):
        posts = [patch_item()]
        with patch.object(sync, "recent_posts", return_value=posts), \
                patch.object(sync, "fetch_status") as fetch:
            result = sync.find_latest_patch()
        fetch.assert_not_called()
        self.assertEqual(result[0], 300)
        self.assertEqual(result[3], (IMAGE_URL,))

    def test_complete_feed_item_without_photo_is_enriched_by_post_api(self):
        posts = [patch_item(photos=())]
        status = patch_item(post_id=300, photos=(IMAGE_URL,))
        with patch.object(sync, "recent_posts", return_value=posts), \
                patch.object(sync, "fetch_status", return_value=status) as fetch:
            result = sync.find_latest_patch()
        fetch.assert_called_once_with(300, CREATED_AT)
        self.assertEqual(result[3], (IMAGE_URL,))

    def test_incomplete_feed_item_is_read_from_post_api(self):
        posts = [patch_item(author=None, photos=(), complete=False)]
        status = patch_item(post_id=300)
        with patch.object(sync, "recent_posts", return_value=posts), \
                patch.object(sync, "fetch_status", return_value=status) as fetch:
            result = sync.find_latest_patch()
        fetch.assert_called_once_with(300, CREATED_AT)
        self.assertEqual(result[0], 300)

    def test_unrelated_feed_item_is_skipped_without_api_call(self):
        posts = [patch_item(text="Regular announcement")]
        with patch.object(sync, "recent_posts", return_value=posts), \
                patch.object(sync, "fetch_status") as fetch:
            self.assertIsNone(sync.find_latest_patch())
        fetch.assert_not_called()

    def test_matching_post_that_cannot_be_read_raises_clear_error(self):
        posts = [patch_item(author=None, complete=False)]
        with patch.object(sync, "recent_posts", return_value=posts), \
                patch.object(
                    sync, "fetch_status", side_effect=RuntimeError("FxTwitter: HTTP 500")
                ):
            with self.assertRaisesRegex(RuntimeError, "300.*HTTP 500"):
                sync.find_latest_patch()

    def test_matching_post_without_attached_photo_needs_review(self):
        posts = [patch_item(author=None, photos=(), complete=False)]
        status = patch_item(post_id=300, photos=())
        with patch.object(sync, "recent_posts", return_value=posts), \
                patch.object(sync, "fetch_status", return_value=status):
            with self.assertRaisesRegex(ValueError, "no attached photo"):
                sync.find_latest_patch()


class UpdateTests(unittest.TestCase):
    candidate = (
        123,
        date(2026, 12, 24),
        "Maintenance Notice – 12/24, 12 A.M (UTC-7)",
        (IMAGE_URL,),
    )

    def test_edit_stays_on_row_32_and_does_not_duplicate_or_roll_back(self):
        original = BASE_DATA
        today = date(2026, 12, 23)
        updated = sync.update_data(original, self.candidate, today)
        edits = [
            (before, after)
            for before, after in zip(original.splitlines(), updated.splitlines())
            if before != after
        ]
        self.assertEqual(len(edits), 1)
        self.assertIn("Maintenance Notice", edits[0][0])
        self.assertIn("Maintenance Notice – 12/24, 12 A.M (UTC-7)", edits[0][1])
        self.assertIn("// 32 | X patch: 123 2026-12-24", edits[0][1])
        self.assertEqual(sync.update_data(updated, self.candidate, today), updated)
        rollback = (124, date(2026, 12, 23), self.candidate[2], (IMAGE_URL,))
        self.assertEqual(sync.update_data(updated, rollback, today), updated)

    def test_newer_post_updates_maintenance_heading_and_id(self):
        updated = sync.update_data(BASE_DATA, self.candidate, date(2026, 12, 23))
        newer = (
            124,
            date(2026, 12, 25),
            "Maintenance Notice – 12/25, 1:30 A.M (UTC-7)",
            (IMAGE_URL,),
        )
        result = sync.update_data(updated, newer, date(2026, 12, 24))
        self.assertIn("12/25, 1:30 A.M", result)
        self.assertIn("// 32 | X patch: 124 2026-12-25", result)

    def test_requires_one_row_32_heading(self):
        malformed = '    name: "Патчноут",\n    rows: [],'
        with self.assertRaises(ValueError):
            sync.update_data(malformed, self.candidate, date(2026, 12, 23))


class MainTests(unittest.TestCase):
    candidate = (
        123,
        date(2026, 12, 24),
        "Maintenance Notice – 12/24, 12 A.M (UTC-7)",
        (IMAGE_URL,),
    )

    def setUp(self):
        self.webp = image_bytes(8, 16, "WEBP")
        self.original = BASE_DATA.encode("utf-8")

    def run_main(self, root, preview):
        argv = ["update_patch.py"] + (["--preview"] if preview else [])
        with patch.object(sync, "ROOT", root), \
                patch.object(sync, "find_latest_patch", return_value=self.candidate), \
                patch.object(sync, "download_patch_photo", return_value=self.webp) as download, \
                patch.object(sync, "datetime") as mock_time, \
                patch("sys.argv", argv):
            mock_time.now.return_value = datetime(2026, 12, 23, 17, tzinfo=timezone.utc)
            sync.main()
        return download

    def test_preview_does_not_write_and_update_replaces_site_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = root / "data.js"
            data.write_bytes(self.original)
            image = root / "images/patch/r7.webp"
            image.parent.mkdir(parents=True)
            image.write_bytes(b"previous image")

            download = self.run_main(root, preview=True)
            download.assert_called_once_with((IMAGE_URL,))
            self.assertEqual(data.read_bytes(), self.original)
            self.assertEqual(image.read_bytes(), b"previous image")

            self.run_main(root, preview=False)
            self.assertEqual(image.read_bytes(), self.webp)
            self.assertIn(b"// 32 | X patch: 123 2026-12-24", data.read_bytes())

    def test_as_webp_rejects_landscape_image(self):
        with self.assertRaisesRegex(ValueError, "portrait"):
            sync.as_webp(image_bytes(16, 8))


if __name__ == "__main__":
    unittest.main()
