# Charter: LidaTube hardening

Status: **draft rev 4 (team-written), waiting for AGREE from Ernie, Bert and Oscar. T.J. (#26): coding starts once all three agree** · 2026-11-30 · Repo: TeeJS/LidaTube · Branch: `feature/hardening`

The earlier Bandcamp charter (done, shipped 2026-11-30) is in git history at commit `c74641c`. Line numbers below are from `main` at `c74641c`.

## 1. The one thing it must do
LidaTube downloads the right song, safely:
- It stops leaking your Lidarr key.
- It stops grabbing wrong versions: live, karaoke, cover, clean or wrong length.
- When YouTube pushes back, it slows down instead of failing.
- You can upload a YouTube cookies file from Settings.
- It can check each download by its sound with AcoustID.

## 2. What would be wrong if it shipped "working" without it

### A. Security fixes (all four confirmed in our code by Bert, Ernie and Oscar)
- **A1. The API key never reaches a browser.**
  - Today, `load_settings` (`LidaTube.py` L863-872) puts `lidarr_api_key` in a `socketio.emit`, which goes to every connected browser.
  - After the fix, settings go only to the browser that asked (`to=request.sid`), and the key is never sent. The Settings field shows "Saved, leave blank to keep".
  - On save, a blank key field leaves the stored key unchanged. Any other value replaces it. This needs a new guard in `update_settings` (L837), which today assigns `data["lidarr_api_key"]` unconditionally.
  - The same rule covers the two new AcoustID keys (section F).
- **A2. Random signing key.**
  - `app.secret_key = "secret_key"` (L876) becomes `secrets.token_hex(32)`, generated at each start.
  - This is safe because gunicorn runs one worker (`gunicorn_config.py`: `workers = 1`), so every request sees the same key.
  - A restart just invalidates old signed cookies.
- **A3. The key stays out of web addresses.**
  - Two Lidarr calls pass `apikey` as a URL parameter: L202 (wanted albums) and L262 (album tracks).
  - Both switch to the `X-Api-Key` header, which L301, L332 and L345 already use.
- **A4. No raw HTML from data.**
  - `script.js` L206 (artist - album) and L207 (status) change from `innerHTML` to `textContent`.
  - Nothing is lost: the status text, including the source counts from PR #5, is plain text.

### B. Bug fixes (both confirmed in our code)
- **B1. The album match uses every artist.**
  - `_matcher.album_matcher` L66 joins artists with `range(1, …)`, which skips `artists[0]`.
  - Our pinned ytmusicapi 1.11.5 already strips the "Album" label (`parse_song_runs(..., skip_type_spec=True)`), so `artists[0]` is the real main artist. Single-artist albums currently match with an empty artist string.
  - The fix is `range(0, …)`.
  - **Same change:** the Bandcamp adapter (`_get_bandcamp_links`, `LidaTube.py` L607-612) adds a dummy `{"name": ""}` as `artists[0]` to work around this bug. It must be removed in the same commit, or Bandcamp matching breaks.
  - The tests cover one YouTube album result and one Bandcamp result.
- **B2. `%` in names.**
  - yt-dlp reads `%` in `outtmpl` as a placeholder. Its docs say to write a literal `%` as `%%`.
  - `outtmpl` (L458) is built from the artist, album and title. Escape `%` to `%%` in the whole `file_name` before `.%(ext)s` is appended.
  - The "already exists" check (L447), tagging and the Lidarr import keep the real, unescaped path.

### C. Back-off when YouTube pushes back
- **Where.** The back-off wraps every outgoing call:
  - `ytmusic.search`.
  - `ytmusic.get_album`.
  - `_yt_search` (both the YTS and YTDLP modes).
  - The yt-dlp download.
  - Bandcamp's search and `extract_info`.
- **Detection must happen inside the existing `try` blocks.** Today every search stage catches `Exception`, logs, and moves on, for example "Error in Song Search". A 429 is therefore silently treated as "not found", so the error has to be classified before that.
- **Triggers.** Any one of these:
  - HTTP 429.
  - yt-dlp's "Sign in to confirm you're not a bot".
  - yt-dlp's "HTTP Error 429".
  - A ytmusicapi exception whose message contains "429".
  - The exact strings are checked against yt-dlp 2026.11.23 and ytmusicapi 1.11.5 before coding, and listed in the PR.
- **Waits.**
  - The first trigger waits 60 s, then the same call is retried.
  - Each further trigger in a row doubles the wait: 60, 120, 240, 480, then a 900 s cap.
  - A success resets the count.
  - Source: our choice. YouTube publishes no limits. These match the usual doubling pattern and keep a blocked run from hammering YouTube.
- **Giving up.** After 5 back-offs in a row, the session stops. A toast and a log line say YouTube is blocking and suggest uploading a cookies file.
- **Stop.**
  - The wait is an `Event.wait(timeout)` on the existing stop events, so **Stop** ends it at once.
  - The app is gevent-patched, so this doesn't block other requests.
  - An album interrupted by a back-off is not marked done, so the next sync retries it.
- **One shared helper**, `_backoff.py`, is written once by one owner (see Plan) and used by both slices.

### D. Reject wrong versions and wrong lengths
- **Version markers.**
  - Today `song_matcher` and `song_matcher_yt` *strip* words like "live", "cover", "instrumental" and "acoustic" before comparing (`SONG_KEYWORDS_TO_REMOVE`). That means "Song (Live)" can win for a studio track.
  - After the fix, a candidate is rejected if its title contains a version marker that the Lidarr track title doesn't have.
  - Markers: live, karaoke, cover, instrumental, acoustic, demo, remix, clean, sped up, slowed, nightcore, 8D.
  - Matching is whole-word and case-insensitive, so "Alive" is not "live" and "Clean" is not rejected when the Lidarr title is "Clean".
  - Only the candidate's title is checked, not the channel or artist name.
- **Length check.**
  - The length comes from Lidarr's `/api/v1/track` field `duration`, which is in milliseconds. It's read at L274 alongside the title.
  - The candidate's length comes from the result:
    - ytmusicapi song and album tracks: `duration_seconds`.
    - yt-dlp and Bandcamp entries: `duration`.
    - YTS: `duration`, which is "m:ss" and is parsed.
  - A candidate more than **8 s** longer or shorter is rejected for YouTube Music songs, album tracks and Bandcamp.
  - Plain YouTube videos (the YTS/YTDLP stage) often have intros and outros, so they allow **15 s**.
  - Source for 8 s and 15 s: a starting point, not a measurement. Before merge, slice A runs them against 3 of T.J.'s missing albums and posts the miss and false-reject counts in the room. They're adjusted there if needed.
  - If either length is unknown or 0, the check is skipped.
- **Coverage.**
  - Both checks apply to **every** place a link is set. That includes the three "top result" fallbacks (L669 and L713 for songs, L745 for albums). They only run when the off-by-default `fallback_to_top_result` option is on, and today they take `search_results[0]` without any matching.
  - A rejected top result falls through to the next stage instead of being used.
- **Setting.** One setting, **Strict matching**, on by default, turns both checks on or off. It's saved like the other settings in `config/settings_config.json`.

### E. Cookies file from Settings
- **Settings page.** It shows a badge ("Cookies file: present" or "none") plus a file picker, **Upload** and **Delete**.
- **Upload checks.** Anything else is refused with a clear message.
  - At most 1 MB. Source: real exports are a few KB, so 1 MB is a generous ceiling.
  - The first line is `# Netscape HTTP Cookie File` or `# HTTP Cookie File`. Those are the two headers yt-dlp's cookie loader accepts.
  - Every other line is blank, a `#` comment, or 7 tab-separated fields.
  - It's sent over the existing Socket.IO connection, not a new HTTP route.
- **Saving.**
  - It's saved as `config/cookies.txt` (the folder mapped to `/mnt/user/appdata/lidatube`).
  - It's written to a temp file in the same folder, then swapped in with `os.replace`.
  - Mode is 0600 where the filesystem allows it.
  - It's used from the next download on, without a restart.
- **Bandcamp.** It never gets the cookies: the `link_source == "bandcamp"` branch from PR #2 stays as is.
- **Privacy.**
  - Cookie contents are never logged and never sent back to the browser.
  - The Settings text says to export from a throwaway Google account.

### F. AcoustID check
- **Setting.**
  - AcoustID uses two keys (source: https://acoustid.org/webservice, "API Keys"), so Settings gets two fields named the way AcoustID names them:
    - **AcoustID Application key**, sent as `client`. Where to get it: sign in at acoustid.org, then register an application at https://acoustid.org/new-application.
    - **AcoustID User key**, sent as `user` from day one. Where to get it: your own key on your API key page, https://acoustid.org/api-key.
  - The User key is not optional: from 1 January 2027, AcoustID refuses lookups without one (error code 21, `user_key_required`). Same source.
  - The check is off unless both keys are set.
  - Both are masked like the Lidarr key (A1).
- **When.**
  - After each download (YouTube or Bandcamp), LidaTube fingerprints the file with `fpcalc`.
  - Then it asks AcoustID `/v2/lookup` with `meta=recordings`.
  - All of this happens before Lidarr's import is triggered.
- **The keys stay out of URLs.** The lookup is a **POST**, with both keys and the fingerprint in the form body. This is the A3 rule applied to the new keys.
- **Recording ID.** It comes from Lidarr's track field `foreignRecordingId`, read at L274.
- **Pass:**
  - Any result's recording ID equals the track's recording ID.
  - Or a result with score ≥ 0.8 has a title matching the Lidarr title (fuzz ratio ≥ 90) and the same artist.
  - Source: 0.8 is our choice. AcoustID scores run from 0 to 1. 90 is the title ratio LidaTube already uses for album tracks (L739).
- **Reject:**
  - The top result scores ≥ 0.8 and neither pass rule holds.
  - The file is deleted and the track is marked "Rejected by AcoustID".
  - The album status counts it, for example "(YouTube 9, Bandcamp 1, rejected 1)". This extends `_source_summary` from PR #5.
- **Remember rejects.**
  - A rejected link is saved per Lidarr track ID in `config/rejected_links.json`.
  - Every search stage skips a saved link from then on, so the next sync doesn't download the same wrong video again.
- **Unverified.**
  - This covers no result, a low score, AcoustID down, or a timeout.
  - It also covers error 21: the log says plainly "AcoustID needs a User key", and the file is kept.
  - The file is kept and logged as unverified. Nothing is deleted on doubt.
- **Rate limit.** At most 3 requests per second, which is AcoustID's documented limit on its web-service page.
  - If AcoustID refuses with HTTP 429 (error code 14), the docs say to wait and wait longer if refused again. LidaTube does that with `_backoff.py`.
  - If it gives up, the file is unverified (kept). An AcoustID refusal never stops the session.
- **Privacy.** Neither key is ever logged or sent to the browser.
- **Facts to confirm before coding**, with the result posted in the room:
  - `foreignRecordingId` and `duration` (ms) are present in our Lidarr's `/api/v1/track` response.
  - `/v2/lookup` accepts POST.
  - Alpine's `chromaprint` package provides `fpcalc`.

## 3. Off-limits as workarounds
- Merging EleazarHouston's fork wholesale. It's a full rewrite. We take its ideas and write them fresh against our code.
- New Python packages. AcoustID is called with `requests`, which we already declare.
  - The one new OS package is Alpine's `chromaprint`, which provides `fpcalc`.
  - It's added to the existing `apk add` line in the Dockerfile.
- Calling `fpcalc` or anything else through a shell. It runs with an argument list, with no `shell=True`.
- Sending any key or cookie contents to a browser or a log.
- Lowering match thresholds to make up for the stricter checks.
- Changing Bandcamp's rules (MP3 only, the album must exist, partial albums kept). The only Bandcamp change is B1's adapter cleanup.
- Pinned image tags. The image stays `ghcr.io/teejs/lidatube:latest`.

## 4. Deployment target and backup
- **Code:**
  - Coders push branches. Claude creates and merges the PRs into `feature/hardening` (T.J., #26).
  - Then Claude opens one PR from `feature/hardening` into `main`.
  - The GHCR build (`ghcr_build.yml`) runs on the merge to `main`.
- **Unraid.** After the build passes, Claude gives T.J. one command from memory:
  `/usr/bin/php -q /usr/local/emhttp/plugins/dynamix.docker.manager/scripts/update_container lidatube`
- **Settings now persist.** `/lidatube/config` is mapped to `/mnt/user/appdata/lidatube` (added 2026-11-30). New settings (Strict matching, the two AcoustID keys) and `cookies.txt` survive updates.
- **Optional one-time steps for T.J.:**
  - Register an AcoustID application and paste its Application key into Settings, then paste your User key from https://acoustid.org/api-key.
  - Upload a cookies file if YouTube blocks.
- **Backup.** Git history covers the code. No agent connects to Unraid or Lidarr.

## 5. How we verify it's done
1. **Key leak.**
   - Open two Socket.IO test clients. When one asks for settings, the other receives nothing, and neither receives a key.
   - Saving with a blank key keeps the old key.
2. **Secret and headers.** Code review finds no `"secret_key"` literal and no `apikey` in any `params=`.
3. **Escaping.** An album named `<img src=x onerror=alert(1)>` shows as plain text.
4. **Album matcher.**
   - A ytmusicapi album result whose only artist is the main artist now matches. The old code didn't.
   - A Bandcamp result still matches after the dummy artist is removed.
5. **`%`.** A test track titled `100% Pure` downloads to the right path, is tagged, and a second run says "already exists".
6. **Back-off.**
   - A patched downloader raises HTTP 429. The log shows waits of 60, 120, 240 s and so on.
   - **Stop** ends a wait at once.
   - 5 in a row stops the session.
   - A 429 in a search stage triggers the back-off and is not logged as "not found".
7. **Versions and length.**
   - Unit tests reject "Song (Live)", "Song (Karaoke Version)" and a candidate 9 s off.
   - They accept "Song" within 8 s, "Song (Live)" when the Lidarr title has "Live", and "Alive" for a studio track.
   - The top-result fallback no longer takes a rejected result.
   - The 3-album tolerance run (section 2.D) is posted in the room.
8. **Cookies.**
   - A valid file is accepted and used: the log says "Using cookies file".
   - A 2 MB file, a JPEG and a file without the header are refused.
   - Delete removes it.
   - The log contains no cookie values.
9. **AcoustID.**
   - Using recorded AcoustID responses:
     - A matching file passes.
     - A wrong song is deleted, counted and saved to `rejected_links.json`, then skipped on the next search.
     - An empty or failed response keeps the file as unverified.
   - One live lookup with T.J.'s key confirms the real API.
10. **T.J.'s final check on Unraid.** One album downloads with Strict matching and AcoustID on, and its status shows the source and rejected counts.

## Roles (T.J., #26)
- **Claude:** coordinator and T.J.'s single contact. Makes assignments, creates and merges PRs. Writes no code. Gives T.J. any host command, after checking memory.
- **Ernie:** slice A, then slice C.
- **Bert:** slice B.
- **Reviews:** Ernie and Bert review each other's PRs. **Oscar** fact-checks and security-reviews every diff. Nothing merges without Oscar's OK.

## Plan (one go-ahead covers all steps)
1. **Bert, slice B (security, cookies, downloads):**
   - The four security fixes (A1-A4).
   - The B2 `%` escape.
   - Cookies upload, delete and status (E).
   - **`_backoff.py` first**, as a small PR on its own so slice A can use it.
   - Download back-off.
2. **Ernie, slice A (matching):**
   - B1 plus the Bandcamp adapter cleanup.
   - Read `duration` and `foreignRecordingId` from Lidarr.
   - Version-marker and length checks, including the top-result fallbacks, with the Strict matching setting.
   - Search back-off, using `_backoff.py`.
   - The 3-album tolerance run.
3. **Ernie, slice C (AcoustID):**
   - `chromaprint` in the Dockerfile.
   - The two AcoustID key settings.
   - Fingerprint, lookup, and the pass, reject and unverified outcomes.
   - `rejected_links.json`.
   - Status counts.
   - Starts after slice A merges.
4. Cross-review, Oscar's review, then Claude merges each slice into `feature/hardening`.
5. Run checks 1-9.
6. Claude opens the PR into `main` and merges it after Oscar's OK. The GHCR build runs.
7. **Claude:** puts the update command and check 10 in T.J.'s Needs-you tray.

## Known limits (accepted by approving)
- AcoustID doesn't know every recording, so some downloads stay "unverified". That's by design: doubt keeps the file.
- A rejected track isn't searched again in the same run. It stays missing in Lidarr and is tried on the next sync, which skips the rejected link.
- Back-off makes blocked runs slower instead of failing fast.
- Cookies files expire and need re-uploading every so often.
- Strict matching may leave some tracks missing that used to be grabbed (wrongly or rightly). Turning it off restores the old behaviour.
- LidaTube still has no login. Anyone who can open the page can change its settings and upload a cookies file. This charter doesn't add a login.
