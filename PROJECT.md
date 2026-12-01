# Charter: LidaTube hardening

Status: **draft rev 1, waiting for team review and T.J.'s sign-off** · 2026-11-30 · Repo: TeeJS/LidaTube · Branch: `feature/hardening`

The earlier Bandcamp charter (done, shipped 2026-11-30) is in git history at commit `c74641c`.

## 1. The one thing it must do
LidaTube downloads the right song, safely. It stops leaking your Lidarr key, stops grabbing wrong versions (live, karaoke, cover, clean, wrong length), slows down instead of failing when YouTube pushes back, lets you upload a YouTube cookies file from Settings, and can check each download by its sound with AcoustID.

## 2. What would be wrong if it shipped "working" without it

**Security (all four confirmed in our code)**
- **API key never reaches a browser.** Today `load_settings` broadcasts `lidarr_api_key` to every connected browser. After the fix, settings go only to the browser that asked (`to=request.sid`), and no key is ever sent. The Settings field shows "Saved, leave blank to keep". A blank field keeps the stored key. The same rule covers the new AcoustID key.
- **Random signing key.** `app.secret_key = "secret_key"` becomes a random value generated at each start (`secrets.token_hex(32)`).
- **Key not in web addresses.** The two Lidarr calls that pass `apikey=` in the URL (`get_wanted_albums_from_lidarr`, `get_missing_tracks_for_album`) send it in the `X-Api-Key` header, like every other Lidarr call.
- **No raw HTML from data.** `script.js` puts album names, statuses and titles on the page with `textContent`, not `innerHTML`.

**Bugs (both confirmed in our code)**
- **Album match uses every artist.** `_matcher.album_matcher` line 66 joins artists from `range(1, …)`, which drops the first (main) artist. It becomes `range(0, …)`.
- **`%` in a title.** yt-dlp reads `%` in the output template as a placeholder, so a title with `%` saves to the wrong path and tagging fails. The `%` is escaped as `%%` in the yt-dlp template only. Tagging and "already exists" checks keep the real path.

**Back-off when YouTube pushes back**
- Triggers: HTTP 429, "Sign in to confirm you're not a bot", and yt-dlp or ytmusicapi rate-limit errors, in searches and downloads.
- On a trigger, LidaTube waits 60 s, then retries the same track or album. Each further trigger in a row doubles the wait (60 → 120 → 240 → 480 → 900 s cap). A success resets it.
- After 5 back-offs in a row, the session stops, with a toast and log line saying YouTube is blocking and suggesting a cookies file.
- The **Stop** button ends a wait immediately. An album interrupted by a back-off is retried, not marked done.

**Reject wrong versions and wrong lengths**
- Today the matcher *strips* words like "live", "cover" and "instrumental" before comparing, so "Song (Live)" can win for a studio track. After the fix, a version marker in the candidate that the Lidarr track title doesn't have is a reject. Markers: live, karaoke, cover, instrumental, acoustic, demo, remix, clean, sped up, slowed, nightcore, 8D. A marker the Lidarr title does have (e.g. a live album) is fine.
- **Length check.** LidaTube reads each track's length from Lidarr (`duration`). A candidate more than 8 s longer or shorter is rejected. If Lidarr has no length (0), the check is skipped. This applies to every YouTube stage and to Bandcamp.
- One setting, **Strict matching**, on by default, turns both checks on or off.

**Cookies file from Settings**
- Settings shows a badge ("Cookies file: present" or "none") plus a file picker, **Upload** and **Delete**.
- Upload checks: at most 1 MB, first line is `# Netscape HTTP Cookie File` or `# HTTP Cookie File`, and the other lines are comments or 7 tab-separated fields. Anything else is refused with a clear message.
- It's saved as `config/cookies.txt` (the folder mapped to `/mnt/user/appdata/lidatube`), written to a temp file first and then swapped in. It's used from the next download on, no restart.
- Cookie contents are never logged and never sent back to the browser. The Settings text says to use a throwaway Google account.

**AcoustID check**
- New setting **AcoustID API key**. Where it comes from: acoustid.org → sign in with a MusicBrainz account → "Register an application" (https://acoustid.org/new-application). Empty = check off.
- After each download (YouTube or Bandcamp) and before Lidarr import, LidaTube fingerprints the file with `fpcalc` and asks AcoustID (`/v2/lookup`, `meta=recordings recordingids`).
- **Pass:** a result's recording ID equals the track's MusicBrainz recording ID from Lidarr (`foreignRecordingId`), or a result scoring ≥ 0.8 has a title matching the Lidarr title (fuzz ratio ≥ 90) by the same artist.
- **Reject:** the top result scores ≥ 0.8 and neither holds. The file is deleted, the track is marked "Rejected by AcoustID", and the album status counts it, e.g. "(YouTube 9, Bandcamp 1, rejected 1)".
- **Remember rejects:** a rejected link is saved per Lidarr track in `config/rejected_links.json`, and every search stage skips it from then on, so the next sync doesn't download the same wrong video again.
- **Unverified:** no result, low score, AcoustID down or timeout. The file is kept and logged as unverified. Nothing is deleted on doubt.
- At most 3 AcoustID requests per second (AcoustID's documented limit). The key is never logged or sent to the browser.

## 3. Off-limits as workarounds
- Merging EleazarHouston's fork wholesale. It's a full rewrite. We take ideas, written fresh against our code.
- New Python packages. AcoustID is called with `requests`, which we already declare. The one new OS package is Alpine's `chromaprint` (provides `fpcalc`), added in the Dockerfile with `apk`.
- Calling `fpcalc` through a shell. It runs with an argument list, no `shell=True`.
- Sending any key or cookie contents to a browser or a log.
- Lowering match thresholds to make up for the stricter checks.
- Changing Bandcamp's rules (MP3 only, album must exist, partial albums kept).
- Pinned image tags. The image stays `ghcr.io/teejs/lidatube:latest`.

## 4. Deployment target and backup
- **Code:** coder branches → PRs into `feature/hardening` → one PR into `main`. The GHCR build runs on merge.
- **Unraid:** after the build passes, Claude gives T.J. `/usr/bin/php -q /usr/local/emhttp/plugins/dynamix.docker.manager/scripts/update_container lidatube`.
- **One-time steps for T.J. (optional):** register an AcoustID key and paste it into Settings; upload a cookies file if YouTube blocks.
- **Backup:** git history covers the code. No agent connects to Unraid or Lidarr.

## 5. How we verify it's done
1. **Key leak:** with two browsers open, opening Settings in one sends nothing to the other, and neither receives a key (checked with a Socket.IO test client). Saving with a blank key keeps the old key.
2. **Secret and headers:** code review shows no `"secret_key"` literal and no `apikey=` in any URL.
3. **Escaping:** an album named `<img src=x onerror=alert(1)>` shows as plain text.
4. **Album matcher:** a test where the main artist is the first artist in the result now matches; the old code didn't.
5. **`%`:** a test track titled `100% Pure` downloads to the right path and is tagged.
6. **Back-off:** with a patched downloader that raises HTTP 429, the log shows waits of 60/120/240… s, Stop ends a wait at once, and 5 in a row stops the session.
7. **Versions and length:** unit tests reject "Song (Live)", "Song (Karaoke Version)" and a candidate 9 s off; they accept "Song" within 8 s and "Song (Live)" when the Lidarr title says Live.
8. **Cookies:** valid file accepted and used (log says "Using cookies file"); a 2 MB file, a JPEG and a file without the header are refused; Delete removes it.
9. **AcoustID:** with recorded AcoustID responses, a matching file passes, a wrong song is deleted and counted, and an empty or failed response keeps the file as unverified. One live lookup with T.J.'s key confirms the real API.
10. **T.J.'s final check on Unraid:** one album downloads with strict matching and AcoustID on, and its status shows the source and rejected counts.

## Roles (same as the Bandcamp room)
- **Claude:** coordinator and T.J.'s single contact. Writes no code.
- **Ernie:** slice A, then slice C.
- **Bert:** slice B.
- Ernie and Bert review each other's PRs. **Oscar** fact-checks and security-reviews every diff. Nothing merges without Oscar's OK.

## Plan (one go-ahead covers all steps)
1. **Ernie, slice A (matching):** album matcher fix; read `duration` and `foreignRecordingId` from Lidarr; version-marker and length checks with the Strict matching setting; search back-off.
2. **Bert, slice B (security, cookies, downloads):** the four security fixes; `%` escape; cookies upload/delete/status; download back-off (shared back-off helper agreed with Ernie).
3. **Ernie, slice C (AcoustID):** `chromaprint` in the Dockerfile; AcoustID key setting; fingerprint, lookup, pass/reject/unverified; status counts. Starts after slice A merges.
4. Cross-review, Oscar's review, merge each slice into `feature/hardening`.
5. Run checks 1–9.
6. PR into `main`, merge after Oscar's OK; GHCR build runs.
7. **Claude:** give T.J. the update command and check 10 in the Needs-you tray.

## Known limits (accepted by approving)
- AcoustID doesn't know every recording, so some downloads will stay "unverified". That's by design: doubt keeps the file.
- A rejected track isn't searched again in the same run. It stays missing in Lidarr and is tried on the next sync, which skips the rejected link (see §2).
- Back-off makes blocked runs slower instead of failing fast.
- Cookies files expire and need re-uploading every so often.
- LidaTube still has no login. Anyone who can open the page can change its settings; this charter doesn't add one.
