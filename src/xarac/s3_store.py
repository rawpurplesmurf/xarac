"""Zero-dependency Garage S3 (AWS SigV4) object storage backend for XarAC files, BBS, and QSL cards.

Stores durable binary artifacts (`files/`, `bbs/`, `qsl/`) in an S3-compatible bucket (e.g., Garage or MinIO
at `http://s3.example.org:3900`, bucket `xarac`, prefix `xarac/<rig>/`) using `httpx` and Python's
standard library (`hmac`, `hashlib`, `ssl`), enabling 100% stateless, zero-PVC Kubernetes Pods.

Secrets follow Checkov CKV_K8S_35 by reading mounted Kubernetes Secret files under `/run/secrets/s3/`
(`XARAC_S3_ACCESS_KEY_ID` / `WEFAX_S3_ACCESS_KEY_ID`, `XARAC_S3_SECRET_ACCESS_KEY` /
`WEFAX_S3_SECRET_ACCESS_KEY`) with environment variable fallback for local development.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import datetime
import hashlib
import hmac
import html
import logging
import mimetypes
import os
from pathlib import Path
import re
import ssl
import threading
from typing import Any
import urllib.parse

import httpx

logger = logging.getLogger(__name__)

DEFAULT_S3_REGION = "garage"
DEFAULT_S3_BUCKET = "gridbuster"
DEFAULT_S3_PREFIX = "xarac"
DEFAULT_S3_SECRET_DIRS: tuple[str, ...] = ("/run/secrets/s3", "/run/secrets")
ALLOWED_CATEGORIES: frozenset[str] = frozenset({"files", "bbs", "qsl"})

_SAFE_BUCKET_RE = re.compile(r"^[a-zA-Z0-9._-]{1,96}$")
_XML_CONTENTS_RE = re.compile(r"<Contents>(.*?)</Contents>", re.DOTALL)
_XML_KEY_RE = re.compile(r"<Key>(.*?)</Key>", re.DOTALL)
_XML_SIZE_RE = re.compile(r"<Size>(\d+)</Size>")
_XML_LAST_MOD_RE = re.compile(r"<LastModified>(.*?)</LastModified>", re.DOTALL)
_XML_TRUNCATED_RE = re.compile(r"<IsTruncated>\s*(true|false)\s*</IsTruncated>", re.IGNORECASE)
_XML_NEXT_TOKEN_RE = re.compile(r"<NextContinuationToken>(.*?)</NextContinuationToken>", re.DOTALL)


class S3StoreError(RuntimeError):
    """Raised when a Garage S3 HTTP request fails."""


def _sigv4_quote(value: str, *, safe: str = "-_.~") -> str:
    return urllib.parse.quote(value, safe=safe)


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def read_secret_from_env_or_files(
    names: tuple[str, ...],
    *,
    secret_dirs: tuple[str, ...] = DEFAULT_S3_SECRET_DIRS,
) -> str:
    """Loads a secret from environment variables first, falling back to mounted secret files."""
    for name in names:
        env_val = os.environ.get(name, "").strip()
        if env_val:
            return env_val
    for name in names:
        if not name or "/" in name or "\\" in name or ".." in name:
            continue
        for directory in secret_dirs:
            candidate = Path(directory) / name
            try:
                if candidate.is_file():
                    text = candidate.read_text(encoding="utf-8").strip()
                    if text:
                        return text
            except OSError:
                continue
    return ""


def _parse_list_objects_v2_xml(xml_text: str) -> tuple[list[dict[str, Any]], bool, str]:
    """Parses flat S3 ListObjectsV2 XML safely via regex (immune to XXE/entity expansion)."""
    objects: list[dict[str, Any]] = []
    for block in _XML_CONTENTS_RE.findall(xml_text):
        key_m = _XML_KEY_RE.search(block)
        if not key_m:
            continue
        size_m = _XML_SIZE_RE.search(block)
        lm_m = _XML_LAST_MOD_RE.search(block)
        objects.append(
            {
                "key": html.unescape(key_m.group(1)),
                "size": int(size_m.group(1)) if size_m else 0,
                "last_modified": html.unescape(lm_m.group(1)) if lm_m else "",
            }
        )
    trunc_m = _XML_TRUNCATED_RE.search(xml_text)
    is_truncated = bool(trunc_m and trunc_m.group(1).lower() == "true")
    tok_m = _XML_NEXT_TOKEN_RE.search(xml_text)
    next_token = html.unescape(tok_m.group(1)) if tok_m else ""
    return objects, is_truncated, next_token


def _parse_iso_to_timestamp(raw: str) -> float:
    clean = str(raw or "").strip()
    if not clean:
        return 0.0
    try:
        if clean.endswith("Z"):
            clean = clean[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


@dataclass(frozen=True)
class S3Config:
    """Configuration for optional Garage S3 durable object storage."""

    endpoint: str = ""
    region: str = DEFAULT_S3_REGION
    bucket: str = DEFAULT_S3_BUCKET
    prefix: str = DEFAULT_S3_PREFIX
    access_key_id: str = ""
    secret_access_key: str = ""
    timeout_sec: float = 10.0

    @property
    def enabled(self) -> bool:
        return bool(self.endpoint and self.bucket and self.access_key_id and self.secret_access_key)

    @classmethod
    def from_env(cls, *, secret_dirs: tuple[str, ...] = DEFAULT_S3_SECRET_DIRS) -> S3Config:
        endpoint = os.environ.get("XARAC_S3_ENDPOINT", "").strip()
        region = os.environ.get("XARAC_S3_REGION", DEFAULT_S3_REGION).strip() or DEFAULT_S3_REGION
        bucket = os.environ.get("XARAC_S3_BUCKET", DEFAULT_S3_BUCKET).strip().strip("/") or DEFAULT_S3_BUCKET
        prefix = os.environ.get("XARAC_S3_PREFIX", DEFAULT_S3_PREFIX).strip().strip("/")
        raw_timeout = os.environ.get("XARAC_S3_TIMEOUT_SEC", "10.0").strip()
        try:
            timeout_sec = max(1.0, float(raw_timeout))
        except ValueError:
            timeout_sec = 10.0
        access_key = read_secret_from_env_or_files(
            ("XARAC_S3_ACCESS_KEY_ID", "WEFAX_S3_ACCESS_KEY_ID"),
            secret_dirs=secret_dirs,
        )
        secret_key = read_secret_from_env_or_files(
            ("XARAC_S3_SECRET_ACCESS_KEY", "WEFAX_S3_SECRET_ACCESS_KEY"),
            secret_dirs=secret_dirs,
        )
        return cls(
            endpoint=endpoint,
            region=region,
            bucket=bucket,
            prefix=prefix,
            access_key_id=access_key,
            secret_access_key=secret_key,
            timeout_sec=timeout_sec,
        )


class GarageS3Client:
    """Minimal, thread-safe path-style S3 client with AWS Signature Version 4 signing."""

    def __init__(
        self,
        endpoint: str,
        bucket: str,
        access_key: str,
        secret_key: str,
        *,
        region: str = DEFAULT_S3_REGION,
        timeout_sec: float = 10.0,
    ) -> None:
        parsed = urllib.parse.urlparse(endpoint.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"Invalid S3 endpoint URL: {endpoint!r}")
        clean_bucket = bucket.strip().strip("/")
        if not clean_bucket or not _SAFE_BUCKET_RE.match(clean_bucket):
            raise ValueError(f"Invalid S3 bucket name: {bucket!r}")

        self.endpoint = f"{parsed.scheme}://{parsed.netloc}"
        self.scheme = parsed.scheme
        self.hostname = parsed.hostname
        self.port = parsed.port or (443 if parsed.scheme == "https" else 80)
        default_port = (parsed.scheme == "http" and self.port == 80) or (
            parsed.scheme == "https" and self.port == 443
        )
        self.host_header = self.hostname if default_port else f"{self.hostname}:{self.port}"
        self.bucket = clean_bucket
        self.access_key = access_key.strip()
        self.secret_key = secret_key.strip()
        self.region = (region or DEFAULT_S3_REGION).strip()
        self.timeout_sec = max(1.0, float(timeout_sec))

    def _build_signed_headers(
        self,
        method: str,
        canonical_uri: str,
        canonical_query: str,
        payload: bytes,
        *,
        content_type: str | None = None,
        now: datetime.datetime | None = None,
    ) -> dict[str, str]:
        ts = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
        amz_date = ts.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = ts.strftime("%Y%m%d")
        payload_hash = hashlib.sha256(payload).hexdigest()

        sign_map: dict[str, str] = {
            "host": self.host_header,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        if content_type:
            sign_map["content-type"] = content_type

        sorted_keys = sorted(sign_map.keys())
        canonical_headers = "".join(f"{k}:{sign_map[k]}\n" for k in sorted_keys)
        signed_headers = ";".join(sorted_keys)

        canonical_request = "\n".join(
            [
                method.upper(),
                canonical_uri,
                canonical_query,
                canonical_headers,
                signed_headers,
                payload_hash,
            ]
        )
        credential_scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )
        k_date = _hmac_sha256(("AWS4" + self.secret_key).encode("utf-8"), date_stamp)
        k_region = _hmac_sha256(k_date, self.region)
        k_service = _hmac_sha256(k_region, "s3")
        k_signing = _hmac_sha256(k_service, "aws4_request")
        signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        headers = {
            "Host": self.host_header,
            "x-amz-date": amz_date,
            "x-amz-content-sha256": payload_hash,
            "Authorization": (
                f"AWS4-HMAC-SHA256 Credential={self.access_key}/{credential_scope}, "
                f"SignedHeaders={signed_headers}, Signature={signature}"
            ),
        }
        if content_type:
            headers["Content-Type"] = content_type
        if payload:
            headers["Content-Length"] = str(len(payload))
        return headers

    def _canonical_uri(self, key: str) -> str:
        clean_key = key.lstrip("/")
        if not clean_key:
            return f"/{_sigv4_quote(self.bucket)}"
        encoded_segments = "/".join(_sigv4_quote(seg) for seg in clean_key.split("/"))
        return f"/{_sigv4_quote(self.bucket)}/{encoded_segments}"

    @staticmethod
    def _canonical_query(params: dict[str, str] | None) -> str:
        if not params:
            return ""
        pairs = sorted((_sigv4_quote(str(k)), _sigv4_quote(str(v))) for k, v in params.items())
        return "&".join(f"{k}={v}" for k, v in pairs)

    def _request(
        self,
        method: str,
        key: str = "",
        *,
        query_params: dict[str, str] | None = None,
        body: bytes = b"",
        content_type: str | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        canonical_uri = self._canonical_uri(key)
        canonical_query = self._canonical_query(query_params)
        target = f"{canonical_uri}?{canonical_query}" if canonical_query else canonical_uri
        headers = self._build_signed_headers(
            method,
            canonical_uri,
            canonical_query,
            body,
            content_type=content_type,
        )

        url = f"{self.endpoint}{target}"
        try:
            verify: bool | ssl.SSLContext = True
            if self.scheme == "https":
                ctx = ssl.create_default_context()
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                verify = ctx
            with httpx.Client(verify=verify, timeout=self.timeout_sec, follow_redirects=False) as client:
                resp = client.request(method.upper(), url, content=body if body else None, headers=headers)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status_code), resp_headers, bytes(resp.content)
        except Exception as exc:
            raise S3StoreError(f"S3 {method} {target} connection error: {exc}") from exc

    def put_object(self, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> None:
        status, _hdrs, body = self._request("PUT", key, body=data, content_type=content_type)
        if status < 200 or status >= 300:
            snippet = body[:240].decode("utf-8", errors="replace").strip()
            raise S3StoreError(f"S3 PUT {key} failed (HTTP {status}): {snippet}")

    def head_object(self, key: str) -> bool:
        status, _hdrs, body = self._request("HEAD", key)
        if status == 404:
            return False
        if 200 <= status < 300:
            return True
        snippet = body[:240].decode("utf-8", errors="replace").strip()
        raise S3StoreError(f"S3 HEAD {key} failed (HTTP {status}): {snippet}")

    def get_object(self, key: str) -> bytes | None:
        status, _hdrs, body = self._request("GET", key)
        if status == 404:
            return None
        if status < 200 or status >= 300:
            snippet = body[:240].decode("utf-8", errors="replace").strip()
            raise S3StoreError(f"S3 GET {key} failed (HTTP {status}): {snippet}")
        return body

    def delete_object(self, key: str) -> bool:
        status, _hdrs, body = self._request("DELETE", key)
        if status in (200, 202, 204, 404):
            return True
        snippet = body[:240].decode("utf-8", errors="replace").strip()
        raise S3StoreError(f"S3 DELETE {key} failed (HTTP {status}): {snippet}")

    def list_objects(self, prefix: str = "", *, max_keys: int = 1000) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        continuation = ""
        pages = 0
        while pages < 100:
            pages += 1
            params: dict[str, str] = {"list-type": "2", "max-keys": str(max(1, min(1000, int(max_keys))))}
            if prefix:
                params["prefix"] = prefix
            if continuation:
                params["continuation-token"] = continuation
            status, _hdrs, body = self._request("GET", "", query_params=params)
            if status < 200 or status >= 300:
                snippet = body[:240].decode("utf-8", errors="replace").strip()
                raise S3StoreError(f"S3 ListObjectsV2 prefix={prefix!r} failed (HTTP {status}): {snippet}")
            items, truncated, next_tok = _parse_list_objects_v2_xml(body.decode("utf-8", errors="replace"))
            results.extend(items)
            if not truncated or not next_tok:
                break
            continuation = next_tok
        return results


class XaracObjectStore:
    """High-level S3 object store backing XarAC `files/`, `bbs/`, and `qsl/` with local cache hydration."""

    def __init__(
        self,
        client: GarageS3Client | None,
        *,
        config: S3Config | None = None,
    ) -> None:
        self._client = client
        self._config = config or S3Config()
        self._lock = threading.Lock()
        self._last_error: str = ""
        self._last_sync_at: str = ""

    @classmethod
    def from_env(cls, *, secret_dirs: tuple[str, ...] = DEFAULT_S3_SECRET_DIRS) -> XaracObjectStore:
        cfg = S3Config.from_env(secret_dirs=secret_dirs)
        if not cfg.enabled:
            return cls(None, config=cfg)
        try:
            client = GarageS3Client(
                endpoint=cfg.endpoint,
                bucket=cfg.bucket,
                access_key=cfg.access_key_id,
                secret_key=cfg.secret_access_key,
                region=cfg.region,
                timeout_sec=cfg.timeout_sec,
            )
            logger.info(
                "Enabled Garage S3 object storage: %s/%s (prefix=%r, region=%s)",
                cfg.endpoint,
                cfg.bucket,
                cfg.prefix,
                cfg.region,
            )
            return cls(client, config=cfg)
        except ValueError as exc:
            logger.error("Invalid XarAC S3 configuration (%s); falling back to local filesystem.", exc)
            store = cls(None, config=cfg)
            store._last_error = str(exc)
            return store

    @property
    def is_enabled(self) -> bool:
        return self._client is not None

    def _category_prefix(self, category: str) -> str:
        cat = str(category or "").strip().lower()
        if cat not in ALLOWED_CATEGORIES:
            raise ValueError(f"Unsupported object store category: {category!r}")
        base = self._config.prefix.strip("/")
        return f"{base}/{cat}/" if base else f"{cat}/"

    def _object_key(self, category: str, filename: str) -> str:
        clean_name = str(filename or "").strip()
        if not clean_name or "/" in clean_name or "\\" in clean_name or ".." in clean_name or clean_name.startswith("."):
            raise ValueError(f"Invalid object filename: {filename!r}")
        return f"{self._category_prefix(category)}{clean_name}"

    def _mark_ok(self) -> None:
        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock:
            self._last_error = ""
            self._last_sync_at = now_iso

    def _mark_error(self, message: str) -> None:
        with self._lock:
            self._last_error = str(message)

    def put_file(self, category: str, filename: str, data: bytes, *, content_type: str | None = None) -> bool:
        if self._client is None:
            return False
        key = self._object_key(category, filename)
        ctype = content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        try:
            self._client.put_object(key, data, content_type=ctype)
            self._mark_ok()
            return True
        except S3StoreError as exc:
            logger.warning("S3 PUT failed for %s: %s", key, exc)
            self._mark_error(str(exc))
            return False

    def exists(self, category: str, filename: str) -> bool:
        if self._client is None:
            return False
        key = self._object_key(category, filename)
        try:
            present = self._client.head_object(key)
            self._mark_ok()
            return present
        except S3StoreError as exc:
            logger.warning("S3 HEAD failed for %s: %s", key, exc)
            self._mark_error(str(exc))
            return False

    def get_file(self, category: str, filename: str) -> bytes | None:
        if self._client is None:
            return None
        key = self._object_key(category, filename)
        try:
            data = self._client.get_object(key)
            self._mark_ok()
            return data
        except S3StoreError as exc:
            logger.warning("S3 GET failed for %s: %s", key, exc)
            self._mark_error(str(exc))
            return None

    def delete_file(self, category: str, filename: str) -> bool:
        if self._client is None:
            return False
        key = self._object_key(category, filename)
        try:
            ok = self._client.delete_object(key)
            self._mark_ok()
            return ok
        except S3StoreError as exc:
            logger.warning("S3 DELETE failed for %s: %s", key, exc)
            self._mark_error(str(exc))
            return False

    def list_files(self, category: str) -> list[dict[str, Any]]:
        if self._client is None:
            return []
        prefix = self._category_prefix(category)
        try:
            raw_items = self._client.list_objects(prefix)
            self._mark_ok()
        except S3StoreError as exc:
            logger.warning("S3 LIST failed for %s: %s", prefix, exc)
            self._mark_error(str(exc))
            return []

        entries: list[dict[str, Any]] = []
        for item in raw_items:
            key = str(item.get("key") or "")
            if not key.startswith(prefix):
                continue
            rel = key[len(prefix) :]
            if not rel or "/" in rel or rel.startswith("."):
                continue
            lm = str(item.get("last_modified") or "")
            entries.append(
                {
                    "filename": rel,
                    "size": int(item.get("size") or 0),
                    "last_modified": lm,
                    "mtime": _parse_iso_to_timestamp(lm),
                }
            )
        entries.sort(key=lambda row: row["filename"])
        return entries

    def hydrate_to_local(self, category: str, filename: str, dest_path: str) -> bool:
        """Downloads an object from S3 into a local scratch cache path atomically."""
        if self._client is None:
            return False
        data = self.get_file(category, filename)
        if data is None:
            return False
        dest_dir = os.path.dirname(dest_path)
        if dest_dir:
            os.makedirs(dest_dir, exist_ok=True)
        tmp_path = os.path.join(dest_dir, f".{os.path.basename(dest_path)}.s3tmp")
        try:
            with open(tmp_path, "wb") as f:
                f.write(data)
            os.replace(tmp_path, dest_path)
            return True
        except OSError as exc:
            logger.warning("Failed writing S3 hydrated cache '%s': %s", dest_path, exc)
            self._mark_error(str(exc))
            return False
        finally:
            if os.path.exists(tmp_path):
                with contextlib.suppress(OSError):
                    os.remove(tmp_path)

    def status_dict(self) -> dict[str, Any]:
        """Returns an API-safe status summary without exposing credentials."""
        with self._lock:
            last_error = self._last_error
            last_sync_at = self._last_sync_at
        return {
            "enabled": self.is_enabled,
            "endpoint": self._config.endpoint if self.is_enabled else "",
            "region": self._config.region if self.is_enabled else "",
            "bucket": self._config.bucket if self.is_enabled else "",
            "prefix": self._config.prefix if self.is_enabled else "",
            "last_error": last_error,
            "last_sync_at": last_sync_at,
        }
