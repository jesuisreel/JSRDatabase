"""Refresh the Azur Lane EN patch image and maintenance heading without an X token."""

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import html
from io import BytesIO
import json
from pathlib import Path
import re
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from PIL import Image


ACCOUNT = "AzurLane_EN"
STATUS = "https://api.fxtwitter.com/2/status/{post_id}"
FEEDS = (
    f"https://fxtwitter.com/{ACCOUNT}/feed.xml?count=50",
    f"https://fixupx.com/{ACCOUNT}/feed.xml?count=50",
)
ROOT = Path(__file__).resolve().parents[2]
MAX_FEED_BYTES = 16 * 1024 * 1024
MAX_IMAGE_BYTES = 16 * 1024 * 1024
IMAGE_HOSTS = {"pbs.twimg.com", "pbs.fxtwitter.com"}
USER_AGENT = "JSRDatabase-patch-sync/2.0 (GitHub Actions)"
Image.MAX_IMAGE_PIXELS = 30_000_000
MAINTENANCE = re.compile(
    r"\bHeadquarters will carry out maintenance on\s+"
    r"(?P<month>\d{1,2})/(?P<day>\d{1,2}),?\s+"
    r"(?P<hour>\d{1,2}):(?P<minute>\d{2})\s*"
    r"(?P<period>[AP])\.?\s*M\.?\s*\(UTC\s*[-−](?P<offset>[78])\)",
    re.IGNORECASE,
)
HIGHLIGHTS = re.compile(r"\bHighlights of the upcoming version\b", re.IGNORECASE)
SECTION = re.compile(r'^    name: "Патчноут",\r?\n(?P<body>.*?)^    \],', re.M | re.S)
HEADING = re.compile(
    r'"Maintenance Notice [–-] (\d{1,2})/(\d{1,2}), [^"\r\n]+"'
)
STATE = re.compile(r"// 32 \| X patch: ([0-9]+) (\d{4}-\d{2}-\d{2})(?=\r?$)", re.M)
FEED_ERRORS = (OSError, ValueError, ElementTree.ParseError)


@dataclass(frozen=True)
class FeedItem:
    post_id: int
    text: str
    enclosure: str | None
    created_at: datetime | None


def collapse_text(value):
    return " ".join((value or "").split())


def plain_text(raw):
    text = html.unescape(raw or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return collapse_text(html.unescape(text))


def parse_timestamp(value):
    if not value:
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            result = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result


def parse_feed(payload):
    root = ElementTree.fromstring(payload)
    for item in root.findall(".//item"):
        link = item.findtext("link") or item.findtext("guid") or ""
        found = re.search(r"/status/([0-9]+)", link)
        if not found:
            continue
        text = plain_text(
            (item.findtext("title") or "") + " " + (item.findtext("description") or "")
        )
        enclosure_node = item.find("enclosure")
        enclosure = enclosure_node.get("url") if enclosure_node is not None else None
        yield FeedItem(
            post_id=int(found[1]),
            text=text,
            enclosure=enclosure,
            created_at=parse_timestamp(item.findtext("pubDate")),
        )


def fetch_bytes(url, limit, timeout, accept):
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
    with urlopen(request, timeout=timeout) as response:
        content = response.read(limit + 1)
    if len(content) > limit:
        raise ValueError(f"Response from {urlsplit(url).netloc} exceeds {limit} bytes.")
    return content


def recent_posts():
    errors = []
    for url in FEEDS:
        try:
            payload = fetch_bytes(url, MAX_FEED_BYTES, 30, "application/rss+xml, application/xml")
            items = list(parse_feed(payload))
            if items:
                return sorted(items, key=lambda item: item.post_id, reverse=True)
            errors.append(f"{urlsplit(url).netloc}: empty feed")
        except FEED_ERRORS as error:
            errors.append(f"{urlsplit(url).netloc}: {describe_error(error)}")
    raise RuntimeError("Could not load the public X feed. " + "; ".join(errors))


def describe_error(error):
    if isinstance(error, HTTPError):
        return f"HTTP {error.code}"
    return str(error) or type(error).__name__


def fetch_status(post_id):
    url = STATUS.format(post_id=post_id)
    payload = json.loads(fetch_bytes(url, 4 * 1024 * 1024, 30, "application/json"))
    if payload.get("code", 200) != 200:
        raise ValueError(f"FxTwitter returned code {payload.get('code')} for post {post_id}.")
    status = payload.get("status") or payload.get("tweet")
    if not isinstance(status, dict) or status.get("type") not in (None, "status"):
        return None
    return status


def nearby_date(reference, month, day):
    options = []
    for year in (reference.year - 1, reference.year, reference.year + 1):
        try:
            options.append(date(year, month, day))
        except ValueError:
            pass
    return min(options, key=lambda value: abs(value - reference)) if options else None


def candidate_from_status(status):
    author = (status.get("author") or {}).get("screen_name")
    if not author or author.casefold() != ACCOUNT.casefold():
        return None
    text = collapse_text(status.get("text"))
    match = MAINTENANCE.search(text)
    if not match or not HIGHLIGHTS.search(text):
        return None
    month, day, hour, minute = (int(match[key]) for key in ("month", "day", "hour", "minute"))
    if not 1 <= hour <= 12 or not 0 <= minute <= 59:
        return None
    created_timestamp = status.get("created_timestamp")
    post_time = (
        datetime.fromtimestamp(created_timestamp, timezone.utc)
        if isinstance(created_timestamp, (int, float))
        else parse_timestamp(status.get("created_at"))
    )
    if post_time is None:
        raise ValueError("Could not determine the publication time of the X post.")
    offset = int(match["offset"])
    local_day = post_time.astimezone(timezone(timedelta(hours=-offset))).date()
    maintenance_day = nearby_date(local_day, month, day)
    if maintenance_day is None or not -2 <= (maintenance_day - local_day).days <= 7:
        return None
    photos = [
        photo for photo in (status.get("media") or {}).get("photos", [])
        if photo.get("type") == "photo" and photo.get("url")
        and 0 < photo.get("width", 0) < photo.get("height", 0)
    ]
    if len(photos) != 1:
        raise ValueError(f'Post {status.get("id")} needs review: expected exactly one portrait photo.')
    photo = photos[0]
    period = match["period"].upper()
    clock = f"{hour}:{minute:02}" if minute else str(hour)
    title = f"Maintenance Notice – {month}/{day:02}, {clock} {period}.M (UTC-{offset})"
    return int(status["id"]), maintenance_day, title, photo["url"]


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
    if parsed.scheme != "https" or parsed.netloc not in IMAGE_HOSTS or not parsed.path.startswith("/media/"):
        raise ValueError("Unexpected X photo URL.")
    query = dict(parse_qsl(parsed.query))
    query["name"] = "orig"
    original_url = urlunsplit(parsed._replace(query=urlencode(query), fragment=""))
    return fetch_bytes(original_url, MAX_IMAGE_BYTES, 45, "image/jpeg, image/png, image/webp")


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


def find_latest_patch():
    for item in recent_posts():
        if "carry out maintenance" not in item.text.casefold():
            continue
        try:
            status = fetch_status(item.post_id)
        except FEED_ERRORS as error:
            raise RuntimeError(
                f"Could not inspect matching X post {item.post_id}: {describe_error(error)}"
            ) from error
        if status is None:
            continue
        candidate = candidate_from_status(status)
        if candidate:
            return candidate
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", action="store_true")
    args = parser.parse_args()
    latest = find_latest_patch()
    if latest is None:
        print("No recent matching patch post found in the public feed.")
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
