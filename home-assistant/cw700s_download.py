#!/usr/bin/env python3

import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from urllib.parse import urljoin


SEGMENT_RETRIES = 3
SEGMENT_RETRY_DELAY = 1.5
FFPROBE_TIMEOUT = 20

_URL_QUERY_PATTERN = re.compile(r"(https?://[^\s\"'<>?]+)\?[^\s\"'<>]+")


def redact_urls(text: str) -> str:
    """Strip query strings from URLs so temporary signed links are not logged."""
    return _URL_QUERY_PATTERN.sub(r"\1?<redacted>", str(text or ""))


def _find_tool(name: str) -> str | None:
    for candidate in (
        shutil.which(name),
        f"/usr/bin/{name}",
        f"/usr/local/bin/{name}",
    ):
        if candidate and Path(candidate).exists():
            return str(candidate)
    return None


def download(url: str) -> bytes:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(request, timeout=40) as response:
        return response.read()


def download_with_retry(
    url: str,
    retries: int = SEGMENT_RETRIES,
    base_delay: float = SEGMENT_RETRY_DELAY,
) -> bytes:
    last_error: Exception | None = None

    for attempt in range(1, max(1, retries) + 1):
        try:
            return download(url)
        except Exception as error:
            last_error = error
            if attempt >= retries:
                break
            time.sleep(base_delay * attempt)

    raise RuntimeError(redact_urls(f"{type(last_error).__name__}: {last_error}"))


def run_ffmpeg(command: list[str]) -> None:
    result = subprocess.run(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        timeout=90,
    )

    if result.returncode != 0:
        raise RuntimeError(redact_urls(result.stderr[-2000:]))


def verify_video_file(
    video_file: Path,
    ffprobe: str | None = None,
) -> None:
    """Verify the merged MP4 is non-empty and contains a readable video stream."""
    if not video_file.exists() or video_file.stat().st_size <= 0:
        video_file.unlink(missing_ok=True)
        raise RuntimeError("合并后的视频文件为空")

    probe = ffprobe if ffprobe is not None else _find_tool("ffprobe")
    if not probe:
        print("提示：未找到 ffprobe，跳过视频流完整性校验。")
        return

    command = [
        probe,
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=codec_type",
        "-show_entries", "format=duration",
        "-of", "json",
        str(video_file),
    ]

    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=FFPROBE_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        video_file.unlink(missing_ok=True)
        raise RuntimeError("ffprobe 视频完整性校验超时") from error

    if result.returncode != 0:
        detail = redact_urls(result.stderr[-500:].strip())
        video_file.unlink(missing_ok=True)
        raise RuntimeError(f"视频完整性校验失败：{detail or 'ffprobe 返回非零状态'}")

    try:
        metadata = json.loads(result.stdout or "{}")
    except ValueError as error:
        video_file.unlink(missing_ok=True)
        raise RuntimeError("ffprobe 输出无法解析") from error

    streams = metadata.get("streams") or []
    if not streams:
        video_file.unlink(missing_ok=True)
        raise RuntimeError("视频完整性校验失败：未检测到有效视频流")

    raw_duration = (metadata.get("format") or {}).get("duration")
    if raw_duration not in (None, "", "N/A"):
        try:
            duration = float(raw_duration)
        except (TypeError, ValueError) as error:
            video_file.unlink(missing_ok=True)
            raise RuntimeError(f"视频完整性校验失败：时长异常 ({raw_duration})") from error
        if duration <= 0:
            video_file.unlink(missing_ok=True)
            raise RuntimeError(f"视频完整性校验失败：时长为 {duration}")


def _download_segment_with_retry(
    ffmpeg: str,
    key_hex: str,
    iv_hex: str,
    segment_url: str,
    segment_file: Path,
    index: int,
) -> None:
    last_error: Exception | None = None

    for attempt in range(1, SEGMENT_RETRIES + 1):
        try:
            segment_file.unlink(missing_ok=True)
            run_ffmpeg([
                ffmpeg,
                "-y",
                "-loglevel", "error",
                "-decryption_key", key_hex,
                "-decryption_iv", iv_hex,
                "-i", f"crypto+{segment_url}",
                "-map", "0",
                "-c", "copy",
                str(segment_file),
            ])

            if not segment_file.exists() or segment_file.stat().st_size == 0:
                raise RuntimeError(f"第 {index} 个片段为空")

            return
        except Exception as error:
            last_error = error
            segment_file.unlink(missing_ok=True)
            if attempt >= SEGMENT_RETRIES:
                break
            print(f"第 {index} 个片段第 {attempt} 次失败，正在重试……")
            time.sleep(SEGMENT_RETRY_DELAY * attempt)

    raise RuntimeError(
        redact_urls(
            f"第 {index} 个片段下载失败（已重试 {SEGMENT_RETRIES} 次）：{last_error}"
        )
    )


def main() -> int:
    if len(sys.argv) != 3:
        print("用法：cw700s_download.py <m3u8地址> <输出文件>")
        return 2

    playlist_url = sys.argv[1]
    output_file = Path(sys.argv[2])

    print("正在读取告警视频播放列表……")
    playlist = download_with_retry(playlist_url).decode("utf-8", errors="replace")

    key_match = re.search(
        r'#EXT-X-KEY:METHOD=AES-128,URI="([^"]+)",IV=(?:0x)?([0-9a-fA-F]+)',
        playlist,
    )
    if not key_match:
        print("错误：没有找到 AES-128 密钥和 IV")
        return 1

    key_url = urljoin(playlist_url, key_match.group(1))
    iv_hex = key_match.group(2).zfill(32)

    segments = [
        urljoin(playlist_url, line.strip())
        for line in playlist.splitlines()
        if line.strip()
        and not line.strip().startswith("#")
    ]

    if not segments:
        print("错误：播放列表中没有视频片段")
        return 1

    key = download_with_retry(key_url)
    if len(key) != 16:
        print(f"错误：AES 密钥长度异常：{len(key)} 字节")
        return 1

    ffmpeg = _find_tool("ffmpeg") or "/usr/bin/ffmpeg"
    output_file.parent.mkdir(parents=True, exist_ok=True)

    print(f"共发现 {len(segments)} 个视频片段。")

    with tempfile.TemporaryDirectory(prefix="cw700s_") as temp_name:
        temp_dir = Path(temp_name)
        decrypted_files: list[Path] = []

        for index, segment_url in enumerate(segments, start=1):
            segment_file = temp_dir / f"segment_{index:04d}.mp4"

            print(f"正在下载并解密：{index}/{len(segments)}")

            _download_segment_with_retry(
                ffmpeg=ffmpeg,
                key_hex=key.hex(),
                iv_hex=iv_hex,
                segment_url=segment_url,
                segment_file=segment_file,
                index=index,
            )

            decrypted_files.append(segment_file)

        concat_file = temp_dir / "concat.txt"

        with concat_file.open("w", encoding="utf-8") as file:
            for segment_file in decrypted_files:
                escaped = str(segment_file).replace("'", "'\\''")
                file.write(f"file '{escaped}'\n")

        print("正在合并全部视频片段……")

        run_ffmpeg([
            ffmpeg,
            "-y",
            "-loglevel", "error",
            "-f", "concat",
            "-safe", "0",
            "-i", str(concat_file),
            "-map", "0",
            "-c", "copy",
            "-movflags", "+faststart",
            str(output_file),
        ])

    print("正在校验视频完整性……")
    verify_video_file(output_file)

    print(f"完整告警视频下载成功：{output_file}")
    print(f"文件大小：{output_file.stat().st_size} 字节")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"处理失败：{redact_urls(str(error))}", file=sys.stderr)
        raise SystemExit(1)
