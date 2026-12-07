"""Jellyfin Continue Watching and active playback for the configured user."""

import contextlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import PurePosixPath

from core.config import JellycacheError, absolute, identifier, relative, server_url

WINDOW = 5
PAGE = 100


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Episode:
    id: str
    series: str
    rel: PurePosixPath


@dataclass
class Playback:
    ids: set
    series: set
    paths: set

    def protects(self, item):
        return item.id in self.ids or item.series in self.series or item.rel in self.paths


class Jellyfin:
    def __init__(self, url, token, user_id=None, media_root=None):
        if not token or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
            raise JellycacheError("Set JELLYFIN_API_KEY to a Jellyfin API key")
        self.url = server_url(url)
        self.user_id = user_id
        self.media_root = media_root
        self.token = token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def get(self, endpoint, **params):
        query = "?" + urllib.parse.urlencode(params) if params else ""
        request = urllib.request.Request(self.url + endpoint + query, headers={
            "Accept": "application/json",
            "Authorization": f'MediaBrowser Token="{self.token}", Client="JellyCache-D", '
                             'Device="Unraid", DeviceId="jellycache", Version="0.1.0"',
        })
        try:
            with self.opener.open(request, timeout=20) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            raise JellycacheError(f"Jellyfin {endpoint} failed (HTTP {exc.code})") from exc
        except (OSError, ValueError) as exc:
            raise JellycacheError(f"Could not read Jellyfin {endpoint}") from exc

    def resolve_username(self, username):
        username = username.strip()
        if not username:
            raise JellycacheError("Enter your Jellyfin username")
        users = self.get("/Users")
        if not isinstance(users, list) or any(not isinstance(user, dict) for user in users):
            raise JellycacheError("Jellyfin returned an invalid user list")
        matches = [user for user in users if isinstance(user.get("Name"), str)
                   and user["Name"].casefold() == username.casefold()]
        if len(matches) != 1:
            raise JellycacheError("Jellyfin username must match exactly one user. Check the username in Jellyfin.")
        user = matches[0]
        if not isinstance(user.get("Policy"), dict) or user["Policy"].get("IsDisabled") is not False:
            raise JellycacheError("The selected Jellyfin user is disabled or its status is unavailable")
        return identifier(user.get("Id")), user["Name"]

    @staticmethod
    def items(payload):
        if not isinstance(payload, dict) or not isinstance(payload.get("Items"), list):
            raise JellycacheError("Jellyfin returned an invalid item list")
        if any(not isinstance(item, dict) for item in payload["Items"]):
            raise JellycacheError("Jellyfin returned an invalid item")
        return payload["Items"]

    def media_path(self, path):
        path = absolute(path)
        if not path.is_relative_to(self.media_root):
            return None
        return relative(str(path.relative_to(self.media_root)))

    def desired(self, series_filter=None):
        offset = 0
        total = None
        seen = set()
        seen_series = set()
        desired = {}
        found = False
        while total is None or offset < total:
            payload = self.get("/UserItems/Resume", userId=self.user_id,
                               startIndex=offset, limit=PAGE, enableTotalRecordCount="true", fields="Path",
                               includeItemTypes="Episode", mediaTypes="Video", excludeActiveSessions="false",
                               enableImages="false")
            items = self.items(payload)
            count = payload.get("TotalRecordCount")
            if (type(count) is not int or count < offset + len(items)
                    or (total is not None and total != count)
                    or (not items and offset < count)):
                raise JellycacheError("Continue Watching changed or returned incomplete results; retry next run")
            total = count
            offset += len(items)
            for anchor in items:
                anchor_id = identifier(anchor.get("Id"))
                series = identifier(anchor.get("SeriesId"))
                if anchor_id in seen or anchor.get("Type") != "Episode":
                    raise JellycacheError("Unexpected or repeated Continue Watching episode; retry next run")
                seen.add(anchor_id)
                # Resume is ordered by DatePlayed descending. Multiple
                # unfinished episodes can belong to the same series.
                if series in seen_series:
                    continue
                seen_series.add(series)
                if series_filter and series != series_filter:
                    continue
                found = True
                episode_ids = set()
                for episode in self.window(anchor, series, anchor_id):
                    if episode.get("Type") != "Episode" or identifier(episode.get("SeriesId")) != series:
                        raise JellycacheError("Jellyfin returned an unexpected episode in the window")
                    episode_id = identifier(episode.get("Id"))
                    if episode_id in episode_ids:
                        raise JellycacheError(f"Repeated episode in window for series {series}")
                    episode_ids.add(episode_id)
                    rel = self.media_path(episode.get("Path"))
                    if rel is None:
                        print(f"SKIP outside configured media root: {episode.get('Path')!r}")
                        continue
                    item = Episode(episode_id, series, rel)
                    if rel in desired and desired[rel] != item:
                        raise JellycacheError(f"Multiple Jellyfin entries refer to {rel}")
                    desired[rel] = item
        if series_filter and not found:
            print(f"Series {series_filter} is not in Continue Watching; no changes will be made")
            return None
        return desired

    def window(self, anchor, series, anchor_id):
        endpoint = f"/Shows/{series}/Episodes"
        params = dict(userId=self.user_id, isMissing="false", fields="Path", enableImages="false")
        result = self.get(endpoint, **params, startItemId=anchor_id, limit=WINDOW)
        episodes = self.items(result)
        total = result.get("TotalRecordCount")
        if type(total) is not int or len(episodes) != min(total, WINDOW):
            raise JellycacheError(f"Incomplete episode list for series {series}")
        if episodes:
            if identifier(episodes[0].get("Id")) != anchor_id:
                raise JellycacheError(f"Unexpected first episode for series {series}")
            return episodes

        # Jellyfin 10.11 may return an alternate version's ID from Continue Watching.
        # Locate its unique season/episode in the canonical list, keeping the
        # Continue Watching version itself as the first file.
        position = (anchor.get("ParentIndexNumber"), anchor.get("IndexNumber"))
        if all(type(index) is int for index in position):
            listing = self.get(endpoint, **params)
            items = self.items(listing)
            matches = [i for i, item in enumerate(items)
                       if position == (item.get("ParentIndexNumber"), item.get("IndexNumber"))]
            if listing.get("TotalRecordCount") == len(items) and len(matches) == 1:
                start = matches[0]
                return [anchor, *items[start + 1:start + WINDOW]]
        raise JellycacheError(f"Could not resolve the Continue Watching episode for series {series}")

    def playback(self):
        sessions = self.get("/Sessions")
        if not isinstance(sessions, list) or any(not isinstance(s, dict) for s in sessions):
            raise JellycacheError("Jellyfin returned an invalid session list")
        active = Playback(set(), set(), set())
        for session in sessions:
            item = session.get("NowPlayingItem")
            if item is None:
                continue
            if not isinstance(item, dict):
                raise JellycacheError("Jellyfin returned an invalid playing item")
            active.ids.add(identifier(item.get("Id")))
            play_state = session.get("PlayState")
            if isinstance(play_state, dict) and play_state.get("MediaSourceId"):
                # File versions commonly use a Jellyfin item ID; live streams can use other IDs.
                with contextlib.suppress(JellycacheError):
                    active.ids.add(identifier(play_state["MediaSourceId"]))
            if item.get("SeriesId"):
                active.series.add(identifier(item["SeriesId"]))
            elif item.get("Type") in (None, "Episode"):
                raise JellycacheError("Cannot identify the series of an active playback session")
            path = item.get("Path")
            if isinstance(path, str) and path.startswith("/"):
                rel = self.media_path(path)
                if rel is not None:
                    active.paths.add(rel)
        return active
