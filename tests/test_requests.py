"""Requests of the module: time limit, token only for SoundCloud, clean error texts, ffmpeg options.

No network: answers come from a fake adapter below `requests`, so redirects are really followed,
or from a server on 127.0.0.1.
"""

import io
import itertools
import socket
import subprocess
import sys
import types

import pytest
import requests
from requests.adapters import BaseAdapter

from soundcloud import interface, soundcloud_api
from soundcloud.interface import ModuleInterface
from soundcloud.soundcloud_api import SoundCloudWebAPI
from utils.models import CodecEnum, DownloadEnum

TOKEN = "2-123456-987654-FakeTokenForTests"
API = "https://api-v2.soundcloud.com/"
CDN = "https://cf-media.sndcdn.com/song?Policy=abc&Signature=SignedPart"


class ApiError(Exception):
    pass


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Nothing may leave the machine, not even when a fix is missing."""
    def local_only(host, *args, **kwargs):
        assert host in ("127.0.0.1", "localhost"), f"real connection to {host}"
        return getaddrinfo(host, *args, **kwargs)

    getaddrinfo = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", local_only)


class FakeAdapter(BaseAdapter):
    """Answers by address without the query: (status, headers, body) or an exception."""

    def __init__(self):
        super().__init__()
        self.answers = {}
        self.sent = []

    def send(self, request, timeout=None, **kwargs):
        self.sent.append(types.SimpleNamespace(url=request.url, token=request.headers.get("Authorization"), timeout=timeout))
        answer = self.answers[request.url.split("?")[0]]
        if isinstance(answer, Exception):
            raise answer
        response = requests.Response()
        response.status_code, headers, body = answer
        response.headers.update(headers)
        response.raw = io.BytesIO(body.encode())
        response.encoding = "utf-8"
        response.url, response.request = request.url, request
        return response

    def close(self):
        pass


@pytest.fixture
def web():
    api = SoundCloudWebAPI(TOKEN, ApiError)
    api.fake = FakeAdapter()
    api.s.mount("https://", api.fake)
    api.s.mount("http://", api.fake)
    return api


@pytest.fixture
def module(web, tmp_path, monkeypatch):
    options = types.SimpleNamespace(debug_mode=False)
    module = ModuleInterface(types.SimpleNamespace(module_error=ApiError, module_settings={}, orpheus_options=options))
    module.websession = web
    names = (str(tmp_path / f"temp{n}") for n in itertools.count())
    monkeypatch.setattr(interface, "create_temp_filename", lambda: next(names))
    return module


# --- 1. error texts ----------------------------------------------------------

@pytest.mark.parametrize("status", [401, 404])
def test_server_text_is_cleaned_and_shortened(web, status):
    body = f"\x1b[2J\x07bad\r\nline \u202e\x9b {TOKEN} OAuth other-secret eyJhbGciOi.eyJnZW8i.c2ln " + "x" * 5000
    web.fake.answers[API + "me"] = (status, {}, body)
    with pytest.raises(ApiError) as error:
        web.get_me()
    text = str(error.value)
    assert str(status) in text and "bad line" in text
    assert text.isprintable()
    assert len(text) < 500
    assert not [secret for secret in (TOKEN, "other-secret", "eyJ") if secret in text]


def test_status_stays_at_the_start_of_the_message(web):
    """The GUI recognises a rate limit by this."""
    web.fake.answers[API + "me"] = (429, {}, "slow down")
    with pytest.raises(ApiError, match="^429: slow down$"):
        web.get_me()


def test_a_token_at_the_cut_is_not_left_in_part(web):
    web.fake.answers[API + "me"] = (500, {}, "x" * 285 + " " + TOKEN)
    with pytest.raises(ApiError) as error:
        web.get_me()
    assert TOKEN[:8] not in str(error.value)


@pytest.mark.parametrize("typed", [f"OAuth {TOKEN}\n", f'"{TOKEN}"\n', f"{TOKEN} ", f"'OAuth  {TOKEN}'", f"\u200b{TOKEN}\r\n"])
def test_untidy_token_works_and_is_not_shown(web, typed):
    api = SoundCloudWebAPI(typed, ApiError)
    api.s = web.s
    web.fake.answers[API + "me"] = (401, {}, f"bad token {TOKEN}")
    with pytest.raises(ApiError) as error:
        api.get_me()
    assert TOKEN not in str(error.value)
    assert [r.token for r in web.fake.sent] == [f"OAuth {TOKEN}"]


def test_missing_token_is_no_login():
    assert SoundCloudWebAPI(None, ApiError).auth_header(API) == SoundCloudWebAPI(" ", ApiError).auth_header(API) == {}


def test_failed_connection_does_not_show_the_track_authorization(web):
    web.fake.answers[API + "media/1/hls"] = requests.ConnectionError(
        "Max retries exceeded with url: /media/1/hls?track_authorization=secret-part (Caused by ResponseError('too many 429 error responses'))")
    with pytest.raises(ApiError) as error:
        web.get_track_stream_link(API + "media/1/hls", "secret-part")
    assert "secret-part" not in str(error.value)
    assert "too many 429" in str(error.value)


# --- 2. time limit -----------------------------------------------------------

def test_every_request_has_a_time_limit(module):
    web = module.websession
    web.fake.answers.update({
        API + "me": (200, {}, "{}"),
        API + "next": (200, {}, "[]"),
        API + "tracks/1/download": (200, {}, '{"redirectUri": "%s"}' % CDN),
        CDN.split("?")[0]: (200, {"Content-Type": "audio/mpeg"}, "data"),
    })
    web.get_me()
    web._get(API + "next")
    track = {"id": 1, "title": "Song", "downloadable": True, "has_downloads_left": True, "created_at": "2026-01-02",
             "media": {"transcodings": [{}]}, "user": {"username": "U", "permalink": "u", "avatar_url": None}}
    assert module.get_track_info(1, None, None, data={1: track}).codec is CodecEnum.MP3
    assert len(web.fake.sent) == 4
    assert [r.timeout for r in web.fake.sent] == [soundcloud_api.TIMEOUT] * 4


def test_silent_server_is_given_up(monkeypatch):
    """A real connection to 127.0.0.1 that never answers: three attempts, then an error."""
    monkeypatch.setattr(soundcloud_api, "TIMEOUT", (0.2, 0.2), raising=False)
    # Without the fix the request would wait forever; then this ends the test.
    monkeypatch.setattr(socket.socket, "settimeout", _limited(socket.socket.settimeout))
    with socket.create_server(("127.0.0.1", 0)) as server:
        api = SoundCloudWebAPI("", ApiError)
        api.api_base = f"http://127.0.0.1:{server.getsockname()[1]}/"
        with pytest.raises(ApiError, match="(?i)timed out"):
            api.get_me()


def _limited(settimeout):
    def limited(self, value):
        assert value is not None, "request without a time limit"
        settimeout(self, value)
    return limited


# --- 3. token only for SoundCloud --------------------------------------------

@pytest.mark.parametrize("url, expected", [
    (API + "tracks", True),
    ("https://soundcloud.com/x", True),
    ("https://API-V2.SoundCloud.com:443/x", True),
    ("http://api-v2.soundcloud.com/x", False),
    ("https://api-v2.soundcloud.com:8443/x", False),
    ("https://evilsoundcloud.com/x", False),
    ("https://soundcloud.com.evil.example/x", False),
    ("https://evil.example/api-v2.soundcloud.com/", False),
    ("https://evil.example#.soundcloud.com/", False),
    ("https://evil.example\\@api-v2.soundcloud.com/", False),
    ("https://api-v2.soundcloud.com@evil.example/x", False),
    ("https://evil.example%2f.soundcloud.com/x", False),
    (CDN, False),
])
def test_token_goes_only_to_soundcloud(web, url, expected):
    web.fake.answers = _Any((200, {}, "[]"))
    web._get(url)
    assert [r.token for r in web.fake.sent] == [f"OAuth {TOKEN}" if expected else None]


class _Any(dict):
    def __init__(self, answer):
        super().__init__()
        self.answer = answer

    def __missing__(self, key):
        return self.answer


@pytest.mark.parametrize("target", ["https://evil.example/x", "http://api-v2.soundcloud.com/x"])
def test_token_is_dropped_on_a_redirect(web, target):
    web.fake.answers = {API + "me": (302, {"Location": target}, ""), target: (200, {}, "{}")}
    web.get_me()
    assert [(r.url.split("?")[0], r.token) for r in web.fake.sent] == [(API + "me", f"OAuth {TOKEN}"), (target, None)]


def test_token_is_not_sent_to_the_file_server(module):
    info = module.get_track_download(CDN, CDN, CodecEnum.MP3, "")
    assert info.download_type is DownloadEnum.URL and info.file_url == CDN
    assert not info.file_url_headers


def test_aac_file_is_loaded_by_the_core_without_token(module, monkeypatch):
    """By the core, because the GUI replaces its download function to be able to cancel."""
    calls = []
    monkeypatch.setattr(interface, "download_to_temp", lambda url, headers, extension: calls.append((url, headers)) or "temp.m4a")
    monkeypatch.setattr(interface, "ffmpeg", FakeFfmpeg())
    module.get_track_download(CDN, CDN, CodecEnum.AAC, "")
    assert calls == [(CDN, {})]


# --- 4. ffmpeg ---------------------------------------------------------------

class FakeFfmpeg:
    """Stands in for ffmpeg-python and notes the options."""

    class Error(Exception):
        pass

    def __init__(self, returncode=0, stderr=b""):
        self.returncode, self.stderr = returncode, stderr

    def input(self, url, **options):
        self.url, self.options = url, options
        return self

    def output(self, path, **options):
        return self

    def run(self):
        pass

    def run_async(self, **kwargs):
        return self

    def communicate(self, timeout=None):
        return b"", self.stderr


def _hls(module, monkeypatch, playlist=CDN, **result):
    fake = FakeFfmpeg(**result)
    monkeypatch.setattr(interface, "ffmpeg", fake)
    module.websession.fake.answers[API + "media/1/hls"] = (200, {}, '{"url": "%s"}' % playlist)
    info = module.get_track_download(API + "media/1/hls", None, CodecEnum.AAC, "auth", is_hls=True)
    return fake, info


def test_ffmpeg_may_not_open_files_or_plain_http(module, monkeypatch):
    options = _hls(module, monkeypatch)[0].options
    assert set(options["protocol_whitelist"].split(",")) == {"https", "tls", "tcp", "crypto"}


def test_ffmpeg_gets_no_token(module, monkeypatch):
    """ffmpeg sends its headers to every server the playlist names."""
    options = _hls(module, monkeypatch)[0].options
    assert TOKEN not in str(options)


def test_playlist_without_https_is_refused(module, monkeypatch):
    with pytest.raises(ApiError, match="HLS_INVALID_M3U8_URL") as error:
        _hls(module, monkeypatch, playlist="http://evil.example/a.m3u8?Signature=SignedPart")
    assert "SignedPart" not in str(error.value)


def test_part_left_out_is_an_error(module, monkeypatch):
    """Text of ffmpeg 9.0.2 for a part that is missing or not allowed, it still ends with 0."""
    stderr = (b"[file @ 1] Protocol 'file' not on whitelist 'https,tls,tcp,crypto'!\n"
              b"[in#0/hls @ 1] Failed to open segment 1 of playlist 0\n"
              b"[in#0/hls @ 1] Segment 1 of playlist 0 failed too many times, skipping")
    with pytest.raises(ApiError, match="incomplete"):
        _hls(module, monkeypatch, stderr=stderr)


@pytest.mark.parametrize("script, stalled", [
    # writes, then hangs like ffmpeg on a silent server
    ("import sys, time; f = open(sys.argv[1], 'wb'); f.write(b'x'); f.flush(); time.sleep(20)", True),
    # never writes
    ("import time; time.sleep(20)", True),
    # slow, but always something: longer than the limit in all
    ("import sys, time; f = open(sys.argv[1], 'wb', 0); [(f.write(b'x'), time.sleep(0.1)) for _ in range(30)]", False),
])
def test_silent_ffmpeg_is_ended_a_slow_one_is_not(module, monkeypatch, tmp_path, script, stalled):
    monkeypatch.setattr(interface, "STALL_LIMIT", 1, raising=False)
    processes = []

    class RealProcess(FakeFfmpeg):
        def output(self, path, **options):
            self.path = path
            return self

        def run_async(self, **kwargs):
            processes.append(subprocess.Popen([sys.executable, "-c", script, self.path], stdout=subprocess.PIPE, stderr=subprocess.PIPE))
            return processes[0]

    monkeypatch.setattr(interface, "ffmpeg", RealProcess())
    module.websession.fake.answers[API + "media/1/hls"] = (200, {}, '{"url": "%s"}' % CDN)
    try:
        if stalled:
            with pytest.raises(ApiError, match="No data for 1 seconds"):
                module.get_track_download(API + "media/1/hls", None, CodecEnum.AAC, "auth", is_hls=True)
            assert processes[0].poll() is not None
            assert list(tmp_path.iterdir()) == []
        else:
            info = module.get_track_download(API + "media/1/hls", None, CodecEnum.AAC, "auth", is_hls=True)
            assert info.download_type is DownloadEnum.TEMP_FILE_PATH
    finally:
        processes[0].kill()


@pytest.mark.parametrize("stderr", [
    b"[in#0/hls @ 1] Error during demuxing: I/O error",  # the playlist came without a Content-Length
    b"[in#0/hls @ 1] Failed to open segment 3 of playlist 0",  # the next try worked
])
def test_harmless_ffmpeg_message_is_no_error(module, monkeypatch, stderr):
    """ffmpeg 9.0.2 writes these for complete files."""
    info = _hls(module, monkeypatch, stderr=stderr)[1]
    assert info.download_type is DownloadEnum.TEMP_FILE_PATH


def test_ffmpeg_error_is_cleaned_and_keeps_its_end(module, monkeypatch):
    stderr = f"\x1b[31mnoise\n{'x' * 5000}\nError opening input file {CDN}.\nI/O error".encode()
    with pytest.raises(ApiError) as error:
        _hls(module, monkeypatch, returncode=1, stderr=stderr)
    text = str(error.value)
    assert text.endswith("I/O error") and text.isprintable() and len(text) < 600
    assert "SignedPart" not in text
