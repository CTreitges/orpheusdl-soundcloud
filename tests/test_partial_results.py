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


@pytest.fixture
def module(api):
    options = types.SimpleNamespace(debug_mode=False)
    module = ModuleInterface(types.SimpleNamespace(module_error=ApiError, module_settings={}, orpheus_options=options))
    module.websession = api
    return module


# --- playlists and albums ----------------------------------------------------

def test_missing_tracks_do_not_abort_the_list(api, capsys):
    api.answers["tracks?2,3"] = [_track(3)]
    tracks = api.get_tracks_from_tracklist([_track(1), {"id": 2}, {"id": 3}], "My list")
    assert tracks == {1: _track(1), 2: {"id": 2}, 3: _track(3)}
    assert "My list: 1 of 3 tracks are probably deleted" in capsys.readouterr().out


def test_missing_track_stays_in_the_playlist_and_fails_alone(module):
    """The core deletes files of tracks that are no longer in the list (playlist.sync_remove_orphaned)."""
    module.websession.answers["tracks?2,3"] = [_track(3)]
    module.websession.answers["tracks/2"] = ApiError("404")
    playlist = {"title": "My list", "user": _track(1)["user"], "artwork_url": None, "created_at": "2026-01-02",
                "tracks": [_track(1), {"id": 2}, {"id": 3}]}
    info = module.get_playlist_info(9, {9: playlist})
    assert info.tracks == [1, 2, 3]
    with pytest.raises(ApiError):
        module.get_track_info(2, None, None, **info.track_extra_kwargs)
    assert module.get_track_info(3, None, None, **info.track_extra_kwargs).tags.track_number == 3


def _playlist(**changes):
    return {"title": "My list", "user": _track(1)["user"], "artwork_url": None, "created_at": "2026-01-02",
            "tracks": [_track(1), _track(2)], "track_count": 2, **changes}


def test_empty_playlist_answer_is_an_error(module):
    """The playlist sync of the core would delete every file."""
    for tracks in ([], None):
        with pytest.raises(ApiError, match="without its 3 tracks"):
            module.get_playlist_info(9, {9: _playlist(tracks=tracks, track_count=3)})


def test_core_learns_how_many_tracks_there_should_be(module):
    """Fewer tracks than announced is no error: SoundCloud may count tracks it does not show."""
    info = module.get_playlist_info(9, {9: _playlist(track_count=5)})
    assert (info.tracks, info.num_tracks_from_api) == ([1, 2], 5)
    assert module.get_playlist_info(9, {9: _playlist(tracks=[], track_count=0)}).num_tracks_from_api is None


def test_track_without_a_user_is_loaded(module):
    track = dict(_track(1, artist="Artist"), user=None, artwork_url="https://example.org/a-large.jpg")
    info = module.get_track_info(1, None, None, data={1: track})
    assert (info.name, info.artists, info.error) == ("Song", ["Artist"], None)
    track["publisher_metadata"] = None
    assert module.get_track_info(1, None, None, data={1: track}).artists == ["Unknown Artist"]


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


def test_unreadable_second_page_keeps_the_first(api):
    api.answers["users/7/albums"] = []
    api.answers["users/7/tracks"] = {"collection": [_track(1)], "next_href": "https://api-v2.soundcloud.com/next"}
    api.answers["https://api-v2.soundcloud.com/next"] = {"collection": None}
    assert list(api.get_user_albums_tracks("7")[1]) == [1]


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
    ("Bob - Song", "Ann & Bob", "Label", "Bob - Song"),
    ("Machine - Remix", None, "Love and Machine", "Machine - Remix"),
    ("Other - Song", "Band", "Label", "Other - Song"),
    ("Band - ", "Band", "Label", "Band - "),
    ("Song", "Band", "Label", "Song"),
])
def test_only_the_artist_is_cut_from_the_title(module, title, artist, username, expected):
    info = module.get_track_info(1, None, None, data={1: _track(1, title, artist, username)})
    assert info.name == expected
