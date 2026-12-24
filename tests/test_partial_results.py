"""Partly failed answers of SoundCloud: keep what is there and say what is missing (no network)."""

import types

import pytest

from soundcloud.interface import ModuleInterface
from soundcloud.soundcloud_api import SoundCloudWebAPI


class ApiError(Exception):
    pass


@pytest.fixture
def api(monkeypatch):
    """The API with canned answers: path -> JSON, or an exception to raise."""
    api = SoundCloudWebAPI("", ApiError)
    api.answers = {}

    def get(url, params=None):
        answer = api.answers[f"{url}?{params['ids']}" if params and "ids" in params else url]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(api, "_get", get)
    return api


def _track(track_id, title="Song", artist=None, username="Uploader"):
    return {
        "id": track_id, "title": title, "streamable": True, "created_at": "2026-01-02T00:00:00Z",
        "media": {"transcodings": [{"format": {"protocol": "progressive"}, "preset": "mp3_1_0", "url": "https://example.org/stream"}]},
        "artwork_url": None,
        "publisher_metadata": {"artist": artist} if artist else None,
        "user": {"username": username, "permalink": "uploader", "avatar_url": "https://example.org/a-large.jpg"},
    }


# --- playlists and albums ----------------------------------------------------

def test_missing_tracks_are_skipped_and_counted(api, capsys):
    api.answers["tracks?2,3"] = [_track(3)]
    tracks = api.get_tracks_from_tracklist([_track(1), {"id": 2}, {"id": 3}])
    assert list(tracks) == [1, 3]
    assert "1 of 3 tracks are not available" in capsys.readouterr().out


def test_complete_playlist_reports_nothing(api, capsys):
    api.answers["tracks?2"] = [_track(2)]
    assert list(api.get_tracks_from_tracklist([_track(1), {"id": 2}])) == [1, 2]
    assert capsys.readouterr().out == ""


# --- artists -----------------------------------------------------------------

@pytest.mark.parametrize("failing, working", [("albums", "tracks"), ("tracks", "albums")])
def test_one_failed_part_is_reported(api, capsys, failing, working):
    api.answers[f"users/7/{failing}"] = ApiError("500: server error")
    api.answers[f"users/7/{working}"] = [_track(1)]
    albums, tracks = api.get_user_albums_tracks("7")
    assert {"albums": albums, "tracks": tracks} == {failing: {}, working: {1: _track(1)}}
    out = capsys.readouterr().out
    assert f"{failing} failed: 500: server error" in out
    assert f"{working} failed" not in out


def test_restricted_part_is_reported(api, capsys):
    api.answers["users/7/albums"] = ApiError("This track is not available (e.g. restricted in your country)")
    api.answers["users/7/tracks"] = [_track(1)]
    api.get_user_albums_tracks("7")
    assert "albums not available (restricted" in capsys.readouterr().out


def test_fallback_to_top_tracks_is_reported(api, capsys):
    api.answers["users/7/albums"] = []
    api.answers["users/7/tracks"] = ApiError("403")
    api.answers["users/7/toptracks"] = [_track(1)]
    api.answers["users/7/spotlight"] = []
    assert list(api.get_user_albums_tracks("7")[1]) == [1]
    assert "using 1 top and spotlight tracks" in capsys.readouterr().out


def test_failed_second_page_keeps_the_first(api, capsys):
    api.answers["users/7/albums"] = []
    api.answers["users/7/tracks"] = {"collection": [_track(1), _track(2)], "next_href": "https://api-v2.soundcloud.com/next"}
    api.answers["https://api-v2.soundcloud.com/next"] = ApiError("502: bad gateway")
    assert list(api.get_user_albums_tracks("7")[1]) == [1, 2]
    out = capsys.readouterr().out
    assert "only the first 2 entries" in out and "502" in out


def test_all_pages_are_loaded_without_a_message(api, capsys):
    api.answers["users/7/albums"] = []
    api.answers["users/7/tracks"] = {"collection": [_track(1)], "next_href": "https://api-v2.soundcloud.com/next"}
    api.answers["https://api-v2.soundcloud.com/next"] = {"collection": [_track(2)], "next_href": None}
    assert list(api.get_user_albums_tracks("7")[1]) == [1, 2]
    assert capsys.readouterr().out == ""


# --- titles ------------------------------------------------------------------

@pytest.mark.parametrize("title, artist, username, expected", [
    ("Song A - Remix", None, "Uploader", "Song A - Remix"),
    ("Song B - Remix", None, "Uploader", "Song B - Remix"),
    ("Band - Song - Live", "Band", "Label", "Song - Live"),
    ("Band - Song - Remix", None, "band", "Song - Remix"),
    ("Ann & Bob - Song", "Ann & Bob", "Label", "Song"),
    ("Bob - Song", "Ann & Bob", "Label", "Song"),
    ("Other - Song", "Band", "Label", "Other - Song"),
    ("Band - ", "Band", "Label", "Band - "),
    ("Song", "Band", "Label", "Song"),
])
def test_only_the_artist_is_cut_from_the_title(title, artist, username, expected):
    options = types.SimpleNamespace(debug_mode=False)
    module = ModuleInterface(types.SimpleNamespace(module_error=ApiError, module_settings={}, orpheus_options=options))
    info = module.get_track_info(1, None, None, data={1: _track(1, title, artist, username)})
    assert info.name == expected
