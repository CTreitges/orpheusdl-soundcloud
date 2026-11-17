import re

import requests
from urllib3.exceptions import HTTPError
from urllib3.util import parse_url
from urllib3.util.retry import Retry

from utils.utils import create_requests_session


TIMEOUT = (10, 30)  # seconds to connect, seconds without any data
MAX_PAUSE = 60  # seconds, if the server asks for a pause before the next try


class ShortPauses(Retry):
    def get_retry_after(self, response):
        seconds = super().get_retry_after(response)
        return min(seconds, MAX_PAUSE) if seconds else seconds


def is_soundcloud_url(url):
    """Encrypted and on soundcloud.com or a subdomain. Uses the parser of `requests`, so both see the same host."""
    try:
        parts = parse_url(url)
    except ValueError:
        return False
    return parts.scheme == 'https' and parts.port in (None, 443) and bool(re.fullmatch(r'([a-z0-9-]+\.)*soundcloud\.com', parts.host or ''))


def bare_token(token):
    """The token as copied from the browser, without 'Authorization: OAuth ', quotes and line ends: they break the header, and the error would quote the token."""
    token = re.sub(r'(?i)^([\s"\']+|authorization\s*["\']?\s*:|(oauth|bearer)\s)+', '', token or '')
    return ''.join(c for c in token if c.isprintable() and c not in ' "\'')


class SoundCloudWebAPI:
    def __init__(self, access_token, exception):
        self.api_base = 'https://api-v2.soundcloud.com/'
        self.access_token = bare_token(access_token)
        self.exception = exception
        self.client_id = 'WU4bVxk5Df0g5JC8ULzW77Ry7OM10Lyj'
        self.s = create_requests_session()
        # The core repeats every request up to 10 times, that would be 5 minutes for a silent server.
        for adapter in self.s.adapters.values():
            retries = ShortPauses()
            retries.__dict__.update(adapter.max_retries.new(connect=2, read=2).__dict__)
            adapter.max_retries = retries


    def clean(self, text, limit=300, keep_end=False):
        """Text from outside for a message: one line, short, without control characters and tokens."""
        text = ''.join(c for c in ' '.join(str(text).split()) if c.isprintable())
        if self.access_token:
            text = text.replace(self.access_token, '***')
        text = re.sub(r'(?i)\b(OAuth|Bearer)\s+[^\s"\']+', r'\1 ***', text)
        text = re.sub(r'\beyJ[\w.-]+', '***', text)  # JWT, e.g. track_authorization
        text = re.sub(r'\?[^\s"\'<>]+', '?***', text)  # signed addresses
        if len(text) <= limit:
            return text
        return '...' + text[-limit:] if keep_end else text[:limit] + '...'

    def auth_header(self, url):
        """The login token, only for SoundCloud itself. File servers get signed addresses and do not need it."""
        return {'Authorization': f'OAuth {self.access_token}'} if self.access_token and is_soundcloud_url(url) else {}

    def _request(self, method, url, **kwargs):
        """Every request of the module goes through here (files are loaded by the core or ffmpeg): with a time limit and an error text without tokens.

        On a redirect to another host or to http, `requests` drops the token by itself."""
        try:
            return self.s.request(method, url, timeout=TIMEOUT, **kwargs)
        except (requests.RequestException, HTTPError, ValueError) as e:  # the last two for broken addresses
            raise self.exception(f'Request failed: {self.clean(e)}') from None

    def _headers(self, url):
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/80.0.3987.132 Safari/537.36',
            'Origin': 'https://soundcloud.com',
            'Referer': 'https://soundcloud.com/'
        }
        headers.update(self.auth_header(url))
        return headers

    def _refresh_client_id(self):
        """Replace a stale built-in client id with the one soundcloud.com uses now.

        The built-in id is fixed; once SoundCloud rotates it, every call without a
        token answers 401. Like yt-dlp, read the current one from the web
        player's scripts. Tried once per session, so a real 401 cannot loop.
        """
        if getattr(self, '_client_id_refreshed', False):
            return False
        self._client_id_refreshed = True
        try:
            page = self._request('GET', 'https://soundcloud.com/', headers=self._headers('https://soundcloud.com/')).text
            scripts = re.findall(r'<script[^>]+src="(https://[^"]+\.sndcdn\.com/[^"]+\.js)"', page)
            for src in reversed(scripts):  # the id sits in one of the last bundles
                match = re.search(r'client_id\s*:\s*"([0-9a-zA-Z]{32})"', self._request('GET', src, headers=self._headers(src)).text)
                if match:
                    self.client_id = match.group(1)
                    return True
        except Exception:
            return False
        return False

    def _get(self, url, params=None):
        params = params if params is not None else {}
        own_client_id = 'client_id' not in params
        if own_client_id:
            params['client_id'] = self.client_id
        if url.startswith('http://') or url.startswith('https://'):
            r = self._request('GET', url, headers=self._headers(url))
        else:
            url = f'{self.api_base}{url}'
            r = self._request('GET', url, params=params, headers=self._headers(url))
            if r.status_code == 401 and own_client_id and not self.access_token and self._refresh_client_id():
                params['client_id'] = self.client_id
                r = self._request('GET', url, params=params, headers=self._headers(url))
        if r.status_code not in [200, 201, 202]:
            if r.status_code == 403:
                raise self.exception("This track is not available (e.g. restricted in your country or disabled for API access).")
            if r.status_code == 401:
                raise self.exception(f"Unauthorized (401). This usually means the SoundCloud access token or public client ID is invalid or expired. Response: {self.clean(r.text)}")
            raise self.exception(f'{r.status_code!s}: {self.clean(r.text)}')
        try:
            return r.json()
        except ValueError:
            raise self.exception(f'SoundCloud sent an unreadable answer: {self.clean(r.text)}') from None

    def get_content_type(self, url):
        return self._request('HEAD', url, allow_redirects=False).headers.get('Content-Type', '')

    def _get_collection_paginated(self, url, params=None, max_pages=50):
        """Fetch a paginated collection; handle both list response and dict with collection/next_href. Follow next_href until no more.

        If a later page fails, the pages loaded so far are kept and the gap is reported."""
        params = params or {}
        all_items = []
        page_url = url
        page_params = params
        for _ in range(max_pages):
            try:
                if page_url.startswith('http://') or page_url.startswith('https://'):
                    resp = self._get(page_url)
                else:
                    resp = self._get(page_url, page_params)
            except Exception as e:
                if not all_items:
                    raise
                print(f"[SoundCloud] {url}: list is incomplete, only the first {len(all_items)} entries could be loaded: {e}")
                break
            if isinstance(resp, list):
                collection = resp
                next_href = None
            elif isinstance(resp, dict):
                collection = resp.get('collection') or []
                next_href = resp.get('next_href')
            else:
                collection = []
                next_href = None
            for i in collection:
                if isinstance(i, dict) and 'id' in i:
                    all_items.append(i)
            if not next_href:
                break
            page_url = next_href
        return all_items


    def get_track_download(self, track_id):
        return self._get(f'tracks/{track_id}/download')['redirectUri']
    

    def get_track_stream_link(self, file_url, access_token): # Why does strip/lstrip not work here...?
        if not file_url or not isinstance(file_url, str):
            raise self.exception("Stream URL is missing. This track may not be available for streaming or download in your region.")
        if 'https://api-v2.soundcloud.com/' not in file_url:
            raise self.exception("Invalid stream URL. This track may not be available.")
        return self._get(file_url.split('https://api-v2.soundcloud.com/')[1], {'track_authorization': access_token})['url']

    def get_preview_stream_url(self, track_id, track_authorization=None):
        """Get a direct stream URL for preview playback."""
        try:
            # Get track data to find transcodings
            track_data = self._get(f'tracks/{track_id}')
            
            if not track_data.get('streamable'):
                return None
            
            transcodings = track_data.get('media', {}).get('transcodings', [])
            if not transcodings:
                return None
            
            # Use track_authorization from track_data if not provided
            auth = track_authorization or track_data.get('track_authorization', '')
            
            # Find best stream for preview (prefer progressive over HLS)
            best_url = None
            for transcoding in transcodings:
                protocol = transcoding.get('format', {}).get('protocol', '')
                url = transcoding.get('url', '')
                
                if url:
                    if protocol == 'progressive':
                        # Progressive is preferred, resolve and return immediately
                        try:
                            resolved_url = self.get_track_stream_link(url, auth)
                            return resolved_url
                        except:
                            continue
                    elif protocol == 'hls' and not best_url:
                        # Store HLS as fallback
                        best_url = url
            
            # If only HLS available, try to resolve it
            if best_url:
                try:
                    resolved_url = self.get_track_stream_link(best_url, auth)
                    return resolved_url
                except:
                    pass
            
            return None
        except Exception as e:
            print(f"[SoundCloud] Error getting preview stream: {e}")
            return None


    def get_me(self):
        """Fetch information about the currently authenticated user."""
        return self._get('me')

    def resolve_url(self, url):
        return self._get('resolve', {'url': url})


    def search(self, query_type, query, limit = 10):
        return self._get('search/' + query_type, {'limit': limit, 'top_results': 'v2', 'q': query})
    

    def get_user_albums_tracks(self, user_id):
        # Prefer numeric id; resolve permalink to id when user_id is non-numeric
        uid = user_id
        if isinstance(uid, str) and not uid.isdigit():
            try:
                resolved = self._get('resolve', {'url': f'https://soundcloud.com/{uid}'})
                if isinstance(resolved, dict):
                    uid = resolved.get('id') or (resolved.get('urn') or '').split(':')[-1] or uid
                else:
                    uid = getattr(resolved, 'id', uid)
            except Exception:
                pass
        uid = str(uid) if uid is not None else str(user_id)
        # Request without linked_partitioning; handle list or dict response and paginate via next_href
        album_err = None
        track_err = None
        try:
            album_items = self._get_collection_paginated(
                f'users/{uid}/albums',
                {'limit': 200}
            )
            album_data = {i['id']: i for i in album_items}
        except Exception as e:
            album_data = {}
            album_err = e
        try:
            track_items = self._get_collection_paginated(
                f'users/{uid}/tracks',
                {'limit': 200}
            )
            track_data = {i['id']: i for i in track_items}
        except Exception as e:
            track_data = {}
            track_err = e

        def _is_restricted(e):
            msg = str(e).lower() if e else ""
            return "403" in msg or "restricted" in msg or "not available" in msg

        # In case /tracks returns a restricted error, attempt fallback endpoints
        if track_err and _is_restricted(track_err):
            try:
                fallback_items = []
                try:
                    toptracks = self._get_collection_paginated(f'users/{uid}/toptracks', {'limit': 200})
                    for item in toptracks:
                        if 'track' in item:
                            fallback_items.append(item['track'])
                        elif 'id' in item:
                            fallback_items.append(item)
                except Exception:
                    pass
                
                try:
                    spotlight = self._get_collection_paginated(f'users/{uid}/spotlight', {'limit': 200})
                    for item in spotlight:
                        if 'track' in item:
                            fallback_items.append(item['track'])
                        elif 'id' in item:
                            fallback_items.append(item)
                except Exception:
                    pass
                
                if fallback_items:
                    track_data = {i['id']: i for i in fallback_items if 'id' in i}
                    track_err = None
                    print(f"[SoundCloud] User uid={uid}: full track list not available, using {len(track_data)} top and spotlight tracks instead.")
            except Exception:
                pass

        # Report every part that failed, even if the other one worked.
        for what, err in (('albums', album_err), ('tracks', track_err)):
            if err:
                reason = 'not available (restricted or disabled for API)' if _is_restricted(err) else f'failed: {err}'
                print(f"[SoundCloud] User uid={uid}: {what} {reason}.")
        return album_data, track_data
    

    def get_tracks_from_tracklist(self, track_data, list_name=''): # WHY?! Only the web player's api-v2 needs this garbage, not api or api-mobile
        tracks_to_get = [str(i['id']) for i in track_data if 'streamable' not in i]
        tracks_to_get_chunked = [tracks_to_get[i:i + 50] for i in range(0, len(tracks_to_get), 50)]
        new_track_data = {j['id']: j for j in sum([self._get('tracks', {'ids': ','.join(i)}) for i in tracks_to_get_chunked], [])}
        # SoundCloud leaves deleted or private tracks out of the answer. They keep their stub from the
        # list: dropping them would shift the track numbers, and the playlist sync of the core would
        # delete their files as removed from the playlist. The core reports each one as failed.
        missing = [i['id'] for i in track_data if 'streamable' not in i and i['id'] not in new_track_data]
        if missing:
            print(f"[SoundCloud] {self.clean(list_name or 'Track list')}: {len(missing)} of {len(track_data)} tracks are probably deleted or private.")
        return {i['id']: new_track_data.get(i['id'], i) for i in track_data}
