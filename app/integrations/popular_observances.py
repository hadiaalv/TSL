"""Read upcoming popular observances from Days Of The Year month pages."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from html.parser import HTMLParser
import re
from urllib.error import URLError
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen


SOURCE_NAME = "Days Of The Year"
SOURCE_URL = "https://www.daysoftheyear.com/"
SOURCE_HOST = urlparse(SOURCE_URL).hostname
_MAX_PAGE_BYTES = 3_000_000
_MONTHS = (
    "jan", "feb", "mar", "apr", "may", "jun",
    "jul", "aug", "sep", "oct", "nov", "dec",
)
_MONTH_NAMES = {
    name.casefold(): index
    for index, name in enumerate(
        (
            "January", "February", "March", "April", "May", "June",
            "July", "August", "September", "October", "November", "December",
        ),
        start=1,
    )
}
_DATE_PATTERN = re.compile(
    r"\b("
    + "|".join(_MONTH_NAMES)
    + r")\s+(\d{1,2})(?:st|nd|rd|th)?\b",
    re.IGNORECASE,
)


class _MonthParser(HTMLParser):
    def __init__(self, *, month: int, year: int) -> None:
        super().__init__(convert_charrefs=True)
        self.month = month
        self.year = year
        self.context = ""
        self.anchor_href = ""
        self.anchor_text = ""
        self.current: dict[str, str] | None = None
        self.events: dict[str, dict[str, str]] = {}
        self.ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag in ("script", "style", "noscript"):
            self.ignored_depth += 1
            return
        if tag != "a":
            return
        href = urljoin(SOURCE_URL, values.get("href") or "")
        path_parts = [part for part in urlparse(href).path.split("/") if part]
        parsed_url = urlparse(href)
        if (
            len(path_parts) == 2
            and path_parts[0] == "days"
            and parsed_url.scheme == "https"
            and parsed_url.hostname == SOURCE_HOST
        ):
            self._finish_current()
            self.anchor_href = href
            self.anchor_text = ""

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript") and self.ignored_depth:
            self.ignored_depth -= 1
            return
        if tag != "a" or not self.anchor_href:
            return

        title = " ".join(self.anchor_text.split())
        match = list(_DATE_PATTERN.finditer(self.context[-1200:]))
        if title and match:
            event_date_match = match[-1]
            month = _MONTH_NAMES[event_date_match.group(1).casefold()]
            day = int(event_date_match.group(2))
            if month == self.month:
                try:
                    event_date = date(self.year, month, day)
                except ValueError:
                    event_date = None
                if event_date:
                    slug = urlparse(self.anchor_href).path.strip("/").split("/")[-1]
                    self.current = {
                        "source_key": f"doty:{slug}",
                        "title": title,
                        "event_date": event_date.isoformat(),
                        "category": "Notable day",
                        "description": "",
                        "source_url": self.anchor_href,
                        "source_name": SOURCE_NAME,
                    }
        self.context = ""
        self.anchor_href = ""
        self.anchor_text = ""

    def handle_data(self, data: str) -> None:
        if self.ignored_depth or not data.strip():
            return
        if self.anchor_href:
            self.anchor_text += data
        else:
            self.context = (self.context + " " + data).strip()[-2000:]
            if self.current:
                self.current["description"] = (
                    self.current["description"] + " " + data.strip()
                ).strip()[:1000]

    def _finish_current(self) -> None:
        if not self.current:
            return
        self.current["description"] = " ".join(
            self.current["description"].split()
        )[:500]
        existing = self.events.get(self.current["source_key"])
        if not existing or len(self.current["description"]) > len(existing["description"]):
            self.events[self.current["source_key"]] = self.current
        self.current = None


def parse_month_page(
    html: str,
    *,
    month: int,
    year: int,
    today: date | None = None,
) -> list[dict[str, str]]:
    parser = _MonthParser(month=month, year=year)
    parser.feed(html)
    parser._finish_current()
    reference = today or date.today()
    return sorted(
        (
            event
            for event in parser.events.values()
            if reference <= date.fromisoformat(event["event_date"])
            and (date.fromisoformat(event["event_date"]) - reference).days <= 366
        ),
        key=lambda event: (event["event_date"], event["title"].casefold()),
    )


def _fetch_month(month: int, year: int) -> list[dict[str, str]]:
    url = f"{SOURCE_URL}days/{_MONTHS[month - 1]}/{year}/"
    request = Request(url, headers={"User-Agent": "TSL-Workspace/1.0"})
    try:
        with urlopen(request, timeout=15) as response:
            if response.status != 200:
                raise RuntimeError(f"Observance source returned HTTP {response.status}.")
            if response.headers.get_content_type() not in ("text/html", "application/xhtml+xml"):
                raise RuntimeError("Observance source returned an unexpected content type.")
            content = response.read(_MAX_PAGE_BYTES + 1)
    except (TimeoutError, URLError, OSError) as exc:
        raise RuntimeError("Could not reach the Days Of The Year observance source.") from exc
    if len(content) > _MAX_PAGE_BYTES:
        raise RuntimeError("Observance source page exceeded the 3 MB safety limit.")
    return parse_month_page(content.decode("utf-8", errors="replace"), month=month, year=year)


def fetch_upcoming_observances(*, today: date | None = None) -> list[dict[str, str]]:
    reference = today or date.today()
    months = []
    for offset in range(12):
        month_index = reference.month - 1 + offset
        months.append((month_index % 12 + 1, reference.year + month_index // 12))

    with ThreadPoolExecutor(max_workers=4) as executor:
        pages = list(executor.map(lambda value: _fetch_month(*value), months))
    result: dict[str, dict[str, str]] = {}
    for page in pages:
        for event in page:
            result[event["source_key"]] = event
    if not result:
        raise RuntimeError(
            "The Days Of The Year pages contained no parseable upcoming observances; "
            "the existing calendar was left unchanged."
        )
    return sorted(
        result.values(),
        key=lambda event: (event["event_date"], event["title"].casefold()),
    )
