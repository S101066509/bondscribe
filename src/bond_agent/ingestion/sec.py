"""SEC public filings. No email passwords; identifying contact belongs to the unit."""

import re
import time
from urllib.parse import urljoin, urlsplit

import httpx

from bond_agent.errors import AppError


class SecEdgarProvider:
    max_bytes = 20 * 1024 * 1024
    allowed_hosts = frozenset({"www.sec.gov", "data.sec.gov"})

    def __init__(self, config, transport=None, wait=time.sleep):
        if (
            not config.get("enabled")
            or not config.get("organization")
            or not re.fullmatch(
                r"[^\s@]+@[^\s@]+\.[^\s@]+", config.get("contact_email", "")
            )
            or not config.get("license_acknowledged")
        ):
            raise AppError(
                "SOURCE_DISABLED",
                "請管理者填入 SEC 組織與聯絡信箱並確認使用規範後啟用。",
                409,
            )
        self.headers = {
            "User-Agent": f"{config['organization']} BondScribe/1.0 {config['contact_email']}",
            "Accept-Encoding": "gzip, deflate",
        }
        self.transport, self.wait, self.last_request = transport, wait, 0

    @classmethod
    def check_url(cls, url):
        p = urlsplit(url)
        if (
            p.scheme != "https"
            or p.hostname not in cls.allowed_hosts
            or p.username
            or p.password
            or p.port not in {None, 443}
        ):
            raise AppError("SOURCE_URL_BLOCKED", "只允許官方 SEC HTTPS 文件網址。", 422)

    def fetch_url(self, url):
        with httpx.Client(
            transport=self.transport, timeout=30, follow_redirects=False
        ) as client:
            for _ in range(5):
                self.check_url(url)
                self.wait(max(0, 1 - (time.monotonic() - self.last_request)))
                self.last_request = time.monotonic()
                try:
                    with client.stream("GET", url, headers=self.headers) as response:
                        if response.status_code in {301, 302, 303, 307, 308}:
                            url = urljoin(url, response.headers.get("location", ""))
                            continue
                        if response.status_code == 304:
                            return b"", {"not_modified": True, "url": url}
                        if response.status_code in {403, 429, 500, 502, 503}:
                            raise AppError(
                                "SOURCE_UNAVAILABLE",
                                "SEC 暫時拒絕或限制存取，請稍後重試。",
                                503,
                            )
                        if response.status_code != 200:
                            raise AppError(
                                "SOURCE_FETCH_FAILED", "SEC 文件下載失敗。", 502
                            )
                        if (
                            int(response.headers.get("content-length", "0"))
                            > self.max_bytes
                        ):
                            raise AppError(
                                "SOURCE_TOO_LARGE", "來源文件超過 20MB 上限。", 422
                            )
                        data = bytearray()
                        for block in response.iter_bytes():
                            data.extend(block)
                            if len(data) > self.max_bytes:
                                raise AppError(
                                    "SOURCE_TOO_LARGE", "來源文件超過 20MB 上限。", 422
                                )
                        return bytes(data), {
                            "url": url,
                            "content_type": response.headers.get(
                                "content-type", "text/html"
                            ),
                            "etag": response.headers.get("etag"),
                        }
                except httpx.HTTPError as e:
                    raise AppError("NETWORK_ERROR", "SEC 網路連線失敗。", 503) from e
        raise AppError("SOURCE_REDIRECT_LIMIT", "SEC 轉址次數過多。", 422)

    def submissions(self, cik):
        if not re.fullmatch(r"\d{1,10}", str(cik)):
            raise AppError("INVALID_CIK", "CIK 必須為數字。", 422)
        data, _ = self.fetch_url(
            f"https://data.sec.gov/submissions/CIK{int(cik):010d}.json"
        )
        import json

        return json.loads(data)
