import csv
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from src.reels_publisher.adapters import AdapterContext, ZernioAdapter, ZernioHTTPError, YouTubeDirectAdapter
from src.reels_publisher.instagram_media import prepare_instagram_media, compress_video, _source_key
from src.reels_publisher.models import ManifestRow, PostResult
from src.reels_publisher.pipeline import process_due_posts, _can_schedule_ahead
from src.reels_publisher.state import load_state, record_result, pending_result, save_state


def row(**kwargs):
    fields = dict(row_id="manifest.csv:2", video_file=Path("videos/clip.mp4"), caption="Caption",
                  hashtags="#test", post_to_tiktok=False, post_to_instagram=True,
                  post_to_facebook=False, post_to_youtube=False,
                  scheduled_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
                  status="ready", notes="", zernio_media_url="https://media.example/reels/clip.mp4")
    fields.update(kwargs)
    return ManifestRow(**fields)


class MediaTests(unittest.TestCase):
    def test_small_remote_is_not_reencoded(self):
        with patch("src.reels_publisher.instagram_media._remote_size", return_value=100_000_000):
            self.assertEqual(prepare_instagram_media(row().zernio_media_url, Path("absent"), "test"),
                             row().zernio_media_url)

    def test_owned_oversized_remote_uses_storage_and_new_copy(self):
        client = Mock()
        client.head_object.return_value = {"ContentLength": 412_000_000}
        def download(bucket, key, destination):
            Path(destination).write_bytes(b"original")
        client.download_file.side_effect = download
        with patch("src.reels_publisher.instagram_media._remote_size", return_value=None), \
             patch("src.reels_publisher.instagram_media._storage", return_value=(client, "bucket", "https://media.example")), \
             patch("src.reels_publisher.instagram_media.compress_video") as compress, \
             patch("src.reels_publisher.instagram_media._upload_copy", return_value="https://media.example/compressed.mp4") as upload:
            self.assertEqual(prepare_instagram_media(row().zernio_media_url, Path("absent"), "test"),
                             "https://media.example/compressed.mp4")
            client.download_file.assert_called_once()
            self.assertEqual(client.download_file.call_args.args[:2], ("bucket", "reels/clip.mp4"))
            compress.assert_called_once()
            upload.assert_called_once()

    def test_storage_url_matching(self):
        self.assertEqual(_source_key("https://media.example/base/reels/clip%20one.mp4", "https://media.example/base"),
                         "reels/clip one.mp4")
        self.assertIsNone(_source_key("https://other.example/base/reels/clip.mp4", "https://media.example/base"))

    def test_real_encoder_preserves_original_and_produces_mp4(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp)/"source.mp4", Path(tmp)/"copy.mp4"
            subprocess.run(["ffmpeg","-hide_banner","-loglevel","error","-f","lavfi","-i",
                            "testsrc2=size=320x480:rate=15","-t","1","-c:v","libx264",str(src)], check=True)
            before = src.read_bytes()
            compress_video(src, dst)
            self.assertEqual(src.read_bytes(), before)
            self.assertGreater(dst.stat().st_size, 0)
            subprocess.run(["ffprobe","-v","error",str(dst)], check=True)


class StatusTests(unittest.TestCase):
    @patch.dict(os.environ, {"ZERNIO_API_KEY":"test-key"})
    def test_post_id_is_pending_not_success(self):
        adapter = ZernioAdapter()
        with patch.object(adapter, "_resolve_destination", return_value=("profile","account")), \
             patch("src.reels_publisher.adapters.prepare_instagram_media", return_value="https://media.example/compressed.mp4"), \
             patch.object(adapter, "_http_json", return_value={"post":{"_id":"abc","status":"publishing",
                          "platforms":[{"platform":"instagram","status":"processing"}]}}) as api:
            result = adapter.post(row(), AdapterContext(False, Path(".")), "instagram")
            self.assertTrue(result.pending)
            self.assertFalse(result.success)
            self.assertEqual(result.external_id, "abc")
            payload = api.call_args.kwargs["payload"]
            self.assertTrue(payload["publishNow"])
            self.assertEqual(payload["mediaItems"][0]["url"],"https://media.example/compressed.mp4")

    @patch.dict(os.environ, {"ZERNIO_API_KEY":"test-key"})
    def test_publication_check_saves_link_and_failure(self):
        adapter = ZernioAdapter()
        with patch.object(adapter,"_http_json",return_value={"post":{"status":"published","platforms":[
            {"platform":"instagram","status":"published","platformPostUrl":"https://www.instagram.com/reel/test/"}]}}):
            result = adapter.check_publication("instagram", "abc")
            self.assertTrue(result.success)
            self.assertEqual(result.external_url,"https://www.instagram.com/reel/test/")
        with patch.object(adapter,"_http_json",return_value={"post":{"status":"failed","platforms":[
            {"platform":"instagram","status":"failed","errorMessage":"Video too large"}]}}):
            result = adapter.check_publication("instagram", "abc")
            self.assertFalse(result.success)
            self.assertFalse(result.pending)
            self.assertIn("too large", result.error)

    @patch.dict(os.environ, {"ZERNIO_API_KEY":"test-key"})
    def test_ambiguous_request_blocks_duplicate(self):
        adapter = ZernioAdapter()
        with patch.object(adapter,"_resolve_destination",return_value=("profile","account")), \
             patch("src.reels_publisher.adapters.prepare_instagram_media",return_value=row().zernio_media_url), \
             patch.object(adapter,"_http_json",side_effect=ZernioHTTPError(503,"temporary error")):
            result = adapter.post(row(),AdapterContext(False,Path(".")),"instagram")
            self.assertTrue(result.pending)
            self.assertIsNone(result.external_id)

    @patch.dict(os.environ, {"ZERNIO_API_KEY":"test-key"})
    def test_tiktok_uses_original_media_and_verifies_status(self):
        adapter = ZernioAdapter()
        with patch.object(adapter, "_resolve_destination", return_value=("profile","account")), \
             patch("src.reels_publisher.adapters.prepare_instagram_media") as prepare, \
             patch.object(adapter, "_http_json", return_value={"post":{"_id":"tt","status":"published",
                 "platforms":[{"platform":"tiktok","status":"published"}]}}) as api:
            result = adapter.post(row(),AdapterContext(False,Path(".")),"tiktok")
            self.assertTrue(result.success)
            prepare.assert_not_called()
            self.assertEqual(api.call_args.kwargs["payload"]["mediaItems"][0]["url"],row().zernio_media_url)

    @patch.dict(os.environ, {"ZERNIO_API_KEY":"test-key"})
    def test_pipeline_resume_does_not_repost_and_dry_run_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest, state_file = root/"manifest.csv",root/"state.json"
            fields = ["video_file","caption","hashtags","post_to_tiktok","post_to_instagram","post_to_youtube",
                      "scheduled_at","status","notes","zernio_media_url"]
            with manifest.open("w",newline="") as f:
                writer=csv.DictWriter(f,fieldnames=fields); writer.writeheader()
                writer.writerow(dict(video_file="videos/clip.mp4",caption="Caption",hashtags="#test",
                    post_to_tiktok="false",post_to_instagram="true",post_to_youtube="false",
                    scheduled_at=row().scheduled_at.isoformat(),status="ready",notes="",zernio_media_url=row().zernio_media_url))
            state={"posts":{}}
            record_result(state,row(),PostResult(False,"instagram",external_id="abc",pending=True))
            save_state(state_file,state)
            before=state_file.read_bytes()
            with patch("src.reels_publisher.pipeline.ZernioAdapter.post") as post, \
                 patch("src.reels_publisher.pipeline.ZernioAdapter.check_publication",
                       return_value=PostResult(True,"instagram",external_id="abc",external_url="https://www.instagram.com/reel/test/")) as check:
                process_due_posts(manifest,state_file,root,True)
                self.assertEqual(state_file.read_bytes(),before)
                self.assertFalse(check.called)
                result=process_due_posts(manifest,state_file,root,False,retry_failed=True)
                self.assertFalse(post.called)
                check.assert_called_once_with("instagram","abc")
                self.assertEqual(result["success"],1)
                self.assertIn("posted",manifest.read_text())
                self.assertIsNone(pending_result(load_state(state_file),row(),"instagram"))

class AdvanceSchedulingTests(unittest.TestCase):
    def test_explicit_opt_in_only(self):
        now = datetime.now(timezone.utc)
        future = now + timedelta(hours=1)
        self.assertFalse(_can_schedule_ahead(row(scheduled_at=future), now))
        self.assertTrue(_can_schedule_ahead(row(scheduled_at=future, notes="native-schedule-v1"), now))
        self.assertFalse(_can_schedule_ahead(row(scheduled_at=now, notes="native-schedule-v1"), now))

    @patch.dict(os.environ, {"ZERNIO_API_KEY": "test-key"})
    def test_future_zernio_uses_scheduledFor_and_not_publishNow(self):
        future = datetime.now(timezone.utc) + timedelta(hours=1)
        adapter = ZernioAdapter()
        with patch.object(adapter, "_resolve_destination", return_value=("p", "a")), \
             patch("src.reels_publisher.adapters.prepare_instagram_media", return_value="https://media.example/c.mp4"), \
             patch.object(adapter, "_http_json", return_value={"post": {"_id":"sched","status":"scheduled"}}) as api:
            result = adapter.post(row(scheduled_at=future), AdapterContext(False, Path(".")), "instagram", schedule=True)
            payload = api.call_args.kwargs["payload"]
            self.assertNotIn("publishNow", payload)
            self.assertEqual(payload["scheduledFor"], future.isoformat())
            self.assertTrue(result.pending)
            self.assertTrue(result.scheduled)
            self.assertFalse(result.success)

    def test_youtube_public_video_is_uploaded_private_with_publishAt(self):
        future = datetime.now(timezone.utc) + timedelta(hours=1)
        adapter = YouTubeDirectAdapter()
        with patch.object(adapter, "_access_token", return_value="test"), \
             patch.object(adapter, "_media_bytes", return_value=(b"test","clip.mp4","video/mp4")), \
             patch.object(adapter, "_build_multipart_body", return_value=(b"body","boundary")) as body, \
             patch.object(adapter, "_http_json", return_value={"id":"video123"}):
            result = adapter.post(row(scheduled_at=future), AdapterContext(False, Path(".")), schedule=True)
            self.assertEqual(body.call_args.args[0]["status"], {"privacyStatus":"private","publishAt":future.isoformat()})
            self.assertTrue(result.pending)
            self.assertTrue(result.scheduled)
            self.assertFalse(result.success)
        with patch.object(adapter,"_access_token",return_value="test"), \
             patch.object(adapter,"_http_json",return_value={"items":[{"status":{"privacyStatus":"public","uploadStatus":"processed"}}]}):
            self.assertTrue(adapter.check_publication("youtube","video123").success)

    @patch.dict(os.environ, {"ZERNIO_API_KEY": "test-key"})
    def test_pipeline_does_not_recreate_future_scheduled_post(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest, state_file = root/"manifest.csv", root/"state.json"
            future = datetime.now(timezone.utc) + timedelta(hours=1)
            fields = ["video_file","caption","hashtags","post_to_tiktok","post_to_instagram","post_to_youtube",
                      "scheduled_at","status","notes","zernio_media_url"]
            with manifest.open("w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=fields); w.writeheader()
                w.writerow(dict(video_file="videos/clip.mp4",caption="Caption",hashtags="#test",
                    post_to_tiktok="false",post_to_instagram="true",post_to_youtube="false",
                    scheduled_at=future.isoformat(),status="ready",notes="native-schedule-v1",zernio_media_url=row().zernio_media_url))
            with patch("src.reels_publisher.pipeline.ZernioAdapter.post",
                       return_value=PostResult(False,"instagram",external_id="sched",pending=True,scheduled=True)) as post, \
                 patch("src.reels_publisher.pipeline.ZernioAdapter.check_publication") as check:
                process_due_posts(manifest,state_file,root,False)
                process_due_posts(manifest,state_file,root,False)
                post.assert_called_once()
                check.assert_not_called()
                self.assertTrue(post.call_args.kwargs["schedule"])
                self.assertIn("ready",manifest.read_text())

if __name__ == "__main__":
    unittest.main()
