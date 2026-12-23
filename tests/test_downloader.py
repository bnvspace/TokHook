import subprocess
import threading
import time
from http.client import IncompleteRead
from pathlib import Path
from types import SimpleNamespace

import pytest

from ttd_bot import camoufox_fallback, downloader
from ttd_bot.downloader import (
    MAX_IMAGE_BYTES,
    MAX_MEDIA_BYTES,
    TikTokDownloadError,
    _collect_downloaded_media,
    _extract_photo_image_urls,
    _read_response_limited,
    _run_yt_dlp,
    extract_tiktok_url,
    is_tiktok_photo_url,
    normalize_tiktok_download_url,
    resolve_tiktok_url,
)
from ttd_bot.camoufox_fallback import _extract_media_urls, _save_response_limited


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "держи https://www.tiktok.com/@someone/video/1234567890",
            "https://www.tiktok.com/@someone/video/1234567890",
        ),
        (
            "short link https://vm.tiktok.com/ZM1234567/",
            "https://vm.tiktok.com/ZM1234567/",
        ),
        (
            "https://vt.tiktok.com/ZSabc1234/?foo=bar",
            "https://vt.tiktok.com/ZSabc1234/?foo=bar",
        ),
    ],
)
def test_extract_tiktok_url_returns_first_valid_url(text: str, expected: str) -> None:
    assert extract_tiktok_url(text) == expected


def test_extract_tiktok_url_strips_trailing_punctuation() -> None:
    assert (
        extract_tiktok_url("смотри: https://www.tiktok.com/@name/video/42).")
        == "https://www.tiktok.com/@name/video/42"
    )


def test_extract_tiktok_url_returns_none_for_non_tiktok_text() -> None:
    assert extract_tiktok_url("https://example.com/video/42") is None


def test_extract_tiktok_url_rejects_lookalike_host() -> None:
    assert extract_tiktok_url("https://tiktok.com.evil.example/@name/video/42") is None


def test_normalize_tiktok_download_url_converts_photo_post_to_video_post() -> None:
    assert (
        normalize_tiktok_download_url(
            "https://www.tiktok.com/@mrfog/photo/7525699347456019726?is_from_webapp=1&sender_device=pc"
        )
        == "https://www.tiktok.com/@mrfog/video/7525699347456019726"
    )


def test_is_tiktok_photo_url_detects_photo_posts() -> None:
    assert is_tiktok_photo_url("https://www.tiktok.com/@mrfog/photo/7525699347456019726")
    assert not is_tiktok_photo_url("https://www.tiktok.com/@mrfog/video/7525699347456019726")


def test_extract_photo_image_urls_reads_image_post_data() -> None:
    webpage = """
    <script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">
    {
      "__DEFAULT_SCOPE__": {
        "webapp.video-detail": {
          "itemInfo": {
            "itemStruct": {
              "imagePost": {
                "images": [
                  {"imageURL": {"urlList": ["https://example.com/1.jpg", "https://backup/1.jpg"]}},
                  {"imageURL": {"urlList": ["https://example.com/2.webp"]}}
                ]
              }
            }
          }
        }
      }
    }
    </script>
    """

    assert _extract_photo_image_urls(webpage) == [
        "https://example.com/1.jpg",
        "https://example.com/2.webp",
    ]


def test_extract_media_urls_reads_video_and_image_post_data() -> None:
    webpage = """
    <script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">
    {
      "__DEFAULT_SCOPE__": {
        "webapp.video-detail": {
          "itemInfo": {
            "itemStruct": {
              "video": {
                "playAddr": {"urlList": ["https://cdn.example/video.mp4"]}
              },
              "imagePost": {
                "images": [
                  {"imageURL": {"urlList": ["https://cdn.example/image.jpg", "https://mirror.example/image.jpg"]}},
                  {"imageURL": {"urlList": ["https://cdn.example/second.jpg"]}}
                ]
              }
            }
          }
        }
      }
    }
    </script>
    """

    candidates = _extract_media_urls(webpage)

    assert candidates.videos == ["https://cdn.example/video.mp4"]
    assert candidates.images == ["https://cdn.example/image.jpg", "https://cdn.example/second.jpg"]


def test_resolve_tiktok_url_returns_redirect_target_for_short_link(monkeypatch: pytest.MonkeyPatch) -> None:
    class DummyResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def geturl(self) -> str:
            return "https://www.tiktok.com/@gallerieapp/photo/7634004117156908318?_r=1&_t=ZS-96CU8sYh4f2"

    monkeypatch.setattr(
        "ttd_bot.downloader._open_url",
        lambda url, cookies_path=None, referer=None, **kwargs: DummyResponse(),
    )

    assert resolve_tiktok_url("https://vt.tiktok.com/ZS9n2pqYV/") == (
        "https://www.tiktok.com/@gallerieapp/photo/7634004117156908318?_r=1&_t=ZS-96CU8sYh4f2"
    )


def test_resolve_tiktok_url_rejects_external_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    class DummyResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def geturl(self) -> str:
            return "https://example.com/redirected"

    monkeypatch.setattr(
        "ttd_bot.downloader._open_url",
        lambda url, cookies_path=None, referer=None, **kwargs: DummyResponse(),
    )

    with pytest.raises(TikTokDownloadError, match="перенаправляет"):
        resolve_tiktok_url("https://vt.tiktok.com/ZS9n2pqYV/")


def test_read_response_limited_stops_after_limit() -> None:
    class DummyResponse:
        headers: dict[str, str] = {}

        def read(self, size: int) -> bytes:
            return b"x" * (size + 1)

    assert _read_response_limited(DummyResponse(), 16) is None


def test_save_response_limited_streams_and_validates_media(tmp_path: Path) -> None:
    class DummyResponse:
        def __init__(self, chunks: list[bytes]) -> None:
            self.chunks = iter(chunks)

        def read(self, size: int) -> bytes:
            return next(self.chunks, b"")

    target = _save_response_limited(
        DummyResponse([b"\x00\x00\x00\x18ftyp", b"mp42payload"]),
        "https://cdn.tiktokcdn.com/video",
        tmp_path / "video_01",
        "video/mp4",
        {".mp4", ".mov", ".webm", ".mkv"},
        MAX_MEDIA_BYTES,
    )

    assert target is not None
    assert target.suffix == ".mp4"
    assert target.read_bytes() == b"\x00\x00\x00\x18ftypmp42payload"
    assert not (tmp_path / "video_01.part").exists()


def test_save_response_limited_removes_oversized_partial_file(tmp_path: Path) -> None:
    class DummyResponse:
        def read(self, size: int) -> bytes:
            return b"0123456789"

    target = _save_response_limited(
        DummyResponse(),
        "https://cdn.tiktokcdn.com/image.jpg",
        tmp_path / "image_01",
        "image/jpeg",
        {".jpg", ".jpeg", ".png", ".webp"},
        4,
    )

    assert target is None
    assert not (tmp_path / "image_01.part").exists()


def test_safe_redirect_handler_rejects_external_target() -> None:
    from ttd_bot.downloader import _SafeRedirectHandler

    handler = _SafeRedirectHandler(
        allowed_hosts={"tiktok.com"},
        public_media_only=False,
    )

    with pytest.raises(TikTokDownloadError, match="перенаправляет"):
        handler.redirect_request(
            SimpleNamespace(full_url="https://vt.tiktok.com/short/"),
            None,
            302,
            "Found",
            {},
            "https://example.com/redirected",
        )


def test_run_yt_dlp_stops_after_deadline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class FakeProcess:
        pid = 123
        returncode = None

        def poll(self):
            return None

        def kill(self):
            self.returncode = -9

        def communicate(self, timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired("yt_dlp", timeout)
            return "", ""

    process = FakeProcess()
    terminated: list[object] = []
    monkeypatch.setattr(
        "ttd_bot.downloader.subprocess.Popen",
        lambda *args, **kwargs: process,
    )
    monkeypatch.setattr(
        "ttd_bot.downloader._terminate_process_tree",
        lambda value: terminated.append(value),
    )

    error = _run_yt_dlp(
        "https://www.tiktok.com/@name/video/42",
        tmp_path,
        None,
        timeout=1,
    )

    assert error is not None
    assert "deadline" in str(error)
    assert terminated == [process, process]


def test_collect_media_ignores_oversize_files_and_external_paths(tmp_path: Path) -> None:
    inside = tmp_path / "ok.jpg"
    inside.write_bytes(b"jpg")
    oversized = tmp_path / "oversized.jpg"
    oversized.touch()
    with oversized.open("r+b") as file:
        file.truncate(MAX_IMAGE_BYTES + 1)
    outside = tmp_path.parent / "outside.mp4"
    outside.write_bytes(b"video")

    try:
        assert _collect_downloaded_media(tmp_path) == [inside]
    finally:
        outside.unlink(missing_ok=True)


def test_photos_download_in_parallel_and_keep_the_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    together = threading.Barrier(2, timeout=10)

    class DummyResponse:
        headers = {"Content-Type": "image/jpeg"}

        def __init__(self, content: bytes) -> None:
            self.content = content

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self, size: int) -> bytes:
            content, self.content = self.content, b""
            return content

    def open_url(url: str, **kwargs) -> DummyResponse:
        if url.endswith("broken"):
            raise OSError("no such photo")
        if url.endswith("cut-short"):
            raise IncompleteRead(b"half")
        # The first two photos wait for each other: one at a time they would never get through.
        if url.endswith(("photo-1", "photo-2")):
            together.wait()
        return DummyResponse(url.encode())

    monkeypatch.setattr(downloader, "_open_url", open_url)
    urls = [f"https://cdn.example/{name}" for name in ("photo-1", "photo-2", "broken", "cut-short", "photo-5")]

    images = downloader._download_photo_images(
        urls, "https://www.tiktok.com/@name/video/42", tmp_path, None, time.monotonic() + 30
    )

    assert [path.name for path in images] == ["image_01.jpg", "image_02.jpg", "image_05.jpg"]
    assert [path.read_bytes().decode() for path in images] == [urls[0], urls[1], urls[4]]


def test_photos_stop_at_the_deadline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    opened: list[str] = []
    monkeypatch.setattr(downloader, "_open_url", lambda url, **kwargs: opened.append(url))

    images = downloader._download_photo_images(
        ["https://cdn.example/1.jpg"], "https://www.tiktok.com/", tmp_path, None, time.monotonic() - 1
    )

    assert images == []
    assert opened == []


@pytest.mark.parametrize(("timeout", "worker_timeout"), [(60, 55), (4, 2)])
def test_camoufox_worker_stops_before_it_is_killed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, timeout: float, worker_timeout: float
) -> None:
    commands: list[list[str]] = []
    waits: list[float] = []

    class FakeProcess:
        pid = 123
        returncode = 0

        def communicate(self, timeout=None):
            waits.append(timeout)
            return "", ""

    def popen(command, **kwargs):
        commands.append(command)
        return FakeProcess()

    monkeypatch.setattr(camoufox_fallback.subprocess, "Popen", popen)
    monkeypatch.setattr(camoufox_fallback.time, "time", lambda: 1_000.0)

    camoufox_fallback._run_camoufox_process(
        page_url="https://www.tiktok.com/@name/video/42",
        download_dir=tmp_path,
        profile_dir=tmp_path / "profile",
        timeout=timeout,
    )

    assert float(commands[0][-1]) == 1_000 + worker_timeout
    assert waits == [timeout]


def test_camoufox_worker_failure_reason_is_logged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    process = SimpleNamespace(
        pid=123,
        returncode=1,
        communicate=lambda timeout=None: ("", "Traceback\nCamoufoxNotInstalled: no browser\n"),
    )
    monkeypatch.setattr(camoufox_fallback.subprocess, "Popen", lambda *args, **kwargs: process)

    media = camoufox_fallback._run_camoufox_process(
        page_url="https://www.tiktok.com/@name/video/42",
        download_dir=tmp_path,
        profile_dir=tmp_path / "profile",
        timeout=10,
    )

    assert media.is_empty
    assert "CamoufoxNotInstalled: no browser" in caplog.text


def test_camoufox_reads_the_page_when_navigation_never_finishes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    navigation_timeouts: list[int] = []

    class FakePage:
        def set_default_timeout(self, value) -> None: ...

        def set_default_navigation_timeout(self, value) -> None: ...

        def wait_for_timeout(self, value) -> None: ...

        def goto(self, url, wait_until, timeout) -> None:
            navigation_timeouts.append(timeout)
            raise RuntimeError("navigation timeout")

        def content(self) -> str:
            return (
                '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">'
                '{"video": {"playAddr": "https://cdn.example/video.mp4"}}</script>'
            )

        def locator(self, name):
            return SimpleNamespace(count=lambda: 0)

    class FakeContext:
        pages = [FakePage()]

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    found: list[str] = []

    def download_urls(context, candidates, **kwargs):
        found.extend(candidates.videos)
        return downloader.DownloadedMedia(videos=[], images=[])

    monkeypatch.setattr(camoufox_fallback, "_download_media_urls", download_urls)

    camoufox_fallback._download_with_camoufox(
        lambda **kwargs: FakeContext(),
        page_url="https://www.tiktok.com/@name/video/42",
        download_dir=tmp_path / "out",
        profile_dir=tmp_path / "profile",
        deadline=time.monotonic() + 55,
    )

    assert navigation_timeouts == [camoufox_fallback.MAX_NAVIGATION_SECONDS * 1000]
    assert found == ["https://cdn.example/video.mp4"]


def test_service_home_is_writable_for_the_browser() -> None:
    unit = (Path(__file__).resolve().parents[1] / "deploy" / "ttd-bot.service").read_text(encoding="utf-8")
    lines = unit.splitlines()
    home = next(line.removeprefix("Environment=HOME=") for line in lines if line.startswith("Environment=HOME="))
    writable = next(line.removeprefix("ReadWritePaths=") for line in lines if line.startswith("ReadWritePaths="))
    assert home in writable.split()
