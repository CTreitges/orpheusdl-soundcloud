"""Go+ previews and the stale public client id -- no network.

Lives in modules/soundcloud/tests of an OrpheusDL checkout. Recorded
response shapes of api-v2 (2026-11-17), with
fake URLs and no token.

  python -m pytest modules/soundcloud/tests -q   (from the OrpheusDL root)
"""

import os
import sys

import pytest

TREE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, TREE)

from modules.soundcloud.interface import ModuleInterface  # noqa: E402
from modules.soundcloud.soundcloud_api import SoundCloudWebAPI  # noqa: E402
from utils.models import CodecEnum, CodecOptions, ModuleController, OrpheusOptions, QualityEnum  # noqa: E402

STALE_ID = "WU4bVxk5Df0g5JC8ULzW77Ry7OM10Lyj"
CURRENT_ID = "A" * 32


class ModuleError(Exception):
    pass


def interface(token=""):
    controller = ModuleController(
        module_settings={"web_access_token": token}, data_folder=".", extensions={},
        temporary_settings_controller=None,
        orpheus_options=OrpheusOptions(False, False, QualityEnum.HIFI, None),
        get_current_timestamp=lambda: 0, printer_controller=None, module_error=ModuleError,
    )
    return ModuleInterface(controller)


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


# -- finding 1: a Go+ track without Go+ downloads its 30 s preview silently -------

def test_snipped_only_track_is_an_error_not_a_30_second_file():
    data = track("SNIP", [transcoding("mp3_1_0", "hls", True, 30000),
                          transcoding("mp3_1_0", "progressive", True, 30000)], 30000)
    info = interface().get_track_info("1", QualityEnum.HIFI, CodecOptions(False, False), data={1: data})
    assert info.error, "the 30 s preview was accepted as the whole track"
    assert "preview" in info.error.lower()


def test_full_track_still_picks_the_best_stream():
    data = track("ALLOW", [transcoding("aac_160k", "hls", False, 121546),
                           transcoding("aac_96k", "hls", False, 121546),
                           transcoding("abr_sq", "hls", False, 121546)], 121546)
    info = interface().get_track_info("1", QualityEnum.HIFI, CodecOptions(False, False), data={1: data})
    assert info.error is None
    assert info.codec == CodecEnum.AAC
    assert info.download_extra_kwargs["track_url"].endswith("/stream/hls")


def test_go_plus_full_stream_next_to_a_snipped_one_is_used():
    """With Go+ the full stream is offered; a leftover preview must not block it."""
    data = track("SNIP", [transcoding("aac_160k", "hls", False, 353855),
                          transcoding("mp3_1_0", "progressive", True, 30000)], 353855)
    info = interface().get_track_info("1", QualityEnum.HIFI, CodecOptions(False, False), data={1: data})
    assert info.error is None
    assert info.codec == CodecEnum.AAC


# -- finding 2: the built-in public client id is stale, every call without a token is 401 --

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

    def get(self, url, params=None, headers=None, **_kw):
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
