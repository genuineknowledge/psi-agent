from html.parser import HTMLParser

import aiohttp


class _TitleParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_title = False
        self.title = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._in_title = tag == "title" and not self.title

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data


async def fetch_title(url: str, timeout_seconds: float = 10.0) -> str:
    """Fetch a web page and return its HTML title.

    Args:
        url: An http or https URL.
        timeout_seconds: How long to wait for the whole request.
    """
    if not url.startswith(("http://", "https://")):
        return f"Error: {url!r} is not an http(s) URL"
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session, session.get(url) as response:
            if response.status != 200:
                return f"Error: HTTP {response.status} from {url}"
            html = await response.text(errors="replace")
    except (aiohttp.ClientError, TimeoutError) as e:
        return f"Error: could not fetch {url}: {e!r}"
    parser = _TitleParser()
    parser.feed(html)
    return " ".join(parser.title.split()) or "(no title)"
