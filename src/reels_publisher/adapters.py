from __future__ import annotations

import json
import mimetypes
import os
import time as time_module
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

from .models import ManifestRow, PostResult
from .instagram_media import prepare_instagram_media
import re


@dataclass
class AdapterContext:
    dry_run: bool
    repo_root: Path
    media_url_cache: dict[str, str] = field(default_factory=dict)


class ZernioHTTPError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class ZernioAdapter:
    @staticmethod
    def _stub_external_id(platform: str) -> str:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        return f"zernio_{platform}_{ts}"

    @staticmethod
    def _http_json(method: str, url: str, *, headers: dict | None = None, payload: dict | None = None) -> dict:
        req_headers = {"Accept": "application/json"}
        if headers:
            req_headers.update(headers)
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        req = Request(url=url, data=data, headers=req_headers, method=method)
        try:
            with urlopen(req, timeout=60) as resp:
                raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
        except HTTPError as exc:
            details = exc.read().decode("utf-8", errors="replace")
            raise ZernioHTTPError(exc.code, f"{exc.code} {exc.reason}: {details}") from exc
        except URLError as exc:
            raise RuntimeError(f"Network error: {exc.reason}") from exc

    @staticmethod
    def _platform_caption(row: ManifestRow, platform: str) -> str:
        if platform == "tiktok" and row.tiktok_caption:
            return f"{row.tiktok_caption} {row.hashtags}".strip()
        if platform == "instagram" and row.instagram_caption:
            return f"{row.instagram_caption} {row.hashtags}".strip()
        if platform == "facebook" and row.facebook_caption:
            return f"{row.facebook_caption} {row.hashtags}".strip()
        return f"{row.caption} {row.hashtags}".strip()

    @staticmethod
    def _build_public_url(bucket: str, key: str, region: str, endpoint_url: str, public_base_url: str) -> str:
        encoded_key = quote(key, safe="/")
        if public_base_url:
            return f"{public_base_url.rstrip('/')}/{encoded_key}"
        if endpoint_url:
            return f"{endpoint_url.rstrip('/')}/{bucket}/{encoded_key}"
        return f"https://{bucket}.s3.{region}.amazonaws.com/{encoded_key}"

    @staticmethod
    def _account_id_for_platform(row: ManifestRow, platform: str) -> str:
        env_map = {
            "tiktok": "ZERNIO_TIKTOK_ACCOUNT_ID",
            "instagram": "ZERNIO_INSTAGRAM_ACCOUNT_ID",
            "youtube": "ZERNIO_YOUTUBE_ACCOUNT_ID",
        }
        row_map = {
            "tiktok": row.zernio_tiktok_account_id,
            "instagram": row.zernio_instagram_account_id,
            "youtube": row.zernio_youtube_account_id,
        }
        row_value = (row_map.get(platform) or "").strip()
        if row_value:
            return row_value
        env_var = env_map.get(platform, "")
        env_value = os.getenv(env_var, "").strip() if env_var else ""
        if env_value:
            return env_value
        return ""

    def _resolve_destination(self, row: ManifestRow, platform: str, api_key: str) -> tuple[str, str]:
        """Resolve an active account and its profile, avoiding stale saved IDs."""
        configured_account_id = self._account_id_for_platform(row, platform)
        configured_profile_id = row.zernio_profile_id or os.getenv("ZERNIO_PROFILE_ID", "").strip()
        data = self._http_json(
            "GET",
            "https://zernio.com/api/v1/accounts",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        matches = [
            account
            for account in data.get("accounts", [])
            if account.get("platform") == platform and account.get("isActive", True)
        ]
        if configured_account_id:
            configured_match = next(
                (account for account in matches if (account.get("id") or account.get("_id")) == configured_account_id),
                None,
            )
            if configured_match:
                matches = [configured_match]
        if len(matches) != 1:
            raise RuntimeError(f"Expected one active Zernio {platform} account, found {len(matches)}")
        account = matches[0]
        account_id = str(account.get("id") or account.get("_id") or "").strip()
        profile = account.get("profileId")
        if isinstance(profile, dict):
            profile_id = str(profile.get("id") or profile.get("_id") or "").strip()
        else:
            profile_id = str(profile or "").strip()
        if not profile_id:
            profile_id = configured_profile_id
        if not account_id or not profile_id:
            raise RuntimeError(f"Zernio returned an incomplete {platform} account")
        return profile_id, account_id

    def _upload_media_for_row(self, row: ManifestRow, ctx: AdapterContext) -> str:
        cached = ctx.media_url_cache.get(row.row_id)
        if cached:
            return cached

        local_path = ctx.repo_root / row.video_file
        if not local_path.exists():
            raise RuntimeError(f"Missing video file: {row.video_file}")

        bucket = os.getenv("MEDIA_S3_BUCKET", "").strip()
        region = os.getenv("MEDIA_S3_REGION", "us-east-1").strip()
        endpoint_url = os.getenv("MEDIA_S3_ENDPOINT_URL", "").strip()
        public_base_url = os.getenv("MEDIA_S3_PUBLIC_BASE_URL", "").strip()
        key_prefix = os.getenv("MEDIA_S3_KEY_PREFIX", "reels").strip().strip("/")
        acl = os.getenv("MEDIA_S3_ACL", "").strip()
        if not bucket:
            raise RuntimeError("Missing zernio_media_url and MEDIA_S3_BUCKET for auto-upload")

        try:
            import boto3  # type: ignore
        except ImportError as exc:
            raise RuntimeError("Install boto3 to enable auto-upload: pip install boto3") from exc

        ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        key = f"{key_prefix}/{local_path.stem}-{ts}{local_path.suffix}" if key_prefix else f"{local_path.stem}-{ts}{local_path.suffix}"
        client = boto3.client("s3", region_name=region, endpoint_url=endpoint_url or None)
        extra_args = {"ContentType": "video/mp4"}
        if acl:
            extra_args["ACL"] = acl
        try:
            client.upload_file(str(local_path), bucket, key, ExtraArgs=extra_args)
        except Exception as exc:  # noqa: BLE001
            if "not seekable" not in str(exc):
                raise
            put_args = {
                "Bucket": bucket,
                "Key": key,
                "Body": local_path.read_bytes(),
                "ContentType": extra_args["ContentType"],
            }
            if acl:
                put_args["ACL"] = acl
            client.put_object(**put_args)
        media_url = self._build_public_url(bucket, key, region, endpoint_url, public_base_url)
        ctx.media_url_cache[row.row_id] = media_url
        return media_url

    @staticmethod
    def _safe_error(message: object, api_key: str) -> str:
        # Never persist credentials or presigned storage URLs in the public state file.
        text = str(message)
        if api_key:
            text = text.replace(api_key, "[redacted]")
        return re.sub(r"https?://[^\s\"']+", "[URL redacted]", text)[:1000]

    def _publication_result(self, post: dict, platform: str, post_id: str, api_key: str) -> PostResult:
        target = next((p for p in post.get("platforms", []) if p.get("platform") == platform), {})
        status = str(target.get("status", "")).lower()
        overall = str(post.get("status", "")).lower()
        if status == "published":
            return PostResult(True, platform, external_id=post_id, external_url=target.get("platformPostUrl"))
        if status in {"failed", "cancelled", "canceled"} or overall in {"failed", "cancelled", "canceled"}:
            error = target.get("errorMessage") or target.get("platformError") or f"Zernio status: {status or overall}"
            return PostResult(False, platform, external_id=post_id, error=self._safe_error(error, api_key))
        return PostResult(False, platform, external_id=post_id, pending=True,
                          error=f"Awaiting publication (Zernio: {status or overall or 'unknown'})")

    def check_publication(self, platform: str, post_id: str) -> PostResult:
        api_key = os.getenv("ZERNIO_API_KEY", "").strip()
        if not api_key:
            return PostResult(False, platform, external_id=post_id, pending=True, error="Missing ZERNIO_API_KEY")
        try:
            data = self._http_json("GET", f"https://zernio.com/api/v1/posts/{quote(post_id, safe='')}",
                                   headers={"Authorization": f"Bearer {api_key}"})
            return self._publication_result(data.get("post", data), platform, post_id, api_key)
        except Exception as exc:
            return PostResult(False, platform, external_id=post_id, pending=True,
                              error=self._safe_error(exc, api_key))

    def post(self, row: ManifestRow, ctx: AdapterContext, platform: str, *, schedule: bool = False) -> PostResult:
        if ctx.dry_run:
            return PostResult(True, platform, external_id=self._stub_external_id(platform))

        api_key = os.getenv("ZERNIO_API_KEY", "").strip()
        if not api_key:
            return PostResult(False, platform, error="Missing ZERNIO_API_KEY")
        try:
            profile_id, account_id = self._resolve_destination(row, platform, api_key)
            prepared = None
            if platform == "instagram":
                prepared = prepare_instagram_media(row.zernio_media_url, ctx.repo_root / row.video_file,
                                                   f"{row.video_file}|{row.scheduled_at.isoformat()}")
            media_url = prepared or row.zernio_media_url or self._upload_media_for_row(row, ctx)
        except Exception as exc:
            return PostResult(False, platform, error=self._safe_error(exc, api_key))

        payload = {
            "profileId": profile_id,
            "content": self._platform_caption(row, platform),
            "platforms": [{"platform": platform, "accountId": account_id}],
            "mediaItems": [{"type": "video", "url": media_url}],
            # The pipeline has already checked that the manifest row is due.
            "publishNow": True,
        }
        # Schedule only when explicitly enabled and the requested timestamp still lies in the future.
        if schedule and row.scheduled_at > datetime.now(timezone.utc):
            payload.pop("publishNow")
            payload["scheduledFor"] = row.scheduled_at.astimezone(timezone.utc).isoformat()
            payload["timezone"] = "UTC"
        if platform == "tiktok":
            payload["tiktokSettings"] = {
                "privacy_level": os.getenv("TIKTOK_PRIVACY_LEVEL", "SELF_ONLY").strip(),
                "allow_comment": True,
                "allow_duet": True,
                "allow_stitch": True,
                "content_preview_confirmed": True,
                "express_consent_given": True,
            }
        if platform == "youtube" and row.youtube_title:
            payload["title"] = row.youtube_title
        if platform == "youtube" and row.youtube_description:
            payload["description"] = row.youtube_description

        try:
            data = self._http_json("POST", "https://zernio.com/api/v1/posts",
                                   headers={"Authorization": f"Bearer {api_key}"}, payload=payload)
        except ZernioHTTPError as exc:
            # Ambiguous writes must not be retried automatically, even with --retry-failed.
            pending = exc.status >= 500 or exc.status in {408, 429}
            return PostResult(False, platform, pending=pending, error=self._safe_error(exc, api_key))
        except Exception as exc:
            return PostResult(False, platform, pending=True, error=self._safe_error(exc, api_key))
        post = data.get("post", data)
        post_id = post.get("_id") or post.get("id") or data.get("id")
        if not post_id:
            return PostResult(False, platform, pending=True, error="No Zernio post ID returned; check dashboard before retrying")
        post_id = str(post_id)
        # Return pending immediately so the caller can persist the post ID before polling.
        result = self._publication_result(post, platform, post_id, api_key)
        if "scheduledFor" in payload and result.pending:
            result.scheduled = True
        return result


class FacebookDirectAdapter:
    @staticmethod
    def _stub_external_id() -> str:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        return f"facebook_{ts}"

    @staticmethod
    def _http_json(method: str, url: str, *, headers: dict, payload: bytes) -> dict:
        req = Request(url=url, data=payload, headers=headers, method=method)
        try:
            with urlopen(req, timeout=300) as resp:
                raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
        except HTTPError as exc:
            details = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"{exc.code} {exc.reason}: {details}") from exc
        except URLError as exc:
            raise RuntimeError(f"Network error: {exc.reason}") from exc

    @staticmethod
    def _build_multipart_form(fields: dict[str, str], file_field: str, file_name: str, file_bytes: bytes) -> tuple[bytes, str]:
        boundary = f"===============codex_{uuid4().hex}=="
        parts: list[bytes] = []
        for name, value in fields.items():
            parts.extend(
                [
                    f"--{boundary}\r\n".encode("utf-8"),
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"),
                    str(value).encode("utf-8"),
                    b"\r\n",
                ]
            )
        content_type = YouTubeDirectAdapter._media_content_type(file_name)
        parts.extend(
            [
                f"--{boundary}\r\n".encode("utf-8"),
                (
                    f'Content-Disposition: form-data; name="{file_field}"; '
                    f'filename="{Path(file_name).name}"\r\n'
                ).encode("utf-8"),
                f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"),
                file_bytes,
                b"\r\n",
                f"--{boundary}--\r\n".encode("utf-8"),
            ]
        )
        return b"".join(parts), boundary

    @staticmethod
    def _media_bytes(row: ManifestRow, ctx: AdapterContext) -> tuple[bytes, str]:
        local_path = ctx.repo_root / row.video_file
        if local_path.exists():
            return local_path.read_bytes(), local_path.name

        media_url = row.zernio_media_url.strip()
        if not media_url:
            raise RuntimeError(f"Missing video file: {row.video_file}")

        source_path = Path(urlparse(media_url).path)
        source_name = source_path.name or row.video_file.name or "video.mp4"
        return YouTubeDirectAdapter._download_media(media_url), source_name

    def post(self, row: ManifestRow, ctx: AdapterContext) -> PostResult:
        if ctx.dry_run:
            return PostResult(True, "facebook", external_id=self._stub_external_id())

        page_id = row.facebook_page_id or os.getenv("FACEBOOK_PAGE_ID", "").strip()
        access_token = os.getenv("FACEBOOK_PAGE_ACCESS_TOKEN", "").strip()
        if not page_id:
            return PostResult(False, "facebook", error="Missing FACEBOOK_PAGE_ID")
        if not access_token:
            return PostResult(False, "facebook", error="Missing FACEBOOK_PAGE_ACCESS_TOKEN")

        try:
            media_bytes, source_name = self._media_bytes(row, ctx)
        except Exception as exc:  # noqa: BLE001
            return PostResult(False, "facebook", error=str(exc))

        graph_version = os.getenv("FACEBOOK_GRAPH_API_VERSION", "v23.0").strip() or "v23.0"
        description = f"{row.facebook_caption or row.caption} {row.hashtags}".strip()
        fields = {
            "access_token": access_token,
            "description": description,
            "published": "true",
        }
        body, boundary = self._build_multipart_form(fields, "source", source_name, media_bytes)
        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
        }
        url = f"https://graph.facebook.com/{graph_version}/{page_id}/videos"

        try:
            data = self._http_json("POST", url, headers=headers, payload=body)
            video_id = data.get("id") or data.get("video_id")
            if not video_id:
                return PostResult(False, "facebook", error=f"Unexpected Facebook response: {data}")
            return PostResult(
                True,
                "facebook",
                external_id=str(video_id),
                external_url=f"https://www.facebook.com/{page_id}/videos/{video_id}",
            )
        except Exception as exc:  # noqa: BLE001
            return PostResult(False, "facebook", error=str(exc))


class InstagramDirectAdapter:
    @staticmethod
    def _stub_external_id() -> str:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        return f"instagram_{ts}"

    @staticmethod
    def _http_json(method: str, url: str, *, payload: dict[str, str] | None = None) -> dict:
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = urlencode(payload).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = Request(url=url, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=300) as resp:
                raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
        except HTTPError as exc:
            details = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"{exc.code} {exc.reason}: {details}") from exc
        except URLError as exc:
            raise RuntimeError(f"Network error: {exc.reason}") from exc

    @staticmethod
    def _media_url(row: ManifestRow, ctx: AdapterContext) -> str:
        media_url = row.zernio_media_url.strip()
        if media_url:
            return media_url
        return ZernioAdapter()._upload_media_for_row(row, ctx)

    @staticmethod
    def _caption(row: ManifestRow) -> str:
        return f"{row.instagram_caption or row.caption} {row.hashtags}".strip()

    def _wait_for_container(self, graph_version: str, container_id: str, access_token: str) -> None:
        url = (
            f"https://graph.facebook.com/{graph_version}/{container_id}"
            f"?fields=status_code,status&access_token={quote(access_token)}"
        )
        max_attempts = int(os.getenv("INSTAGRAM_PUBLISH_STATUS_ATTEMPTS", "60").strip() or "60")
        delay = int(os.getenv("INSTAGRAM_PUBLISH_STATUS_DELAY_SECONDS", "10").strip() or "10")
        for _ in range(max_attempts):
            data = self._http_json("GET", url)
            status_code = str(data.get("status_code") or "").strip().upper()
            if status_code == "FINISHED":
                return
            if status_code in {"ERROR", "EXPIRED"}:
                raise RuntimeError(f"Instagram media container failed: {data}")
            time_module.sleep(delay)
        raise RuntimeError(f"Timed out waiting for Instagram media container {container_id}")

    def post(self, row: ManifestRow, ctx: AdapterContext) -> PostResult:
        if ctx.dry_run:
            return PostResult(True, "instagram", external_id=self._stub_external_id())

        ig_user_id = os.getenv("INSTAGRAM_USER_ID", "").strip()
        access_token = os.getenv("INSTAGRAM_ACCESS_TOKEN", "").strip()
        if not ig_user_id:
            return PostResult(False, "instagram", error="Missing INSTAGRAM_USER_ID")
        if not access_token:
            return PostResult(False, "instagram", error="Missing INSTAGRAM_ACCESS_TOKEN")

        try:
            media_url = self._media_url(row, ctx)
        except Exception as exc:  # noqa: BLE001
            return PostResult(False, "instagram", error=str(exc))

        graph_version = os.getenv("INSTAGRAM_GRAPH_API_VERSION", os.getenv("FACEBOOK_GRAPH_API_VERSION", "v25.0")).strip()
        graph_version = graph_version or "v25.0"
        create_url = f"https://graph.facebook.com/{graph_version}/{ig_user_id}/media"
        create_payload = {
            "access_token": access_token,
            "media_type": "REELS",
            "video_url": media_url,
            "caption": self._caption(row),
        }
        if os.getenv("INSTAGRAM_SHARE_TO_FEED", "true").strip().lower() in {"1", "true", "yes", "on"}:
            create_payload["share_to_feed"] = "true"

        try:
            create_data = self._http_json("POST", create_url, payload=create_payload)
            container_id = str(create_data.get("id") or "").strip()
            if not container_id:
                return PostResult(False, "instagram", error=f"Unexpected Instagram container response: {create_data}")

            self._wait_for_container(graph_version, container_id, access_token)

            publish_url = f"https://graph.facebook.com/{graph_version}/{ig_user_id}/media_publish"
            publish_data = self._http_json(
                "POST",
                publish_url,
                payload={"access_token": access_token, "creation_id": container_id},
            )
            media_id = publish_data.get("id")
            if not media_id:
                return PostResult(False, "instagram", error=f"Unexpected Instagram publish response: {publish_data}")
            return PostResult(True, "instagram", external_id=str(media_id))
        except Exception as exc:  # noqa: BLE001
            return PostResult(False, "instagram", error=f"{exc} | media_url={media_url}")


class YouTubeDirectAdapter:
    TRUTHY = {"1", "true", "yes", "on"}
    FALSEY = {"0", "false", "no", "off", ""}

    @staticmethod
    def _stub_external_id() -> str:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        return f"youtube_{ts}"

    @staticmethod
    def _http_json(method: str, url: str, *, headers: dict, payload: bytes | None = None) -> dict:
        req = Request(url=url, data=payload, headers=headers, method=method)
        try:
            with urlopen(req, timeout=300) as resp:
                raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
        except HTTPError as exc:
            details = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"{exc.code} {exc.reason}: {details}") from exc
        except URLError as exc:
            raise RuntimeError(f"Network error: {exc.reason}") from exc

    @staticmethod
    def _http_form(method: str, url: str, *, payload: dict[str, str]) -> dict:
        data = urlencode(payload).encode("utf-8")
        req = Request(
            url=url,
            data=data,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            method=method,
        )
        try:
            with urlopen(req, timeout=60) as resp:
                raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
        except HTTPError as exc:
            details = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"{exc.code} {exc.reason}: {details}") from exc
        except URLError as exc:
            raise RuntimeError(f"Network error: {exc.reason}") from exc

    @classmethod
    def _refresh_enabled(cls) -> bool:
        raw = os.getenv("YOUTUBE_AUTO_REFRESH", "").strip()
        if raw.lower() in cls.FALSEY:
            return False
        if raw.lower() in cls.TRUTHY:
            return True
        # Backward-compatible with a refresh token accidentally stored in this var.
        return True

    @classmethod
    def _refresh_token(cls) -> str:
        refresh_token = os.getenv("YOUTUBE_REFRESH_TOKEN", "").strip()
        if refresh_token:
            return refresh_token

        auto_refresh = os.getenv("YOUTUBE_AUTO_REFRESH", "").strip()
        if auto_refresh.lower() not in cls.TRUTHY | cls.FALSEY:
            return auto_refresh
        return ""

    def _access_token(self) -> str:
        if not self._refresh_enabled():
            return os.getenv("YOUTUBE_ACCESS_TOKEN", "").strip()

        refresh_token = self._refresh_token()
        client_id = os.getenv("YOUTUBE_CLIENT_ID", "").strip()
        client_secret = os.getenv("YOUTUBE_CLIENT_SECRET", "").strip()
        missing = [
            name
            for name, value in {
                "YOUTUBE_REFRESH_TOKEN": refresh_token,
                "YOUTUBE_CLIENT_ID": client_id,
                "YOUTUBE_CLIENT_SECRET": client_secret,
            }.items()
            if not value
        ]
        if missing:
            raise RuntimeError(f"Missing YouTube OAuth refresh config: {', '.join(missing)}")

        data = self._http_form(
            "POST",
            "https://oauth2.googleapis.com/token",
            payload={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
        access_token = str(data.get("access_token") or "").strip()
        if not access_token:
            raise RuntimeError(f"Unexpected YouTube token refresh response: {data}")
        return access_token

    @staticmethod
    def _build_multipart_body(metadata: dict, media_bytes: bytes, media_content_type: str) -> tuple[bytes, str]:
        boundary = f"===============codex_{uuid4().hex}=="
        meta_json = json.dumps(metadata, separators=(",", ":")).encode("utf-8")
        body = b"".join(
            [
                f"--{boundary}\r\n".encode("utf-8"),
                b"Content-Type: application/json; charset=UTF-8\r\n\r\n",
                meta_json,
                b"\r\n",
                f"--{boundary}\r\n".encode("utf-8"),
                f"Content-Type: {media_content_type}\r\n\r\n".encode("utf-8"),
                media_bytes,
                b"\r\n",
                f"--{boundary}--\r\n".encode("utf-8"),
            ]
        )
        return body, boundary

    @staticmethod
    def _media_content_type(source_name: str) -> str:
        guessed, _ = mimetypes.guess_type(source_name)
        return guessed or "video/mp4"

    @staticmethod
    def _download_media(url: str) -> bytes:
        req = Request(
            url=url,
            headers={
                "Accept": "video/*,*/*",
                "User-Agent": "Mozilla/5.0 (compatible; ReelsPublisher/1.0)",
            },
            method="GET",
        )
        try:
            with urlopen(req, timeout=300) as resp:
                return resp.read()
        except HTTPError as exc:
            details = exc.read().decode("utf-8", errors="replace")
            if exc.code in {401, 403}:
                try:
                    return YouTubeDirectAdapter._download_media_from_s3_url(url)
                except Exception as fallback_exc:  # noqa: BLE001
                    raise RuntimeError(
                        f"Failed to download YouTube media source: {exc.code} {exc.reason}: {details} "
                        f"| private S3 fallback failed: {fallback_exc}"
                    ) from exc
            raise RuntimeError(f"Failed to download YouTube media source: {exc.code} {exc.reason}: {details}") from exc
        except URLError as exc:
            raise RuntimeError(f"Failed to download YouTube media source: {exc.reason}") from exc

    @staticmethod
    def _s3_key_from_url(url: str) -> str:
        parsed = urlparse(url)

        public_base_url = os.getenv("MEDIA_S3_PUBLIC_BASE_URL", "").strip()
        if public_base_url:
            base = urlparse(public_base_url.rstrip("/") + "/")
            if parsed.scheme == base.scheme and parsed.netloc == base.netloc:
                base_path = base.path.rstrip("/")
                path = parsed.path
                if base_path and path.startswith(base_path + "/"):
                    path = path[len(base_path) :]
                return unquote(path.lstrip("/"))

        bucket = os.getenv("MEDIA_S3_BUCKET", "").strip()
        endpoint_url = os.getenv("MEDIA_S3_ENDPOINT_URL", "").strip()
        if bucket and endpoint_url:
            endpoint = urlparse(endpoint_url.rstrip("/") + "/")
            if parsed.scheme == endpoint.scheme and parsed.netloc == endpoint.netloc:
                path = unquote(parsed.path.lstrip("/"))
                bucket_prefix = f"{bucket}/"
                if path.startswith(bucket_prefix):
                    return path[len(bucket_prefix) :]

        return unquote(parsed.path.lstrip("/"))

    @staticmethod
    def _download_media_from_s3_url(url: str) -> bytes:
        bucket = os.getenv("MEDIA_S3_BUCKET", "").strip()
        region = os.getenv("MEDIA_S3_REGION", "us-east-1").strip()
        endpoint_url = os.getenv("MEDIA_S3_ENDPOINT_URL", "").strip()
        if not bucket:
            raise RuntimeError("Missing MEDIA_S3_BUCKET")

        try:
            import boto3  # type: ignore
        except ImportError as exc:
            raise RuntimeError("Install boto3 to enable private media download: pip install boto3") from exc

        key = YouTubeDirectAdapter._s3_key_from_url(url)
        if not key:
            raise RuntimeError(f"Could not derive S3 key from media URL: {url}")

        client = boto3.client("s3", region_name=region, endpoint_url=endpoint_url or None)
        obj = client.get_object(Bucket=bucket, Key=key)
        return obj["Body"].read()

    def _media_bytes(self, row: ManifestRow, ctx: AdapterContext) -> tuple[bytes, str, str]:
        local_path = ctx.repo_root / row.video_file
        if local_path.exists():
            source_name = local_path.name
            return local_path.read_bytes(), source_name, self._media_content_type(source_name)

        media_url = row.zernio_media_url.strip()
        if not media_url:
            raise RuntimeError(f"Missing video file: {row.video_file}")

        source_path = Path(urlparse(media_url).path)
        source_name = source_path.name or row.video_file.name or "video.mp4"
        return self._download_media(media_url), source_name, self._media_content_type(source_name)

    def check_publication(self, platform: str, video_id: str) -> PostResult:
        try:
            token = self._access_token()
            if not token:
                raise RuntimeError("Missing YouTube access token")
            data = self._http_json("GET", "https://www.googleapis.com/youtube/v3/videos?" +
                                   urlencode({"part": "status", "id": video_id}),
                                   headers={"Authorization": f"Bearer {token}"})
            items = data.get("items", [])
            status = items[0].get("status", {}) if items else {}
            state = status.get("uploadStatus")
            if state in {"failed", "rejected", "deleted"}:
                return PostResult(False, platform, external_id=video_id, error=f"YouTube upload {state}")
            if state == "processed" and status.get("privacyStatus") == "public":
                return PostResult(True, platform, external_id=video_id,
                                  external_url=f"https://www.youtube.com/watch?v={video_id}")
        except Exception:
            pass  # An unavailable read is not a reason to upload again.
        return PostResult(False, platform, external_id=video_id, pending=True,
                          error="Awaiting verified YouTube publication")

    def post(self, row: ManifestRow, ctx: AdapterContext, *, schedule: bool = False) -> PostResult:
        if ctx.dry_run:
            return PostResult(True, "youtube", external_id=self._stub_external_id())

        try:
            access_token = self._access_token()
        except Exception as exc:  # noqa: BLE001
            return PostResult(False, "youtube", error=str(exc))
        if not access_token:
            return PostResult(False, "youtube", error="Missing YOUTUBE_ACCESS_TOKEN")

        try:
            media_bytes, source_name, media_content_type = self._media_bytes(row, ctx)
        except Exception as exc:  # noqa: BLE001
            return PostResult(False, "youtube", error=str(exc))

        title = (row.youtube_title or row.caption or Path(source_name).stem).strip()
        description = row.youtube_description.strip() or f"{row.caption} {row.hashtags}".strip()
        if "#shorts" not in description.lower():
            description = f"{description}\n#Shorts".strip()

        metadata = {
            "snippet": {
                "title": title[:100],
                "description": description[:5000],
                "categoryId": os.getenv("YOUTUBE_CATEGORY_ID", "22").strip() or "22",
            },
            "status": {
                "privacyStatus": row.youtube_privacy or "public",
            },
        }

        scheduled = schedule and row.youtube_privacy == "public" and row.scheduled_at > datetime.now(timezone.utc)
        if scheduled:
            metadata["status"] = {"privacyStatus": "private",
                                  "publishAt": row.scheduled_at.astimezone(timezone.utc).isoformat()}
        body, boundary = self._build_multipart_body(metadata, media_bytes, media_content_type)
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": f"multipart/related; boundary={boundary}",
            "Accept": "application/json",
        }
        url = "https://www.googleapis.com/upload/youtube/v3/videos?part=snippet,status&uploadType=multipart"

        try:
            data = self._http_json("POST", url, headers=headers, payload=body)
            vid = data.get("id")
            if not vid:
                return PostResult(False, "youtube", pending=True, error="YouTube returned no video ID; verify before retrying")
            if scheduled:
                return PostResult(False, "youtube", external_id=str(vid), pending=True, scheduled=True,
                                  error="YouTube accepted advance scheduling")
            return PostResult(True, "youtube", external_id=str(vid), external_url=f"https://www.youtube.com/watch?v={vid}")
        except Exception:  # A request may have succeeded despite a transport failure.
            return PostResult(False, "youtube", pending=True, error="YouTube upload outcome unknown; verify before retrying")

