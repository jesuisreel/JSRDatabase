"""Refresh the Azur Lane EN patch image and maintenance heading from X."""

import argparse
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from PIL import Image


ACCOUNT = "AzurLane_EN"
SEARCH = "https://api.x.com/2/tweets/search/recent"
ROOT = Path(__file__).resolve().parents[2]
MAX_IMAGE_BYTES = 16 * 1024 * 1024
Image.MAX_IMAGE_PIXELS = 30_000_000
MAINTENANCE = re.compile(
    r"\bHeadquarters will carry out maintenance on\s+"
    r"(?P<month>\d{1,2})/(?P<day>\d{1,2}),?\s+"
    r"(?P<hour>\d{1,2}):(?P<minute>\d{2})\s*"
    r"(?P<period>[AP])\.?\s*M\.?\s*\(UTC\s*[-−](?P<offset>[78])\)",
    re.IGNORECASE,
)
SECTION = re.compile(r'^    name: "Патчноут",\r?\n(?P<body>.*?)^    \],', re.M | re.S)
HEADING = re.compile(
    r'"Maintenance Notice [–-] (\d{1,2})/(\d{1,2}), [^"\r\n]+"'
)
STATE = re.compile(r"// 32 \| X patch: ([0-9]+) (\d{4}-\d{2}-\d{2})(?=\r?$)", re.M)


def nearby_date(reference, month, day):
    options = []
    for year in (reference.year - 1, reference.year, reference.year + 1):
        try:
            options.append(date(year, month, day))
        except ValueError:
            pass
    return min(options, key=lambda value: abs(value - reference)) if options else None


def search_x(token):
    params = {
        "query": f'from:{ACCOUNT} "carry out maintenance" has:images -is:retweet -is:reply',
        "max_results": 10,
        "tweet.fields": "attachments,created_at,note_tweet",
        "expansions": "attachments.media_keys",
        "media.fields": "type,url,width,height",
    }
    request = Request(f"{SEARCH}?{urlencode(params)}", headers={"Authorization": f"Bearer {token}"})
    try:
        with urlopen(request, timeout=30) as response:
            return json.load(response)
    except HTTPError as error:
        hints = {
            401: "Check that X_BEARER_TOKEN contains a valid X app Bearer Token.",
            402: "Check the app's X API credit balance and spending limit.",
            403: "Check that the X app has access to Recent Search.",
            429: "Check the app's X API rate limits and retry later.",
        }
        hint = hints.get(error.code, "Check the X API status and retry later.")
        raise SystemExit(f"X Recent Search failed (HTTP {error.code}). {hint}") from None


def candidates(payload):
    photos = {item["media_key"]: item for item in payload.get("includes", {}).get("media", [])}
    for post in sorted(payload.get("data", []), key=lambda item: int(item["id"]), reverse=True):
        text = (post.get("note_tweet") or {}).get("text") or post["text"]
        text = " ".join(text.split())
        match = MAINTENANCE.search(text)
        if not match or not re.search(r"\bHighlights of the upcoming version\b", text, re.I):
            continue
        month, day, hour, minute = (int(match[key]) for key in ("month", "day", "hour", "minute"))
        if not 1 <= hour <= 12 or not 0 <= minute <= 59:
            continue
        offset = int(match["offset"])
        post_time = datetime.fromisoformat(post["created_at"])
        local_day = post_time.astimezone(timezone(timedelta(hours=-offset))).date()
        maintenance_day = nearby_date(local_day, month, day)
        if maintenance_day is None or not -2 <= (maintenance_day - local_day).days <= 7:
            continue
        media = [photos.get(key) for key in post.get("attachments", {}).get("media_keys", [])]
        photo = [item for item in media if item and item.get("type") == "photo" and item.get("url")
                 and 0 < item.get("width", 0) < item.get("height", 0)]
        if len(photo) != 1:
            raise ValueError(f'Post {post["id"]} needs review: expected exactly one portrait photo.')
        period = match["period"].upper()
        clock = f"{hour}:{minute:02}" if minute else str(hour)
        title = f"Maintenance Notice – {month}/{day:02}, {clock} {period}.M (UTC-{offset})"
        yield int(post["id"]), maintenance_day, title, photo[0]["url"]


def update_data(original, candidate, today):
    post_id, maintenance_day, title, _ = candidate
    section = SECTION.search(original)
    if not section:
        raise ValueError('Could not locate the "Патчноут" section in data.js.')
    body = section["body"]
    lines = body.splitlines(keepends=True)
    targets = [i for i, line in enumerate(lines) if HEADING.search(line) and re.search(r"// 32\b", line)]
    if len(targets) != 1:
        raise ValueError("Expected one maintenance heading in row 32 of data.js.")
    index = targets[0]
    line = lines[index]
    state = STATE.search(line)
    old_title = HEADING.search(line)
    if state:
        old_date = date.fromisoformat(state[2])
        if post_id <= int(state[1]):
            return original
    else:
        old_date = nearby_date(today, int(old_title[1]), int(old_title[2]))
    if old_date and maintenance_day < old_date:
        return original
    line = HEADING.sub(lambda _: json.dumps(title, ensure_ascii=False), line, count=1)
    line = re.sub(r"// 32[^\r\n]*", f"// 32 | X patch: {post_id} {maintenance_day}", line, count=1)
    lines[index] = line
    return original[:section.start("body")] + "".join(lines) + original[section.end("body"):]


def download_photo(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "pbs.twimg.com" or not parsed.path.startswith("/media/"):
        raise ValueError("Unexpected X photo URL.")
    query = dict(parse_qsl(parsed.query))
    query["name"] = "orig"
    original_url = urlunsplit(parsed._replace(query=urlencode(query), fragment=""))
    with urlopen(original_url, timeout=45) as response:
        return response.read(MAX_IMAGE_BYTES + 1)


def as_webp(content):
    if len(content) > MAX_IMAGE_BYTES:
        raise ValueError("Patch photo exceeds the size limit.")
    with Image.open(BytesIO(content), formats=("JPEG", "PNG", "WEBP")) as photo:
        width, height = photo.size
        if not 0 < width < height or width * height > Image.MAX_IMAGE_PIXELS:
            raise ValueError("Expected a portrait image within the pixel limit.")
        output = BytesIO()
        photo.convert("RGB").save(output, format="WEBP", quality=90, method=6)
        return output.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", action="store_true")
    args = parser.parse_args()
    token = os.getenv("X_BEARER_TOKEN")
    if not token:
        if os.getenv("GITHUB_EVENT_NAME") == "schedule":
            print("Skipping scheduled sync until repository secret X_BEARER_TOKEN is configured.")
            return
        raise SystemExit("Set the X_BEARER_TOKEN secret to enable patch sync.")
    latest = next(candidates(search_x(token)), None)
    if latest is None:
        print("No recent matching patch post found.")
        return
    path = ROOT / "data.js"
    original = path.read_bytes().decode("utf-8")
    updated = update_data(original, latest, datetime.now(timezone(timedelta(hours=-7))).date())
    if updated == original:
        print(f"The site already has this patch or a newer one: https://x.com/{ACCOUNT}/status/{latest[0]}")
        if not args.preview:
            return
    webp = as_webp(download_photo(latest[3]))
    print(f"{latest[2]} | https://x.com/{ACCOUNT}/status/{latest[0]} | {len(webp)} bytes (WebP)")
    if not args.preview:
        (ROOT / "images/patch/r7.webp").write_bytes(webp)
        path.write_bytes(updated.encode("utf-8"))


if __name__ == "__main__":
    main()
