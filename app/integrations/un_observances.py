"""Read upcoming observances from the official United Nations calendar."""

from __future__ import annotations

from datetime import date, timedelta
from html.parser import HTMLParser
import re
from urllib.error import URLError
from urllib.request import Request, urlopen
from urllib.parse import urljoin, urlparse


SOURCE_URL = "https://www.un.org/en/observances/list-days-weeks"
SOURCE_NAME = "United Nations"
_MONTHS = {
    name.casefold(): number
    for number, name in enumerate(
        ("January", "February", "March", "April", "May", "June", "July",
         "August", "September", "October", "November", "December"),
        start=1,
    )
}
_MONTHS.update({name[:3].casefold(): number for name, number in _MONTHS.items()})


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")


class _ObservanceParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.month = 0
        self.heading_level = 0
        self.heading_text = ""
        self.anchor_href = ""
        self.anchor_text = ""
        self.current: dict[str, str] | None = None
        self.events: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag in ("h2", "h3", "h4"):
            self.heading_level = int(tag[1])
            self.heading_text = ""
        if tag == "a":
            href = values.get("href") or ""
            path = urlparse(urljoin(SOURCE_URL, href)).path
            if "/en/observances/" in path and not path.endswith(("/list-days-weeks", "/international-days-and-weeks")):
                self._finish_event()
                self.anchor_href = href
                self.anchor_text = ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.anchor_href:
            title = " ".join(self.anchor_text.split())
            if title:
                self.current = {
                    "title": title,
                    "source_url": urljoin(SOURCE_URL, self.anchor_href),
                    "trailing_text": "",
                }
            self.anchor_href = ""
            self.anchor_text = ""
        if tag in ("h2", "h3", "h4") and self.heading_level:
            if self.heading_level <= 3:
                self._finish_event()
                month = _MONTHS.get(" ".join(self.heading_text.split()).casefold())
                if month:
                    self.month = month
            self.heading_level = 0

    def handle_data(self, data: str) -> None:
        if self.heading_level:
            self.heading_text += data
        elif self.anchor_href:
            self.anchor_text += data
        elif self.current:
            self.current["trailing_text"] += f" {data}"

    def _finish_event(self) -> None:
        if not self.current:
            return
        date_match = re.search(
            r"\b(\d{1,2})\s+([A-Za-z]+)\b",
            self.current["trailing_text"],
        )
        month = _MONTHS.get(date_match.group(2).casefold()) if date_match else self.month
        day = int(date_match.group(1)) if date_match else 0
        if not day:
            day_match = re.search(
                r"\b(\d{1,2})(?:\s*[-–]\s*\d{1,2})?\b",
                self.current["trailing_text"],
            )
            day = int(day_match.group(1)) if day_match else 0
        if month and 1 <= day <= 31:
            self.events.append({
                "title": self.current["title"],
                "source_url": self.current["source_url"],
                "month": str(month),
                "day": str(day),
            })
        self.current = None


def parse_observances(html: str, *, today: date | None = None) -> list[dict[str, str]]:
    reference = today or date.today()
    parser = _ObservanceParser()
    parser.feed(html)
    parser._finish_event()
    result: dict[str, dict[str, str]] = {}
    cutoff = reference + timedelta(days=366)
    for item in parser.events:
        month, day = int(item["month"]), int(item["day"])
        try:
            event_date = date(reference.year, month, day)
        except ValueError:
            continue
        if event_date < reference:
            event_date = date(reference.year + 1, month, day)
        if event_date > cutoff:
            continue
        source_url = item["source_url"]
        if urlparse(source_url).scheme != "https":
            continue
        key = f"un:{_slug(urlparse(source_url).path.rsplit('/', 1)[-1])}"
        result[key] = {
            "source_key": key,
            "title": item["title"],
            "event_date": event_date.isoformat(),
            "category": "International observance",
            "description": "Official United Nations observance; see the source page for details.",
            "source_url": source_url,
            "source_name": SOURCE_NAME,
        }
    return sorted(result.values(), key=lambda item: (item["event_date"], item["title"].casefold()))


def fetch_upcoming_observances(*, today: date | None = None) -> list[dict[str, str]]:
    request = Request(
        SOURCE_URL,
        headers={"User-Agent": "TSL-Workspace/1.0 (+international observances)"},
    )
    try:
        with urlopen(request, timeout=15) as response:
            if response.status != 200:
                raise RuntimeError(f"United Nations source returned HTTP {response.status}.")
            content_type = response.headers.get_content_type()
            if content_type not in ("text/html", "application/xhtml+xml"):
                raise RuntimeError("United Nations source returned an unexpected content type.")
            html = response.read(3_000_001)
    except (TimeoutError, URLError, OSError) as exc:
        raise RuntimeError("Could not reach the United Nations observance source.") from exc
    if len(html) > 3_000_000:
        raise RuntimeError("United Nations observance page exceeded the 3 MB safety limit.")
    items = parse_observances(html.decode("utf-8", errors="replace"), today=today)
    if not items:
        raise RuntimeError(
            "The United Nations page did not contain parseable upcoming observances; "
            "the existing calendar was left unchanged."
        )
    return items
