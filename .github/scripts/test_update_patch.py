from datetime import date, datetime, timezone
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

import update_patch as sync


def example_post(post_id="123", day="12/24"):
    return {
        "id": post_id,
        "created_at": "2026-12-23T17:00:00Z",
        "text": "Dear Commander,",
        "note_tweet": {
            "text": f"Dear Commander,\nHeadquarters will carry out maintenance on {day}, "
                    "12:00 A.M. (UTC-7).\nHighlights of the upcoming version:"
        },
        "attachments": {"media_keys": ["one"]},
    }


IMAGE_URL = "https://pbs.twimg.com/media/example.jpg"
MEDIA = {"media_key": "one", "type": "photo", "width": 8, "height": 16, "url": IMAGE_URL}
BASE_DATA = (
    '    name: "Патчноут",\r\n'
    '    rows: [\r\n'
    '      ["", "", "", "", "", "Maintenance Notice – 12/16, 12 A.M (UTC-7)"],  // 32\r\n'
    '    ],\r\n'
)


class PatchSyncTests(unittest.TestCase):
    def test_selects_newest_matching_post(self):
        unrelated = dict(example_post("999"), note_tweet=None)
        payload = {
            "data": [example_post("122"), unrelated, example_post()],
            "includes": {"media": [MEDIA]},
        }
        result = next(sync.candidates(payload))
        self.assertEqual(result, (123, date(2026, 12, 24),
                                  "Maintenance Notice – 12/24, 12 A.M (UTC-7)", IMAGE_URL))

    def test_date_crosses_year_boundary(self):
        post = dict(example_post(day="1/01"), created_at="2026-12-31T20:00:00Z")
        result = next(sync.candidates({"data": [post], "includes": {"media": [MEDIA]}}))
        self.assertEqual(result[1], date(2027, 1, 1))

    def test_edit_stays_on_row_32_and_does_not_roll_back(self):
        original = BASE_DATA
        today = date(2026, 12, 23)
        candidate = (123, date(2026, 12, 24), "Maintenance Notice – 12/24, 12 A.M (UTC-7)", IMAGE_URL)
        updated = sync.update_data(original, candidate, today)
        edits = [(before, after) for before, after in zip(original.splitlines(), updated.splitlines())
                 if before != after]
        self.assertEqual(len(edits), 1)
        self.assertIn("Maintenance Notice", edits[0][0])
        self.assertIn("// 32 | X patch: 123 2026-12-24", edits[0][1])
        self.assertEqual(sync.update_data(updated, candidate, today), updated)
        rollback = (124, date(2026, 12, 23), candidate[2], IMAGE_URL)
        self.assertEqual(sync.update_data(updated, rollback, today), updated)

    def test_preview_and_update_with_mock_x(self):
        picture = BytesIO()
        Image.new("RGB", (8, 16)).save(picture, "PNG")
        payload = {"data": [example_post()], "includes": {"media": [MEDIA]}}
        original = BASE_DATA.encode("utf-8")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = root / "data.js"
            data.write_bytes(original)
            image = root / "images/patch/r7.webp"
            image.parent.mkdir(parents=True)
            image.write_bytes(b"previous image")
            with patch.object(sync, "ROOT", root), patch.dict(sync.os.environ, X_BEARER_TOKEN="test"), \
                    patch.object(sync, "datetime", wraps=datetime) as mock_time, \
                    patch.object(sync, "search_x", return_value=payload), \
                    patch.object(sync, "download_photo", return_value=picture.getvalue()):
                mock_time.now.return_value = datetime(2026, 12, 23, 17, tzinfo=timezone.utc)
                with patch("sys.argv", ["update_patch.py", "--preview"]):
                    sync.main()
                self.assertEqual(data.read_bytes(), original)
                self.assertEqual(image.read_bytes(), b"previous image")
                with patch("sys.argv", ["update_patch.py"]):
                    sync.main()
            with Image.open(image) as result:
                self.assertEqual((result.format, result.size), ("WEBP", (8, 16)))
            self.assertIn(b"// 32 | X patch: 123 2026-12-24", data.read_bytes())

    def test_missing_or_ambiguous_portrait_fails_safely(self):
        post = dict(example_post(), attachments={"media_keys": ["one", "two"]})
        with self.assertRaises(ValueError):
            next(sync.candidates({"data": [post]}))
        with self.assertRaises(ValueError):
            next(sync.candidates({"data": [post], "includes": {
                "media": [MEDIA, dict(MEDIA, media_key="two")]
            }}))


if __name__ == "__main__":
    unittest.main()
