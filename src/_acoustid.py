"""AcoustID check (charter rev 4, section F).

Fingerprint a downloaded file with fpcalc, look it up on AcoustID, and decide:
- "pass": a result's recording ID is the Lidarr track's MusicBrainz recording ID, or a result
  scoring >= PASS_SCORE has a recording whose title and artist match Lidarr's.
- "reject": the top result that names a recording scores >= PASS_SCORE and neither pass rule holds.
- "unverified": anything else (no result, low score, AcoustID or fpcalc unavailable). Doubt keeps the file.

Source for the API: https://acoustid.org/webservice
"""
import json
import subprocess
import threading
import time

import requests
from thefuzz import fuzz

import _general

LOOKUP_URL = "https://api.acoustid.org/v2/lookup"
PASS_SCORE = 0.8  # our choice; AcoustID scores run from 0 to 1
TITLE_RATIO = 90  # the title ratio LidaTube already uses for album tracks
MIN_SECONDS_BETWEEN_REQUESTS = 1 / 3  # AcoustID: no more than 3 requests per second
FPCALC_TIMEOUT_SECONDS = 120
LOOKUP_TIMEOUT_SECONDS = 30

PASS = "pass"
REJECT = "reject"
UNVERIFIED = "unverified"


class AcoustIDError(Exception):
    """AcoustID answered with an error, or fpcalc failed. The file stays, marked unverified."""


class UserKeyRequired(AcoustIDError):
    """AcoustID error code 21: lookups need a User key (required from 1 January 2027)."""


def fingerprint(path, fpcalc="fpcalc"):
    """Return (duration_seconds, fingerprint). Runs fpcalc with an argument list, never through a shell."""
    try:
        completed = subprocess.run([fpcalc, "-json", path], capture_output=True, text=True, timeout=FPCALC_TIMEOUT_SECONDS, check=True)
        data = json.loads(completed.stdout)
        return int(data["duration"]), data["fingerprint"]
    except FileNotFoundError as e:
        raise AcoustIDError("fpcalc is not installed") from e
    except (subprocess.SubprocessError, ValueError, KeyError) as e:
        raise AcoustIDError(f"fpcalc failed: {type(e).__name__}") from e


# One throttle for the whole process: albums can download in parallel (thread_limit > 1),
# and each check builds its own Client, so the limit must not live on the Client.
_throttle_lock = threading.Lock()
_last_request = 0.0


def _throttle():
    global _last_request
    with _throttle_lock:
        wait = _last_request + MIN_SECONDS_BETWEEN_REQUESTS - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()


class Client:
    def __init__(self, app_key, user_key, post=None):
        self._app_key = app_key
        self._user_key = user_key
        self._post = post

    def _throttle(self):
        _throttle()

    def lookup(self, duration, fp):
        """Return AcoustID's result list. Both keys go in the POST body, never in the URL.

        HTTP 429 (AcoustID error code 14) raises requests.HTTPError with the response attached,
        so the shared back-off helper recognises it and waits.
        """
        self._throttle()
        data = {
            "client": self._app_key,
            "user": self._user_key,
            "duration": str(int(duration)),
            "fingerprint": fp,
            "meta": "recordings",
            "format": "json",
        }
        post = self._post or requests.post  # looked up at call time, so tests can patch requests.post
        response = post(LOOKUP_URL, data=data, timeout=LOOKUP_TIMEOUT_SECONDS)
        if response.status_code == 429:
            response.raise_for_status()
        try:
            body = response.json()
        except ValueError as e:
            raise AcoustIDError(f"AcoustID returned HTTP {response.status_code} without JSON") from e
        if body.get("status") != "ok":
            error = body.get("error") or {}
            if error.get("code") == 21:
                raise UserKeyRequired("AcoustID needs a User key")
            raise AcoustIDError(f'AcoustID error {error.get("code")}: {error.get("message", "unknown")}')
        return body.get("results") or []


def _clean(text):
    return _general.string_cleaner(text or "").lower()


def _artist_matches(recording, artist):
    wanted = _clean(artist)
    names = [_clean(a.get("name")) for a in recording.get("artists") or []]
    if not wanted or not names:
        return False
    return any(fuzz.ratio(wanted, name) >= TITLE_RATIO or wanted in name for name in names if name)


def verdict(results, recording_id, track_title, artist):
    if not results:
        return UNVERIFIED
    for result in results:
        for recording in result.get("recordings") or []:
            if recording_id and recording.get("id") == recording_id:
                return PASS
    for result in results:
        if (result.get("score") or 0) < PASS_SCORE:
            continue
        for recording in result.get("recordings") or []:
            if fuzz.ratio(_clean(recording.get("title")), _clean(track_title)) >= TITLE_RATIO and _artist_matches(recording, artist):
                return PASS
    # Only results that name a recording can prove a wrong song; a bare fingerprint match proves nothing.
    scored = [(result.get("score") or 0) for result in results if result.get("recordings")]
    top_score = max(scored, default=0)
    return REJECT if top_score >= PASS_SCORE else UNVERIFIED
