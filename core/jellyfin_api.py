"""Jellyfin Next Up and active playback for the configured user."""

import contextlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import PurePosixPath

from core.config import JellycacheError, absolute, identifier, relative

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
    def __init__(self, settings, token):
        if not token or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
            raise JellycacheError("Set JELLYFIN_API_KEY to a Jellyfin API key")
        self.settings = settings
        self.token = token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def get(self, endpoint, **params):
        query = "?" + urllib.parse.urlencode(params) if params else ""
        request = urllib.request.Request(self.settings.url + endpoint + query, headers={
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

    @staticmethod
    def items(payload):
        if not isinstance(payload, dict) or not isinstance(payload.get("Items"), list):
            raise JellycacheError("Jellyfin returned an invalid item list")
        if any(not isinstance(item, dict) for item in payload["Items"]):
            raise JellycacheError("Jellyfin returned an invalid item")
        return payload["Items"]

    def media_path(self, path):
        path = absolute(path)
        if not path.is_relative_to(self.settings.jellyfin_root):
            return None
        return relative(str(path.relative_to(self.settings.jellyfin_root)))

    def desired(self, series_filter=None):
        offset = 0
        total = None
        seen = set()
        seen_series = set()
        desired = {}
        found = False
        while total is None or offset < total:
            payload = self.get("/Shows/NextUp", userId=self.settings.user_id,
                               startIndex=offset, limit=PAGE, enableTotalRecordCount="true", fields="Path",
                               enableImages="false")
            items = self.items(payload)
            count = payload.get("TotalRecordCount")
            if (type(count) is not int or count < offset + len(items)
                    or (total is not None and total != count)
                    or (not items and offset < count)):
                raise JellycacheError("Next Up changed or returned incomplete results; retry next run")
            total = count
            offset += len(items)
            for anchor in items:
                anchor_id = identifier(anchor.get("Id"))
                series = identifier(anchor.get("SeriesId"))
                if anchor_id in seen or series in seen_series or anchor.get("Type") != "Episode":
                    raise JellycacheError("Unexpected or repeated Next Up episode; retry next run")
                seen.add(anchor_id)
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
            print(f"Series {series_filter} is not in Next Up; no changes will be made")
            return None
        return desired

    def window(self, anchor, series, anchor_id):
        endpoint = f"/Shows/{series}/Episodes"
        params = dict(userId=self.settings.user_id, isMissing="false", fields="Path", enableImages="false")
        result = self.get(endpoint, **params, startItemId=anchor_id, limit=WINDOW)
        episodes = self.items(result)
        total = result.get("TotalRecordCount")
        if type(total) is not int or len(episodes) != min(total, WINDOW):
            raise JellycacheError(f"Incomplete episode list for series {series}")
        if episodes:
            if identifier(episodes[0].get("Id")) != anchor_id:
                raise JellycacheError(f"Unexpected first episode for series {series}")
            return episodes

        # Jellyfin 10.11 may return an alternate version's ID from Next Up.
        # Locate its unique season/episode in the canonical list, keeping the
        # Next Up version itself as the first file.
        position = (anchor.get("ParentIndexNumber"), anchor.get("IndexNumber"))
        if all(type(index) is int for index in position):
            listing = self.get(endpoint, **params)
            items = self.items(listing)
            matches = [i for i, item in enumerate(items)
                       if position == (item.get("ParentIndexNumber"), item.get("IndexNumber"))]
            if listing.get("TotalRecordCount") == len(items) and len(matches) == 1:
                start = matches[0]
                return [anchor, *items[start + 1:start + WINDOW]]
        raise JellycacheError(f"Could not resolve the Next Up episode for series {series}")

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
