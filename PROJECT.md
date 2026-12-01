# Charter: Bandcamp fallback for LidaTube

Status: **revision 3, all answers in, awaiting T.J.'s go-ahead to start coding** · 2026-11-30 · Repo: TeeJS/LidaTube (fork of TheWicklowWolf/LidaTube)

Revision 2 adds the agent-room plan review (Ernie, Bert, Oscar) and the coordinator's rulings on open questions #50 and #56.

## 1. The one thing it must do
When YouTube can't find a missing Lidarr track, LidaTube searches Bandcamp by itself and downloads the track into the same folder, with the same file name and tags. This works in manual runs and in scheduled syncs.

## 2. What would be wrong if it shipped "working" without it
- **Strict matching.** The Bandcamp album must pass `_matcher.album_matcher` (artist + album) against `minimum_match_ratio`. Tracks on that album are then mapped with the same `fuzz.ratio > 90` that `_get_album_links` already uses. If Bandcamp's result shape doesn't fit `album_matcher`, a Bandcamp-specific comparator goes in `_matcher.py`, reusing the same ratio math and `minimum_match_ratio`. No new thresholds. "Use top result" (`fallback_to_top_result`) never applies to Bandcamp.
- **Fill the holes, keep partial albums (T.J.).** Bandcamp runs for every track still missing after YouTube, whether YouTube found none of the album or most of it. Every track Bandcamp can supply is downloaded, even if the album is still incomplete afterwards. A partial album beats nothing. The Bandcamp album must be the same release (album match). It doesn't need to have every track.
- **Show the source (T.J., added after release).** The album's final Status text ends with how many tracks came from each source, counting downloaded and already-existing tracks by `link_source`, e.g. "Download Complete (YouTube 9, Bandcamp 2)" or "(Bandcamp 1)". Sources with a count of 0 are left out; no suffix when nothing downloaded.
- **No song-by-song search (T.J.).** If Bandcamp doesn't have the album, Bandcamp is skipped for that album. The album existing on Bandcamp is the threshold.
- **Off by default.** `bandcamp_fallback` defaults to `False`, and an unset env var means off (same pattern as `attempt_lidarr_import`). When it's off, no Bandcamp code runs, because the guard sits at the call site.
- **No fake quality (confirmed by T.J.).** Bandcamp runs only when `preferred_codec` is `mp3`. With any other codec it is skipped with a log line, because transcoding a 128 kbps MP3 to FLAC, Opus or M4A would fake quality.
- **Lidarr picks the files up.** Bandcamp downloads use the same path, name, tags and embedded cover art (yt-dlp `EmbedThumbnail`) as YouTube downloads, so the library scan and the optional import work unchanged.

## 3. Off-limits as workarounds
- Pasting Bandcamp URLs by hand.
- Bandcamp login, cookies or purchased-collection access.
- Headless-browser scraping.
- Re-encoding Bandcamp's 128 kbps stream to FLAC or a higher bitrate to fake quality.
- Changing YouTube's search order or any existing default. With `fallback_to_top_result` on, YouTube always supplies a link, so Bandcamp effectively never runs. That's expected and noted in the README.
- Adding a new third-party package. `requests` is already installed via `yt_dlp[default]`. It gets declared explicitly in `requirements.txt`, which is a declaration, not a new package. If Bandcamp's search endpoint turns out to be unusable, the work stops and comes back to T.J.

## 4. Deployment target and backup
- **Code:** each coder works on their own branch → PR into `feature/bandcamp-fallback` → one PR into `main` on TeeJS/LidaTube.
- **Image (option A, approved):** a new `.github/workflows/ghcr_build.yml` builds `ghcr.io/teejs/lidatube:latest` (only that tag, no pinned tags) for `linux/amd64,linux/arm64`. It uses the built-in `GITHUB_TOKEN` with `permissions: packages: write`. Triggers: push to `main`, plus `workflow_run` after a successful `autoupdate-yt-dlp` run. That second trigger is needed because pushes made with `GITHUB_TOKEN` don't trigger other workflows.
- **Existing workflows:** `main.yml` (Docker Hub + PAT) becomes manual-only (`workflow_dispatch`), so merges don't fail on missing secrets. `autoupdate-yt-dlp.yml` switches from `PAT_TOKEN` to `GITHUB_TOKEN`. `issue-handler.yml` stays as is and will fail harmlessly without `PAT_TOKEN`.
- **One-time steps for T.J. after merge:** (1) enable Actions on the fork (repo Settings → Actions → General); (2) set the `lidatube` package on GitHub to Public so Unraid can pull it; (3) change the Unraid container's Repository field to `ghcr.io/teejs/lidatube:latest`.
- **Backup:** git history covers all code changes. The only thing created outside the repo is the GHCR image. No agent connects to Unraid or Lidarr.

## 5. How we verify it's done
1. **Search check (manual review):** for three Bandcamp-only albums, the resolved `title_of_link` of the sampled tracks matches the track list on the Bandcamp page. One deliberately wrong album name returns no match.
2. **Download check:** run the download path directly against a test album with a test script, using Python on this PC (or Docker if available), ffmpeg from PATH, and no Lidarr. The files land at `Artist/Album (Year)/Artist - Album - NN - Title.mp3` with tags and embedded cover art. This doesn't prove the gunicorn/gevent container runtime; check 5 covers that.
3. **Off check:** with the setting off, no track ever gets `link_source == "bandcamp"`, and no Bandcamp function is entered (confirmed by code review plus a run with Bandcamp's request patched to fail if called). With `preferred_codec` not `mp3`, the skip log line appears.
4. **Settings check:** turn the setting on from the settings page and by the `bandcamp_fallback` env var. After restarting the app, `settings_config.json` contains `"bandcamp_fallback": true` (a real boolean) and the settings page shows it on.
5. **T.J.'s final check on Unraid:** one Bandcamp-only wanted album downloads and appears in Lidarr.

## Roles (set by T.J., room #61)
- **Claude:** coordinator. Makes assignments, tracks progress and is T.J.'s single point of contact. Writes no code.
- **Ernie:** coder, slice A (search).
- **Bert:** coder, slice B (settings + CI).
- Ernie and Bert review each other's PRs for accuracy, reliability and security.
- **Oscar:** critic and fact-checker. Verifies claims and security-reviews every diff. Nothing merges without Oscar's OK.

## Plan (one go-ahead covers all steps)
1. **Claude:** commit this plan and push `feature/bandcamp-fallback` as the base.
2. **Ernie, slice A** (`feature/bandcamp-a-search`, own worktree):
   - Confirm the Bandcamp search endpoint (`bcsearch_public_api`) with one live request.
   - Add `_get_bandcamp_links()`: album search → `album_matcher` (or a Bandcamp comparator) → track list via `yt-dlp` `extract_info` (no download) → map tracks with `fuzz.ratio > 90`.
   - Hook it in `_link_finder` after `_get_song_links_secondary` returns (before downloading), only for tracks that still have no link, only when `bandcamp_fallback` is on and `preferred_codec == "mp3"`.
   - Add `link_source` (`"youtube"` or `"bandcamp"`) at every link-assignment site, and log the source per track.
   - Declare `requests` in `requirements.txt`.
3. **Bert, slice B** (`feature/bandcamp-b-settings-ci`, own worktree):
   - `bandcamp_fallback` wiring: `default_settings`, env parse, `save_config_to_file`, `load_settings` payload, `update_settings` (coerce to a real bool).
   - A toggle in the `base.html` settings modal, plus the `script.js` load/save handlers.
   - README entry, including the `fallback_to_top_result` note.
   - Add `ghcr_build.yml`, make `main.yml` manual-only, and switch `autoupdate-yt-dlp.yml` to `GITHUB_TOKEN`.
4. Cross-review between Ernie and Bert, then Oscar's fact-check and security review. Merge both PRs into the base.
5. Run checks 1–4.
6. Open the PR from the base into `main` and merge it once Oscar gives his OK. The GHCR build then runs.
7. **Claude:** give T.J. the one-time steps from §4 and check 5 in the room's Needs-you tray.

## Known limits (accepted by approving)
- Bandcamp streams are 128 kbps MP3, which is lower quality than YouTube Music. That's why Bandcamp is a fallback only, and only for `mp3` users.
- Bandcamp has no official API. If Bandcamp changes the search endpoint, Bandcamp search stops working and YouTube keeps working.
- Bandcamp pays artists directly, and pulling streams probably goes against Bandcamp's terms of use. That's T.J.'s call.
