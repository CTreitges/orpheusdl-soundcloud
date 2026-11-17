"""Go+ previews and the stale public client id (no network).

Recorded response shapes of api-v2 (2026-11-17), with fake URLs and no token.
"""

import os
import types

import pytest

from orpheus import music_downloader
from soundcloud.interface import ModuleInterface
from soundcloud.soundcloud_api import SoundCloudWebAPI
from utils.models import CodecEnum, CodecOptions, ModuleModes, Oprinter, QualityEnum

CURRENT_ID = "A" * 32
FULL_FILE = b"the full track" * 20000


class ModuleError(Exception):
    pass


@pytest.fixture
def module():
    options = types.SimpleNamespace(debug_mode=False)
    return ModuleInterface(types.SimpleNamespace(module_error=ModuleError, module_settings={}, orpheus_options=options))


def transcoding(preset, protocol, snipped, duration):
    return {"url": f"https://api-v2.soundcloud.com/media/soundcloud:tracks:1/x/stream/{protocol}",
            "preset": preset, "duration": duration, "snipped": snipped,
            "format": {"protocol": protocol, "mime_type": "audio/mpeg"}, "quality": "sq"}


def track(policy, transcodings, duration):
    return {"id": 1, "title": "Dua Lipa - Houdini (Extended)", "policy": policy, "streamable": True,
            "downloadable": False, "has_downloads_left": False, "duration": duration,
            "full_duration": 353855, "media": {"transcodings": transcodings},
            "user": {"username": "Dua Lipa", "permalink": "dualipa", "avatar_url": None},
            "artwork_url": None, "track_authorization": "auth", "permalink_url": "https://soundcloud.com/x",
            "created_at": "2023-03-10T00:00:00Z"}


PREVIEW = track("SNIP", [transcoding("mp3_1_0", "hls", True, 30000),
                         transcoding("mp3_1_0", "progressive", True, 30000)], 30000)


def info_of(module, data):
    return module.get_track_info("1", QualityEnum.HIFI, CodecOptions(False, False), data={1: data})


# --- previews ----------------------------------------------------------------

def test_snipped_only_track_is_an_error_not_a_30_second_file(module):
    info = info_of(module, PREVIEW)
    assert info.error, "the 30 s preview was accepted as the whole track"
    assert "preview" in info.error.lower()


def test_full_track_still_picks_the_best_stream(module):
    data = track("ALLOW", [transcoding("aac_160k", "hls", False, 121546),
                           transcoding("aac_96k", "hls", False, 121546),
                           transcoding("abr_sq", "hls", False, 121546)], 121546)
    info = info_of(module, data)
    assert info.error is None
    assert info.codec == CodecEnum.AAC
    assert info.download_extra_kwargs["track_url"].endswith("/stream/hls")


def test_go_plus_full_stream_next_to_a_snipped_one_is_used(module):
    """With Go+ the full stream is offered; a leftover preview must not block it."""
    data = track("SNIP", [transcoding("aac_160k", "hls", False, 353855),
                          transcoding("mp3_1_0", "progressive", True, 30000)], 353855)
    info = info_of(module, data)
    assert info.error is None
    assert info.codec == CodecEnum.AAC


def test_preview_does_not_replace_an_existing_full_file(module, monkeypatch, tmp_path):
    """Through the real core: the list left the track out, the single request has only the preview."""
    settings = {
        "general": {"download_quality": "hifi", "progress_bar": False, "concurrent_downloads": 1},
        "formatting": {"track_filename_format": "{name}", "single_full_path_format": "{name}", "album_format": "{name}",
                       "playlist_format": "{name}", "enable_zfill": False, "force_album_format": False},
        "codecs": {"spatial_codecs": True, "proprietary_codecs": False},
        "covers": {"embed_cover": False, "save_external": False, "main_resolution": 100, "main_compression": "high"},
        "lyrics": {"embed_lyrics": False, "embed_synced_lyrics": False, "save_synced_lyrics": False},
        "playlist": {}, "artist_downloading": {}, "advanced": {"ignore_existing_files": False},
        "module_defaults": {"lyrics": "default", "covers": "default", "credits": "default"},
    }

    def download_file(_url, path, *_args, **_kwargs):
        with open(path, "wb") as file:
            file.write(b"preview" * 20000)
        return path

    monkeypatch.setattr(music_downloader, "download_file", download_file)
    progressive = dict(PREVIEW, media={"transcodings": [transcoding("mp3_1_0", "progressive", True, 30000)]})
    monkeypatch.setattr(module.websession, "_get",
                        lambda url, params=None: progressive if url == "tracks/1" else {"url": "https://cdn.example/x"})
    monkeypatch.chdir(tmp_path)
    service = types.SimpleNamespace(service_name="SoundCloud", module_supported_modes=ModuleModes.download, flags=0)
    downloader = music_downloader.Downloader(settings, {
        "module_list": {"soundcloud"}, "module_settings": {"soundcloud": service},
        "loaded_modules": {"soundcloud": module}, "module_loader": lambda _name: module,
    }, Oprinter(), str(tmp_path))
    downloader.service, downloader.service_name = module, "soundcloud"
    downloader.full_settings = {"global": settings, "modules": {}}
    existing = tmp_path / "Houdini (Extended).mp3"
    existing.write_bytes(FULL_FILE)

    downloader.download_track("1", album_location=str(tmp_path) + os.sep, extra_kwargs={"data": {1: {"id": 1}}})

    assert existing.read_bytes() == FULL_FILE


# --- the built-in client id is stale, every call without a token is 401 --------

class Response:
    def __init__(self, status, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self):
        self.urls = []

    def request(self, _method, url, params=None, headers=None, **_kw):
        self.urls.append(url)
        if url == "https://soundcloud.com/":
            return Response(200, text='<script crossorigin src="https://a-v2.sndcdn.com/assets/0-abc.js"></script>')
        if url.endswith(".js"):
            return Response(200, text=f'x={{client_id:"{CURRENT_ID}",y:1}}')
        if (params or {}).get("client_id") == CURRENT_ID:
            return Response(200, payload={"id": 1, "kind": "track"})
        return Response(401, text="")


def test_stale_public_client_id_is_replaced_once():
    api = SoundCloudWebAPI("", ModuleError)
    api.s = FakeSession()
    assert api._get("tracks/1") == {"id": 1, "kind": "track"}
    assert api.client_id == CURRENT_ID


def test_with_a_token_a_401_is_reported_not_retried():
    api = SoundCloudWebAPI("token-placeholder", ModuleError)
    api.s = FakeSession()
    with pytest.raises(ModuleError):
        api._get("tracks/1")
    assert "https://soundcloud.com/" not in api.s.urls
