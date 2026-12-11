import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from app.core.config import Settings

MAX_BYTES = 500 * 1024 * 1024
CHUNK_BYTES = 8 * 1024 * 1024
MAX_DURATION_MS = 30 * 60 * 1000
INPUT_OPTIONS = ("-protocol_whitelist", "file,pipe", "-format_whitelist", "mov,matroska,webm")
Box = tuple[float, float, float, float]


def video_path(settings: Settings, key: str) -> Path:
    return Path(settings.video_storage_dir) / "uploads" / key


async def run_media(*args: str, data: bytes | None = None) -> bytes:
    process = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(data), timeout=60)
        if process.returncode:
            raise ValueError("Tệp video hoặc ảnh không đọc được.")
        return output
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def video_duration(path: Path) -> int:
    raw = await run_media(
        "ffprobe",
        "-v",
        "error",
        *INPUT_OPTIONS,
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=codec_type:format=duration",
        "-of",
        "json",
        str(path),
    )
    metadata = json.loads(raw)
    duration = round(float(metadata.get("format", {}).get("duration", 0)) * 1000)
    if not metadata.get("streams") or not 0 < duration <= MAX_DURATION_MS:
        raise ValueError("Video phải có hình và thời lượng tối đa 30 phút.")
    return duration


@asynccontextmanager
async def sampled_frames(
    path: Path, interval: int, *, limit: int
) -> AsyncIterator[asyncio.StreamReader]:
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        *INPUT_OPTIONS,
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-vf",
        f"fps=1000/{interval}:start_time=0:round=up,scale=640:-2",
        "-frames:v",
        str(limit),
        "-threads",
        "1",
        "-c:v",
        "mjpeg",
        "-q:v",
        "4",
        "-f",
        "image2pipe",
        "pipe:1",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=2 * 1024 * 1024,
    )
    assert process.stdout is not None
    try:
        yield process.stdout
        if await asyncio.wait_for(process.wait(), timeout=15):
            raise ValueError("Không thể giải mã toàn bộ video.")
    finally:
        if process.returncode is None:
            process.kill()
            # Drain the pipe before waiting for the subprocess transport to close.
            await process.communicate()


async def jpeg_frames(reader: asyncio.StreamReader) -> AsyncIterator[bytes]:
    while True:
        try:
            frame = await asyncio.wait_for(reader.readuntil(b"\xff\xd9"), timeout=60)
        except asyncio.IncompleteReadError as exc:
            if exc.partial:
                raise ValueError("Frame JPEG không hoàn chỉnh.") from exc
            return
        if not frame.startswith(b"\xff\xd8"):
            raise ValueError("Frame JPEG không hợp lệ.")
        yield frame


async def make_webp(frame: bytes, box: Box | None) -> bytes:
    if box:
        x1, y1, x2, y2 = box
        frame = await run_media(
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "mjpeg",
            "-i",
            "pipe:0",
            "-vf",
            f"drawbox=x=iw*{x1}:y=ih*{y1}:w=iw*{x2 - x1}:h=ih*{y2 - y1}:color=lime:t=3",
            "-frames:v",
            "1",
            "-threads",
            "1",
            "-c:v",
            "mjpeg",
            "-q:v",
            "3",
            "-f",
            "mjpeg",
            "pipe:1",
            data=frame,
        )
    return await run_media("cwebp", "-quiet", "-q", "72", "-o", "-", "--", "-", data=frame)


def save_evidence(settings: Settings, key: str, content: bytes) -> None:
    if settings.evidence_bucket:
        from google.cloud import storage

        storage.Client().bucket(settings.evidence_bucket).blob(key).upload_from_string(
            content,
            content_type="image/webp",
            timeout=30,
        )
    else:
        path = Path(settings.video_storage_dir) / "evidence" / key
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(content)
        temporary.replace(path)


def read_evidence(settings: Settings, key: str) -> bytes:
    if settings.evidence_bucket:
        from google.cloud import storage

        return (
            storage.Client()
            .bucket(settings.evidence_bucket)
            .blob(key)
            .download_as_bytes(timeout=30)
        )
    return (Path(settings.video_storage_dir) / "evidence" / key).read_bytes()


async def write_webp(settings: Settings, key: str, frame: bytes, box: Box | None) -> int:
    content = await make_webp(frame, box)
    await asyncio.to_thread(save_evidence, settings, key, content)
    return len(content)
