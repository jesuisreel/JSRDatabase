"""Refresh the Azur Lane EN patch image and maintenance heading without an X token."""

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import html
from io import BytesIO
import json
import math
from pathlib import Path
import re
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from PIL import Image


ACCOUNT = "AzurLane_EN"
NITTER_HOSTS = (
    "teapawt.org",
    "teapawt.net",
    "teapaw.org",
    "xitter.cf",
    "xitter.gq",
    "nitter.gq",
    "nitter.cf",
    "xcopy.uk",
    "nitter.netbub.com",
    "ruf.st",
    "nitter.mizuki.st",
)
TWITTER_IMAGE_HOSTS = {"pbs.twimg.com", "pbs.fxtwitter.com"}
NITTER_FEEDS = tuple(f"https://{host}/{ACCOUNT}/rss" for host in NITTER_HOSTS)
FX_FEEDS = (
    f"https://fxtwitter.com/{ACCOUNT}/feed.xml?count=50",
    f"https://fixupx.com/{ACCOUNT}/feed.xml?count=50",
)
RSS_FEEDS = NITTER_FEEDS + FX_FEEDS
FX_STATUS = "https://api.fxtwitter.com/2/status/{post_id}"
SYNDICATION_TWEET = "https://cdn.syndication.twimg.com/tweet-result"
SYNDICATION_TIMELINE = (
    f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{ACCOUNT}?lang=en"
)
ROOT = Path(__file__).resolve().parents[2]
MAX_FEED_BYTES = 16 * 1024 * 1024
MAX_IMAGE_BYTES = 16 * 1024 * 1024
USER_AGENT = "JSRDatabase-patch-sync/3.0 (GitHub Actions)"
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
FEED_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    ElementTree.ParseError,
    json.JSONDecodeError,
)


@dataclass(frozen=True)
class FeedItem:
    post_id: int
    text: str
    created_at: datetime | None
    photos: tuple[str, ...] = ()
    author: str | None = None
    complete: bool = False


def collapse_text(value):
    return " ".join((value or "").split())


def html_text(raw):
    text = re.sub(r"<[^>]+>", " ", html.unescape(raw or ""))
    return collapse_text(html.unescape(text))


def plain_text(raw):
    text = html.unescape(raw or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return collapse_text(html.unescape(text))


def is_photo_url(url):
    parsed = urlsplit(url)
    host = (parsed.hostname or "").casefold()
    if parsed.scheme != "https":
        return False
    if host in TWITTER_IMAGE_HOSTS and parsed.path.startswith("/media/"):
        return True
    return host in NITTER_HOSTS and parsed.path.startswith("/pic/")


def html_image_urls(raw, base_url=None):
    pattern = r'<img\b[^>]*\bsrc\s*=\s*["\']([^"\']+)["\']'
    urls = []
    for value in re.findall(pattern, raw or "", re.IGNORECASE):
        resolved = urljoin(base_url, html.unescape(value)) if base_url else html.unescape(value)
        if resolved not in urls and is_photo_url(resolved):
            urls.append(resolved)
    return tuple(urls)


def parse_timestamp(value):
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        if value > 10_000_000_000:
            value = value / 1000
        return datetime.fromtimestamp(value, timezone.utc)
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        try:
            result = parsedate_to_datetime(str(value))
        except (TypeError, ValueError):
            return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result


def element_text(item, local_name):
    for node in item:
        if node.tag.rsplit("}", 1)[-1].casefold() == local_name.casefold():
            return node.text
    return None


def parse_feed(payload, complete=False, feed_url=None):
    root = ElementTree.fromstring(payload)
    for item in root.findall(".//item"):
        link = item.findtext("link") or item.findtext("guid") or ""
        found = re.search(r"/status/([0-9]+)", link)
        if not found:
            continue
        raw_title = item.findtext("title") or ""
        raw_description = item.findtext("description") or ""
        creator = collapse_text(element_text(item, "creator"))
        author = creator.lstrip("@") if creator else None
        description_text = html_text(raw_description)
        if author and description_text:
            text = description_text
        else:
            text = plain_text(raw_title + " " + raw_description)
        photos = list(html_image_urls(raw_description, feed_url))
        enclosure = item.find("enclosure")
        enclosure_url = enclosure.get("url") if enclosure is not None else None
        if enclosure_url and feed_url:
            enclosure_url = urljoin(feed_url, enclosure_url)
        if enclosure_url and is_photo_url(enclosure_url) and enclosure_url not in photos:
            photos.append(enclosure_url)
        created_at = parse_timestamp(item.findtext("pubDate"))
        yield FeedItem(
            post_id=int(found[1]),
            text=text,
            created_at=created_at,
            photos=tuple(photos),
            author=author,
            complete=complete and bool(author and created_at),
        )


def source_name(url):
    return urlsplit(url).netloc


def describe_error(error):
    if isinstance(error, HTTPError):
        return f"HTTP {error.code}"
    return str(error) or type(error).__name__


def fetch_bytes(url, limit, timeout, accept):
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
    with urlopen(request, timeout=timeout) as response:
        content = response.read(limit + 1)
    if len(content) > limit:
        raise ValueError(f"Response from {source_name(url)} exceeds {limit} bytes.")
    return content


def extract_photos_from_media(media_items):
    photos = []
    for photo in media_items or []:
        if not isinstance(photo, dict) or photo.get("type") not in (None, "photo"):
            continue
        url = photo.get("media_url_https") or photo.get("url")
        if url and url not in photos:
            photos.append(url)
    return tuple(photos)


def parse_syndication_timeline(page):
    match = re.search(
        r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        page,
        re.DOTALL | re.IGNORECASE,
    )
    if not match:
        raise ValueError("X syndication page did not contain timeline data.")
    payload = json.loads(match.group(1))
    if not isinstance(payload, dict):
        raise ValueError("X syndication page contained invalid timeline data.")
    page_props = (payload.get("props") or {}).get("pageProps") or {}
    timeline = page_props.get("timeline") or {}
    entries = timeline.get("entries") or []
    items = []
    for entry in entries:
        tweet = ((entry.get("content") or {}).get("tweet")) or {}
        if not isinstance(tweet, dict) or not tweet:
            continue
        post_id = tweet.get("id_str") or tweet.get("id")
        if not post_id or not str(post_id).isdigit():
            continue
        user = tweet.get("user") or {}
        extended = tweet.get("extended_entities") or {}
        entities = tweet.get("entities") or {}
        media = extended.get("media") or entities.get("media") or tweet.get("mediaDetails") or []
        created_at = parse_timestamp(tweet.get("created_at"))
        author = user.get("screen_name")
        items.append(
            FeedItem(
                post_id=int(post_id),
                text=plain_text(tweet.get("full_text") or tweet.get("text")),
                created_at=created_at,
                photos=extract_photos_from_media(media),
                author=author,
                complete=bool(author and created_at),
            )
        )
    return items


def fetch_syndication_timeline():
    payload = fetch_bytes(
        SYNDICATION_TIMELINE, MAX_FEED_BYTES, 25, "text/html, application/xhtml+xml"
    )
    page = payload.decode("utf-8", errors="replace")
    return parse_syndication_timeline(page)


def recent_posts():
    errors = []
    for url in RSS_FEEDS:
        try:
            payload = fetch_bytes(
                url, MAX_FEED_BYTES, 20, "application/rss+xml, application/xml, text/xml"
            )
            items = list(
                parse_feed(
                    payload,
                    complete=source_name(url) in NITTER_HOSTS,
                    feed_url=url,
                )
            )
            if items:
                return sorted(items, key=lambda item: item.post_id, reverse=True)
            errors.append(f"{source_name(url)}: empty feed")
        except FEED_ERRORS as error:
            errors.append(f"{source_name(url)}: {describe_error(error)}")
    try:
        items = fetch_syndication_timeline()
        if items:
            return sorted(items, key=lambda item: item.post_id, reverse=True)
        errors.append("syndication.twitter.com: empty timeline")
    except FEED_ERRORS as error:
        errors.append(f"syndication.twitter.com: {describe_error(error)}")
    raise RuntimeError("Could not load any public X source. " + "; ".join(errors))


def syndication_token(post_id):
    value = (float(post_id) / 1e15) * math.pi
    whole = int(value)
    fraction = value - whole
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    whole_digits = []
    while whole:
        whole, remainder = divmod(whole, 36)
        whole_digits.append(digits[remainder])
    result = "".join(reversed(whole_digits)) or "0"
    if fraction:
        tails = []
        for _ in range(25):
            fraction *= 36
            digit = int(fraction)
            tails.append(digits[min(digit, 35)])
            fraction -= digit
        result += "." + "".join(tails)
    return result.replace(".", "").replace("0", "")


def fetch_fx_status(post_id, fallback_time=None):
    url = FX_STATUS.format(post_id=post_id)
    payload = json.loads(fetch_bytes(url, 4 * 1024 * 1024, 20, "application/json"))
    if payload.get("code", 200) != 200:
        raise ValueError(f"FxTwitter returned code {payload.get('code')} for post {post_id}.")
    status = payload.get("status") or payload.get("tweet")
    if not isinstance(status, dict) or status.get("type") not in (None, "status"):
        return None
    author = (status.get("author") or {}).get("screen_name")
    photos = extract_photos_from_media((status.get("media") or {}).get("photos"))
    created_at = parse_timestamp(status.get("created_timestamp")) or parse_timestamp(
        status.get("created_at")
    ) or fallback_time
    return FeedItem(
        post_id=int(status.get("id") or post_id),
        text=collapse_text(status.get("text")),
        created_at=created_at,
        photos=photos,
        author=author,
        complete=bool(author and created_at),
    )


def syndication_result_photos(payload):
    photos = []
    candidates = payload.get("mediaDetails") or payload.get("photos") or []
    for photo in candidates:
        if isinstance(photo, str):
            url = photo
        elif isinstance(photo, dict) and photo.get("type") in (None, "photo"):
            url = photo.get("media_url_https") or photo.get("url")
        else:
            continue
        if url and url not in photos:
            photos.append(url)
    return tuple(photos)


def fetch_syndication_status(post_id, fallback_time=None):
    query = urlencode({"id": post_id, "lang": "en", "token": syndication_token(post_id)})
    payload = json.loads(
        fetch_bytes(f"{SYNDICATION_TWEET}?{query}", 4 * 1024 * 1024, 20, "application/json")
    )
    if not isinstance(payload, dict) or payload.get("__typename") != "Tweet":
        return None
    author = (payload.get("user") or {}).get("screen_name")
    created_at = parse_timestamp(payload.get("created_at")) or fallback_time
    return FeedItem(
        post_id=int(payload.get("id_str") or payload.get("id") or post_id),
        text=plain_text(payload.get("text")),
        created_at=created_at,
        photos=syndication_result_photos(payload),
        author=author,
        complete=bool(author and created_at),
    )


def fetch_status(post_id, fallback_time=None):
    errors = []
    loaders = (
        ("FxTwitter", fetch_fx_status),
        ("cdn.syndication.twimg.com", fetch_syndication_status),
    )
    for source, loader in loaders:
        try:
            item = loader(post_id, fallback_time)
        except FEED_ERRORS as error:
            errors.append(f"{source}: {describe_error(error)}")
            continue
        if item is not None:
            return item
    if errors:
        raise RuntimeError("Could not read X post. " + "; ".join(errors))
    return None


def nearby_date(reference, month, day):
    options = []
    for year in (reference.year - 1, reference.year, reference.year + 1):
        try:
            options.append(date(year, month, day))
        except ValueError:
            pass
    return min(options, key=lambda value: abs(value - reference)) if options else None


def candidate_from_values(post_id, text, author, created_at, photos):
    if not author or author.casefold() != ACCOUNT.casefold():
        return None
    normalized = collapse_text(text)
    match = MAINTENANCE.search(normalized)
    if not match or not HIGHLIGHTS.search(normalized):
        return None
    month, day, hour, minute = (
        int(match[key]) for key in ("month", "day", "hour", "minute")
    )
    if not 1 <= hour <= 12 or not 0 <= minute <= 59:
        return None
    if created_at is None:
        raise ValueError("Could not determine the publication time of the X post.")
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    offset = int(match["offset"])
    local_day = created_at.astimezone(timezone(timedelta(hours=-offset))).date()
    maintenance_day = nearby_date(local_day, month, day)
    if maintenance_day is None or not -2 <= (maintenance_day - local_day).days <= 7:
        return None
    period = match["period"].upper()
    clock = f"{hour}:{minute:02}" if minute else str(hour)
    title = f"Maintenance Notice – {month}/{day:02}, {clock} {period}.M (UTC-{offset})"
    return int(post_id), maintenance_day, title, tuple(photos)


def candidate_from_item(item):
    return candidate_from_values(
        item.post_id, item.text, item.author, item.created_at, item.photos
    )


def update_data(original, candidate, today):
    post_id, maintenance_day, title, _ = candidate
    section = SECTION.search(original)
    if not section:
        raise ValueError('Could not locate the "Патчноут" section in data.js.')
    body = section["body"]
    lines = body.splitlines(keepends=True)
    targets = [
        i for i, line in enumerate(lines)
        if HEADING.search(line) and re.search(r"// 32\b", line)
    ]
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
    line = re.sub(
        r"// 32[^\r\n]*",
        f"// 32 | X patch: {post_id} {maintenance_day}",
        line,
        count=1,
    )
    lines[index] = line
    return original[:section.start("body")] + "".join(lines) + original[section.end("body"):]


def download_photo(url):
    parsed = urlsplit(url)
    host = (parsed.hostname or "").casefold()
    if parsed.scheme != "https":
        raise ValueError("Unexpected X photo URL.")
    if host in TWITTER_IMAGE_HOSTS and parsed.path.startswith("/media/"):
        query = dict(parse_qsl(parsed.query))
        query["name"] = "orig"
        original_url = urlunsplit(
            parsed._replace(query=urlencode(query), fragment="")
        )
    elif host in NITTER_HOSTS and parsed.path.startswith("/pic/"):
        path = parsed.path
        if path.startswith("/pic/enc/"):
            path = "/pic/orig/enc/" + path[len("/pic/enc/"):]
        elif not path.startswith("/pic/orig/"):
            path = "/pic/orig/" + path[len("/pic/"):]
        original_url = urlunsplit(parsed._replace(path=path, query="", fragment=""))
    else:
        raise ValueError("Unexpected X photo URL.")
    return fetch_bytes(
        original_url, MAX_IMAGE_BYTES, 45, "image/jpeg, image/png, image/webp"
    )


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


def download_patch_photo(urls):
    if not urls:
        raise ValueError("The matching X post has no attached photo.")
    portraits = []
    for url in urls:
        content = download_photo(url)
        with Image.open(
            BytesIO(content), formats=("JPEG", "PNG", "WEBP")
        ) as photo:
            width, height = photo.size
            if width * height > Image.MAX_IMAGE_PIXELS:
                raise ValueError("X photo exceeds the pixel limit.")
            if 0 < width < height:
                portraits.append(content)
    if len(portraits) != 1:
        raise ValueError(
            f"Expected exactly one portrait photo, found {len(portraits)}."
        )
    return as_webp(portraits[0])


def find_latest_patch():
    for item in recent_posts():
        if "carry out maintenance" not in item.text.casefold():
            continue
        if item.author and item.author.casefold() != ACCOUNT.casefold():
            continue
        if item.complete and item.author:
            candidate = candidate_from_item(item)
            if candidate is None:
                continue
            if candidate[3]:
                return candidate
            try:
                status = fetch_status(item.post_id, item.created_at)
            except RuntimeError as error:
                raise RuntimeError(
                    f"Matching post {item.post_id} has no photo in RSS "
                    f"and could not be read directly: {describe_error(error)}"
                ) from error
            if status and status.photos:
                enriched = candidate_from_item(status)
                if enriched and enriched[3]:
                    return enriched
            raise ValueError(
                f"Post {item.post_id} needs review: no attached photo was found."
            )
        try:
            status = fetch_status(item.post_id, item.created_at)
        except RuntimeError as error:
            raise RuntimeError(
                f"Could not inspect matching X post {item.post_id}: {describe_error(error)}"
            ) from error
        if status is None:
            continue
        candidate = candidate_from_item(status)
        if candidate:
            if not candidate[3]:
                raise ValueError(
                    f"Post {item.post_id} needs review: no attached photo was found."
                )
            return candidate
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", action="store_true")
    args = parser.parse_args()
    latest = find_latest_patch()
    if latest is None:
        print("No recent matching patch post found in the public X sources.")
        return
    path = ROOT / "data.js"
    original = path.read_bytes().decode("utf-8")
    updated = update_data(
        original,
        latest,
        datetime.now(timezone(timedelta(hours=-7))).date(),
    )
    if updated == original:
        print(
            f"The site already has this patch or a newer one: "
            f"https://x.com/{ACCOUNT}/status/{latest[0]}"
        )
        if not args.preview:
            return
    webp = download_patch_photo(latest[3])
    print(
        f"{latest[2]} | https://x.com/{ACCOUNT}/status/{latest[0]} | "
        f"{len(webp)} bytes (WebP)"
    )
    if not args.preview:
        (ROOT / "images/patch/r7.webp").write_bytes(webp)
        path.write_bytes(updated.encode("utf-8"))


if __name__ == "__main__":
    main()
