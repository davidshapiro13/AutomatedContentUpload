"""Prepare an Instagram-only copy when media exceeds Zernio's Reel limit."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

# Zernio rejected a 412 MB Reel with a 300 MB limit. Keep headroom.
MAX_BYTES = 290_000_000


def _storage():
    bucket = os.getenv("MEDIA_S3_BUCKET", "").strip()
    if not bucket:
        return None
    import boto3
    region = os.getenv("MEDIA_S3_REGION") or "us-east-1"
    endpoint = os.getenv("MEDIA_S3_ENDPOINT_URL") or None
    base = os.getenv("MEDIA_S3_PUBLIC_BASE_URL", "").rstrip("/")
    if not base:
        base = (f"{endpoint.rstrip('/')}/{bucket}" if endpoint else
                f"https://{bucket}.s3.{region}.amazonaws.com")
    return boto3.client("s3", region_name=region, endpoint_url=endpoint), bucket, base


def _source_key(url: str, base: str) -> str | None:
    # Only access a bucket object when the URL actually matches our configured base.
    source, origin = urlsplit(url), urlsplit(base)
    path = origin.path.rstrip("/") + "/"
    if (source.scheme, source.netloc) != (origin.scheme, origin.netloc) or not source.path.startswith(path):
        return None
    key = unquote(source.path[len(path):])
    return key or None


def _remote_size(url: str) -> int | None:
    try:
        with urlopen(Request(url, method="HEAD", headers={"User-Agent": "ReelsPublisher/1.0"}), timeout=30) as resp:
            size = int(resp.headers.get("Content-Length", 0))
            return size if size > 0 else None
    except (OSError, ValueError):
        return None


def compress_video(source: Path, output: Path) -> None:
    """Re-encode without altering the original; check the actual output size."""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise RuntimeError("Oversized Instagram video requires ffmpeg and ffprobe")
    duration = float(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(source)], text=True, timeout=60).strip())
    if duration <= 0:
        raise RuntimeError("Cannot determine Instagram video duration")
    for target, crf in [(min(240_000_000, MAX_BYTES * .8), 21),
                        (min(180_000_000, MAX_BYTES * .6), 24)]:
        kbps = min(20_000, max(250, int(target * 8 / duration / 1000) - 160))
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
             "-i", str(source), "-map", "0:v:0", "-map", "0:a:0?",
             "-vf", "scale=w='min(1080,iw)':h='min(1920,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2", "-c:v", "libx264",
             "-preset", "fast", "-crf", str(crf), "-maxrate", f"{kbps}k",
             "-bufsize", f"{kbps * 2}k", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(output)],
            check=True, timeout=900)
        if 0 < output.stat().st_size < MAX_BYTES:
            return
    raise RuntimeError("Instagram compression could not produce a video below the safe size limit")


def _upload_copy(path: Path, storage, identity: str) -> str:
    client, bucket, base = storage
    prefix = (os.getenv("MEDIA_S3_KEY_PREFIX") or "reels").strip("/")
    tag = hashlib.sha256(identity.encode()).hexdigest()[:12]
    key = f"{prefix}/instagram-{tag}-{uuid4().hex[:8]}.mp4"
    extra = {"ContentType": "video/mp4"}
    if os.getenv("MEDIA_S3_ACL"):
        extra["ACL"] = os.environ["MEDIA_S3_ACL"]
    client.upload_file(str(path), bucket, key, ExtraArgs=extra)
    if client.head_object(Bucket=bucket, Key=key)["ContentLength"] != path.stat().st_size:
        raise RuntimeError("Compressed Instagram upload size could not be verified")
    url = base + "/" + quote(key, safe="/")
    if _remote_size(url) == path.stat().st_size:
        return url
    # Some storage endpoints reject unauthenticated runner requests. Share only
    # this compressed object with Zernio via a short-lived, scoped URL.
    return client.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=3600)


def prepare_instagram_media(source_url: str, local_path: Path, identity: str) -> str | None:
    """Return original URL if small, a compressed-copy URL if oversized, or None
    for a small local file (the caller uses its normal upload path)."""
    if source_url:
        size = _remote_size(source_url)
        if size is not None and size < MAX_BYTES:
            return source_url
    elif local_path.is_file() and local_path.stat().st_size < MAX_BYTES:
        return None
    storage = _storage()
    with tempfile.TemporaryDirectory(prefix="reel-instagram-") as tmp:
        source = local_path
        if source_url:
            source = Path(tmp) / "source-video"
            key = _source_key(source_url, storage[2]) if storage else None
            if key:
                client, bucket, _ = storage
                size = client.head_object(Bucket=bucket, Key=key)["ContentLength"]
                if size < MAX_BYTES:
                    return source_url
                client.download_file(bucket, key, str(source))
            else:
                # Unknown length: download to measure rather than submit blindly.
                with urlopen(Request(source_url, headers={"User-Agent": "ReelsPublisher/1.0"}), timeout=60) as resp, source.open("wb") as out:
                    shutil.copyfileobj(resp, out)
                if source.stat().st_size < MAX_BYTES:
                    return source_url
        if not source.is_file():
            raise RuntimeError("Missing source video for Instagram")
        if not storage:
            raise RuntimeError("Oversized Instagram video requires configured MEDIA_S3_BUCKET and storage credentials")
        output = Path(tmp) / "compressed.mp4"
        compress_video(source, output)
        return _upload_copy(output, storage, identity)
