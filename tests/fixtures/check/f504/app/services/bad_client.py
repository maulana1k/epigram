import urllib.request

from epigram import service


@service
class Fetcher:
    async def fetch(self, url: str) -> bytes:
        with urllib.request.urlopen(url) as resp:  # noqa: ASYNC210
            return resp.read()
