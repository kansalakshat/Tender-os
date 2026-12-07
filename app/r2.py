"""Private file storage in Cloudflare R2: put / get / delete over the S3 API.

AWS Signature V4 by hand (hashlib + hmac), sent with httpx, so there is no boto3.
Credentials come from the environment and never leave the server. Every failure
raises R2Error with a fixed, safe message: R2's own error text is logged, never
passed on, because callers turn this into a response.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

log = logging.getLogger(__name__)

TIMEOUT = 20.0
REGION, SERVICE = "auto", "s3"

# Tests swap this for an httpx.MockTransport; production leaves it None.
_transport: httpx.BaseTransport | None = None


class R2Error(Exception):
    """Storage failed. The message is generic and safe to show."""


def configured() -> bool:
    """True only when all four R2 settings are present and non-empty."""
    return all(os.environ.get(k, "").strip() for k in (
        "R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"))


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _request(method: str, key: str, data: bytes = b"", content_type: str | None = None):
    try:
        account = os.environ["R2_ACCOUNT_ID"]
        access = os.environ["R2_ACCESS_KEY_ID"]
        secret = os.environ["R2_SECRET_ACCESS_KEY"]
        bucket = os.environ["R2_BUCKET"]
    except KeyError as exc:
        log.error("r2: %s is not set", exc.args[0])
        raise R2Error("file storage is not available") from None

    host = f"{account}.r2.cloudflarestorage.com"
    path = "/" + quote(f"{bucket}/{key}", safe="/")
    now = datetime.now(timezone.utc)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(data).hexdigest()

    headers = {"host": host, "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date}
    if content_type:
        headers["content-type"] = content_type
    names = sorted(headers)
    canonical = "\n".join([
        method, path, "",
        "".join(f"{n}:{headers[n].strip()}\n" for n in names),
        ";".join(names), payload_hash,
    ])
    scope = f"{day}/{REGION}/{SERVICE}/aws4_request"
    to_sign = "\n".join([
        "AWS4-HMAC-SHA256", amz_date, scope,
        hashlib.sha256(canonical.encode()).hexdigest(),
    ])
    k = _sign(("AWS4" + secret).encode(), day)
    for part in (REGION, SERVICE, "aws4_request"):
        k = _sign(k, part)
    signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access}/{scope}, "
        f"SignedHeaders={';'.join(names)}, Signature={signature}"
    )
    headers.pop("host")  # httpx sets it from the URL

    try:
        with httpx.Client(timeout=TIMEOUT, transport=_transport) as client:
            resp = client.request(method, f"https://{host}{path}", content=data,
                                  headers=headers)
    except httpx.HTTPError as exc:
        log.error("r2 %s failed: %s", method, type(exc).__name__)
        raise R2Error("file storage is not available") from None
    return resp


def _check(resp, method: str, ok: tuple[int, ...]) -> None:
    if resp.status_code not in ok:
        log.error("r2 %s answered %s: %s", method, resp.status_code, resp.text[:300])
        raise R2Error("file storage is not available")


def put(key: str, data: bytes, content_type: str) -> None:
    _check(_request("PUT", key, data, content_type), "PUT", (200, 201, 204))


def get(key: str) -> bytes:
    resp = _request("GET", key)
    _check(resp, "GET", (200,))
    return resp.content


def delete(key: str) -> None:
    # S3 answers 204 for a key that is already gone, so a retry is safe.
    _check(_request("DELETE", key), "DELETE", (200, 204, 404))
