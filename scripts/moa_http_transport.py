"""Certificate-verified HTTP transport for the MOA ArcGIS SOE."""
from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from http.client import HTTPException
from ssl import SSLCertVerificationError, VERIFY_X509_PARTIAL_CHAIN, create_default_context
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

ENDPOINT = (
    "https://coagis.colife.org.tw/arcgis/rest/services/CadastralMap/SOE/MapServer"
    "/exts/CoaRESTSOE/LandAddressToLocation_ring"
)
ADDRESS_ENDPOINT = (
    "https://newmap.moa.gov.tw/arcgissec/rest/services/AdminArea/Cities/MapServer"
    "/exts/GeoCode_Soe/Geocode"
)
# shortcut: use the verified ASUS bundle; make the path configurable for other hosts.
MOA_CA_BUNDLE = "/home/haopinnn/tmp/moa-tls/ca-bundle.pem"
MAX_BODY = 512 * 1024


@dataclass(frozen=True)
class HttpReply:
    status: int
    body: bytes
    retry_after: str | None = None


class HttpFailure(Exception):
    """Transport failure with no request or response data in its message."""

    def __init__(self, message: str, *, retryable=False):
        super().__init__(message)
        self.retryable = retryable


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ArcGISHttp:
    def __init__(self, token: str, mode: str = "query", *, endpoint: str = ENDPOINT, timeout: float = 20):
        if not token:
            raise HttpFailure("MOA_API_TOKEN is required")
        if not re.fullmatch(r"[!-~]+", token):
            raise HttpFailure("Invalid MOA_API_TOKEN format")
        if mode not in {"query", "bearer", "esri"}:
            raise HttpFailure("MOA_API_TOKEN_MODE must be query, bearer, or esri")
        try:
            url = urlsplit(endpoint)
            port = url.port  # Raises on malformed or out-of-range ports.
            if (url.scheme != "https" or not url.hostname or url.username is not None
                    or port == 0 or not url.path or not re.fullmatch(r"[!-~]+", endpoint)
                    or any(char in endpoint for char in "?#\\")):
                raise ValueError
        except ValueError:
            raise HttpFailure("MOA endpoint must be an HTTPS URL with a path and without credentials, query, or fragment") from None
        if not math.isfinite(timeout) or timeout <= 0:
            raise HttpFailure("MOA HTTP timeout must be positive and finite")
        self._endpoint = endpoint
        self._token = token
        self._mode = mode
        self._timeout = timeout
        self._tls_context = None
        if endpoint == ENDPOINT:
            try:
                self._tls_context = create_default_context(cafile=MOA_CA_BUNDLE)
            except OSError:
                raise HttpFailure("Could not load the MOA CA bundle") from None
            # The intermediate certificates complete the chain; they are not trust anchors.
            self._tls_context.verify_flags &= ~VERIFY_X509_PARTIAL_CHAIN

    def fetch(self, fields: Mapping[str, str]) -> HttpReply:
        params = dict(fields)
        headers = {"Accept": "application/json", "User-Agent": "house-pricing-moa/0.1"}
        if self._endpoint in (ENDPOINT, ADDRESS_ENDPOINT):
            headers.update(Origin="https://map.moa.gov.tw", Referer="https://map.moa.gov.tw/")
        if self._mode == "query":
            params["token"] = self._token
        else:
            header = "Authorization" if self._mode == "bearer" else "X-Esri-Authorization"
            headers[header] = f"Bearer {self._token}"
        request = Request(f"{self._endpoint}?{urlencode(params)}", headers=headers, method="GET")
        handlers = [NoRedirect()]
        if self._tls_context is not None:
            handlers.append(HTTPSHandler(context=self._tls_context))
        try:
            # Per-call opener: no cookie jar or retries.
            with build_opener(*handlers).open(request, timeout=self._timeout) as response:
                return HttpReply(response.status, response.read(MAX_BODY + 1), response.headers.get("Retry-After"))
        except HTTPError as exc:
            with exc:
                # ArcGIS may include its more specific error code in an HTTP error response.
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    body = exc.read(MAX_BODY + 1) if exc.code >= 400 else b""
                except (OSError, HTTPException):
                    body = b""  # Still report the known status and Retry-After.
                return HttpReply(exc.code, body, retry_after)
        except (OSError, HTTPException, ValueError) as exc:
            # Do not propagate an exception whose message includes a credential-bearing URL.
            reason = exc.reason if isinstance(exc, URLError) else exc
            if isinstance(reason, SSLCertVerificationError):
                raise HttpFailure("MOA TLS certificate verification failed") from None
            raise HttpFailure("MOA HTTP request failed or timed out", retryable=not isinstance(reason, ValueError)) from None
