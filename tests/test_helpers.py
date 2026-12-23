from __future__ import annotations

import ast
from datetime import datetime
import importlib.util
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any
import unittest


ROOT = Path(__file__).resolve().parents[1]
DOWNLOAD_SCRIPT = ROOT / "home-assistant" / "cw700s_download.py"
INIT_SCRIPT = ROOT / "custom_components" / "cw700s_downloader" / "__init__.py"


def _load_download_module():
    spec = importlib.util.spec_from_file_location("cw700s_download", DOWNLOAD_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_init_helpers(overrides: dict[str, Any]) -> dict[str, Any]:
    """Load pure helper functions from __init__.py without importing Home Assistant."""
    source = INIT_SCRIPT.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(INIT_SCRIPT))
    wanted = {
        "_rotate_log_if_needed",
        "_append_log",
        "_classify_event_group",
        "_scan_library_stats",
        "_compute_library_stats",
    }

    namespace: dict[str, Any] = {
        "Any": Any,
        "Path": Path,
        "datetime": datetime,
        "LOG_MAX_BYTES": 200,
        "LOG_BACKUP_COUNT": 3,
    }
    namespace.update(overrides)

    selected = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in wanted
    ]
    module_ast = ast.Module(body=selected, type_ignores=[])
    exec(compile(module_ast, str(INIT_SCRIPT), "exec"), namespace)
    return namespace


class DownloadHelperTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_download_module()

    def test_redact_urls_strips_query_strings(self) -> None:
        raw = (
            "Error fetching https://cdn.example.com/clip.m3u8?Signature=secret&Expires=123 "
            "and http://example.org/key?token=abc"
        )
        redacted = self.mod.redact_urls(raw)
        self.assertNotIn("secret", redacted)
        self.assertNotIn("token=abc", redacted)
        self.assertIn("https://cdn.example.com/clip.m3u8?<redacted>", redacted)
        self.assertIn("http://example.org/key?<redacted>", redacted)

    def test_verify_video_file_rejects_empty_and_corrupt(self) -> None:
        ffprobe = shutil.which("ffprobe")
        if not ffprobe:
            self.skipTest("ffprobe is not installed")

        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty.mp4"
            empty.write_bytes(b"")
            with self.assertRaises(RuntimeError):
                self.mod.verify_video_file(empty, ffprobe=ffprobe)
            self.assertFalse(empty.exists())

            corrupt = Path(tmp) / "corrupt.mp4"
            corrupt.write_bytes(b"not a real mp4 file" * 50)
            with self.assertRaises(RuntimeError):
                self.mod.verify_video_file(corrupt, ffprobe=ffprobe)
            self.assertFalse(corrupt.exists())

    def test_verify_video_file_accepts_valid_mp4(self) -> None:
        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            self.skipTest("ffmpeg/ffprobe is not installed")

        with tempfile.TemporaryDirectory() as tmp:
            valid = Path(tmp) / "valid.mp4"
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-loglevel", "error",
                    "-f", "lavfi",
                    "-i", "color=c=black:s=64x64:d=0.5",
                    "-c:v", "libx264",
                    "-pix_fmt", "yuv420p",
                    str(valid),
                ],
                check=True,
                timeout=30,
            )
            self.mod.verify_video_file(valid, ffprobe=ffprobe)
            self.assertTrue(valid.exists())


class IntegrationHelperTests(unittest.TestCase):
    def test_classify_event_group_handles_composite_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            helpers = _load_init_helpers(
                {
                    "DESTINATION_ROOT": root,
                    "LOG_FILE": root / "sync.log",
                }
            )
            classify = helpers["_classify_event_group"]
            self.assertEqual("people_motion", classify("PeopleMotion"))
            self.assertEqual("people_motion", classify("ObjectMotion_PeopleMotion"))
            self.assertEqual("people_motion", classify("PeopleMotion_ObjectMotion"))
            self.assertEqual("object_motion", classify("ObjectMotion"))
            self.assertEqual("other_motion", classify("Sound"))

    def test_compute_library_stats_from_state_without_disk_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            helpers = _load_init_helpers(
                {
                    "DESTINATION_ROOT": root,
                    "LOG_FILE": root / "sync.log",
                }
            )
            compute = helpers["_compute_library_stats"]
            state = {
                "events": {
                    "1": {
                        "status": "downloaded",
                        "size_bytes": 1024 * 1024,
                        "event_type": "PeopleMotion",
                        "create_time": 1000,
                        "local_time": "2026-12-01 08:00:00",
                        "output_path": str(root / "PeopleMotion/2026-12-01/a.mp4"),
                    },
                    "2": {
                        "status": "downloaded",
                        "size_bytes": 2 * 1024 * 1024,
                        "event_type": "ObjectMotion_PeopleMotion",
                        "create_time": 2000,
                        "local_time": "2026-12-02 09:00:00",
                        "output_path": str(
                            root / "ObjectMotion_PeopleMotion/2026-12-02/b.mp4"
                        ),
                    },
                    "3": {
                        "status": "downloaded",
                        "size_bytes": 3 * 1024 * 1024,
                        "event_type": "ObjectMotion",
                        "create_time": 1500,
                        "local_time": "2026-12-01 12:00:00",
                        "output_path": str(root / "ObjectMotion/2026-12-01/c.mp4"),
                    },
                    "4": {
                        "status": "failed",
                        "size_bytes": 0,
                        "event_type": "ObjectMotion",
                    },
                }
            }
            stats = compute(state)
            self.assertEqual(3, stats["total_videos"])
            self.assertEqual(2, stats["people_motion"])
            self.assertEqual(1, stats["object_motion"])
            self.assertEqual(0, stats["other_motion"])
            self.assertEqual(6 * 1024 * 1024, stats["storage_bytes"])
            self.assertEqual(6.0, stats["storage_mb"])
            self.assertEqual("2026-12-02 09:00:00", stats["latest_file_time"])
            self.assertIn("ObjectMotion_PeopleMotion", stats["latest_file"])

    def test_compute_library_stats_falls_back_to_disk_when_state_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clip_dir = root / "PeopleMotion_ObjectMotion" / "2026-12-03"
            clip_dir.mkdir(parents=True)
            (clip_dir / "clip.mp4").write_bytes(b"123456")
            (clip_dir / "skip.downloading.mp4").write_bytes(b"123")

            helpers = _load_init_helpers(
                {
                    "DESTINATION_ROOT": root,
                    "LOG_FILE": root / "sync.log",
                }
            )
            stats = helpers["_compute_library_stats"]({"events": {}})
            self.assertEqual(1, stats["total_videos"])
            self.assertEqual(1, stats["people_motion"])
            self.assertEqual(0, stats["other_motion"])
            self.assertEqual(6, stats["storage_bytes"])

    def test_append_log_rotates_when_exceeding_max_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_file = root / "cw700s_sync.log"
            helpers = _load_init_helpers(
                {
                    "DESTINATION_ROOT": root,
                    "LOG_FILE": log_file,
                    "LOG_MAX_BYTES": 120,
                    "LOG_BACKUP_COUNT": 2,
                }
            )
            append_log = helpers["_append_log"]
            for i in range(10):
                append_log(f"line-{i}-" + ("x" * 60))

            self.assertTrue(log_file.exists())
            self.assertTrue(root.joinpath("cw700s_sync.log.1").exists())
            self.assertTrue(root.joinpath("cw700s_sync.log.2").exists())
            self.assertFalse(root.joinpath("cw700s_sync.log.3").exists())


if __name__ == "__main__":
    unittest.main()
