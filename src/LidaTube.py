import base64
import logging
import os
import json
import secrets
import threading
import requests
import time
from datetime import datetime
import youtubesearchpython
from ytmusicapi import YTMusic
from flask import Flask, render_template, request
from flask_socketio import SocketIO
import yt_dlp
import concurrent.futures
import re
from thefuzz import fuzz
import _matcher
import _backoff
import _acoustid
import _general
import tempfile

BANDCAMP_SEARCH_URL = "https://bandcamp.com/api/bcsearch_public_api/1/autocomplete_elastic"
# Strict matching length tolerances (charter section D): a starting point, checked on real albums before merge.
STRICT_TOLERANCE_SECONDS = 8
STRICT_TOLERANCE_VIDEO_SECONDS = 15
# Mask for secret values in settings (charter E, A1).
SECRET_MASK = "****"
# Bandcamp serves a "Client Challenge" page when a browser User-Agent arrives with a non-browser
# TLS fingerprint, and yt-dlp then needs curl_cffi impersonation. An honest, non-browser
# User-Agent gets the normal page, so all Bandcamp requests identify as LidaTube.
BANDCAMP_HEADERS = {"User-Agent": "LidaTube (+https://github.com/TeeJS/LidaTube)"}


def _result_link(item):
    """The link a search result would be saved as (YouTube Music, YTS, YTDLP or Bandcamp)."""
    if item.get("videoId"):
        return f'https://www.youtube.com/watch?v={item["videoId"]}'
    return item.get("link") or item.get("webpage_url") or item.get("original_url") or ""


def _link_key(link):
    """YouTube links compare by video ID, others by the full link."""
    match = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", link or "")
    return f"youtube:{match.group(1)}" if match else (link or "")


class DataHandler:
    def __init__(self):
        logging.basicConfig(level=logging.WARNING, format="%(message)s")
        self.general_logger = logging.getLogger()

        app_name_text = os.path.basename(__file__).replace(".py", "")
        release_version = os.environ.get("RELEASE_VERSION", "unknown")
        self.general_logger.warning(f"{'*' * 50}\n")
        self.general_logger.warning(f"{app_name_text} Version: {release_version}\n")
        self.general_logger.warning(f"{'*' * 50}")

        self.lidarr_items = []
        self.lidarr_futures = []
        self.lidarr_status = "idle"
        self.lidarr_stop_event = threading.Event()

        self.ytdlp_items = []
        self.ytdlp_futures = []
        self.ytdlp_status = "idle"
        self.ytdlp_stop_event = threading.Event()
        # Back-off (charter section C). One YouTube session shared by every search and download, so 5 triggers in a
        # row anywhere stop the run. Bandcamp has its own session: giving up there only skips Bandcamp for that album.
        self.youtube_backoff = _backoff.BackoffSession(self.ytdlp_stop_event, self.general_logger, "YouTube is blocking LidaTube")
        self.bandcamp_backoff = _backoff.BackoffSession(self.ytdlp_stop_event, self.general_logger, "Bandcamp is refusing requests")
        # AcoustID has its own session: giving up only leaves files unverified, it never stops the run.
        self.acoustid_backoff = _backoff.BackoffSession(self.ytdlp_stop_event, self.general_logger, "AcoustID is refusing lookups")
        self.rejected_links_lock = threading.Lock()

        self.ytdlp_in_progress_flag = False
        self.index = 0
        self.percent_completion = 0

        self.clients_connected_counter = 0
        self.config_folder = "config"
        self.download_folder = "downloads"

        if not os.path.exists(self.config_folder):
            os.makedirs(self.config_folder)

        full_cookies_path = os.path.join(self.config_folder, "cookies.txt")
        self.cookies_path = full_cookies_path if os.path.exists(full_cookies_path) else None

        self.rejected_links_file = os.path.join(self.config_folder, "rejected_links.json")
        self.rejected_links = self._load_rejected_links()

        self.load_environ_or_config_settings()

    def load_environ_or_config_settings(self):
        # Defaults
        default_settings = {
            "lidarr_address": "http://192.168.1.2:8686",
            "lidarr_api_key": "",
            "lidarr_api_timeout": 120.0,
            "thread_limit": 1,
            "sleep_interval": 0,
            "fallback_to_top_result": False,
            "library_scan_on_completion": True,
            "sync_schedule": [],
            "minimum_match_ratio": 90,
            "secondary_search": "YTS",
            "preferred_codec": "mp3",
            "attempt_lidarr_import": False,
            "bandcamp_fallback": False,
            "strict_matching": True,
            "acoustid_app_key": "",
            "acoustid_user_key": "",
        }

        # Load settings from environmental variables (which take precedence) over the configuration file.
        self.lidarr_address = os.environ.get("lidarr_address", "")
        self.lidarr_api_key = os.environ.get("lidarr_api_key", "")
        lidarr_api_timeout = os.environ.get("lidarr_api_timeout", "")
        self.lidarr_api_timeout = float(lidarr_api_timeout) if lidarr_api_timeout else ""
        thread_limit = os.environ.get("thread_limit", "")
        self.thread_limit = int(thread_limit) if thread_limit else ""
        sleep_interval = os.environ.get("sleep_interval", "")
        self.sleep_interval = float(sleep_interval) if sleep_interval else ""
        fallback_to_top_result = os.environ.get("fallback_to_top_result", "")
        self.fallback_to_top_result = fallback_to_top_result.lower() == "true" if fallback_to_top_result != "" else ""
        library_scan_on_completion = os.environ.get("library_scan_on_completion", "")
        self.library_scan_on_completion = library_scan_on_completion.lower() == "true" if library_scan_on_completion != "" else ""
        sync_schedule = os.environ.get("sync_schedule", "")
        self.sync_schedule = self.parse_sync_schedule(sync_schedule) if sync_schedule != "" else ""
        minimum_match_ratio = os.environ.get("minimum_match_ratio", "")
        self.minimum_match_ratio = float(minimum_match_ratio) if minimum_match_ratio else ""
        self.secondary_search = os.environ.get("secondary_search", "")
        self.preferred_codec = os.environ.get("preferred_codec", "")
        attempt_lidarr_import = os.environ.get("attempt_lidarr_import", "")
        self.attempt_lidarr_import = attempt_lidarr_import.lower() == "true" if attempt_lidarr_import != "" else ""
        bandcamp_fallback = os.environ.get("bandcamp_fallback", "")
        self.bandcamp_fallback = bandcamp_fallback.lower() == "true" if bandcamp_fallback != "" else ""
        strict_matching = os.environ.get("strict_matching", "")
        self.strict_matching = strict_matching.lower() == "true" if strict_matching != "" else ""
        self.acoustid_app_key = os.environ.get("acoustid_app_key", "")
        self.acoustid_user_key = os.environ.get("acoustid_user_key", "")

        # Load variables from the configuration file if not set by environmental variables.
        try:
            self.settings_config_file = os.path.join(self.config_folder, "settings_config.json")
            if os.path.exists(self.settings_config_file):
                self.general_logger.warning(f"Loading Settings via config file")
                with open(self.settings_config_file, "r") as json_file:
                    ret = json.load(json_file)
                    for key in ret:
                        if getattr(self, key) == "":
                            setattr(self, key, ret[key])
        except Exception as e:
            self.general_logger.error(f"Error Loading Config: {str(e)}")

        # Load defaults if not set by an environmental variable or configuration file.
        for key, value in default_settings.items():
            if getattr(self, key) == "":
                setattr(self, key, value)

        # Save config.
        self.save_config_to_file()

        # Start Scheduler
        thread = threading.Thread(target=self.schedule_checker, name="Schedule_Thread")
        thread.daemon = True
        thread.start()

    def save_config_to_file(self):
        try:
            with open(self.settings_config_file, "w") as json_file:
                json.dump(
                    {
                        "lidarr_address": self.lidarr_address,
                        "lidarr_api_key": self.lidarr_api_key,
                        "lidarr_api_timeout": self.lidarr_api_timeout,
                        "thread_limit": self.thread_limit,
                        "sleep_interval": self.sleep_interval,
                        "fallback_to_top_result": self.fallback_to_top_result,
                        "library_scan_on_completion": self.library_scan_on_completion,
                        "sync_schedule": self.sync_schedule,
                        "minimum_match_ratio": self.minimum_match_ratio,
                        "secondary_search": self.secondary_search,
                        "preferred_codec": self.preferred_codec,
                        "attempt_lidarr_import": self.attempt_lidarr_import,
                        "bandcamp_fallback": self.bandcamp_fallback,
                        "strict_matching": self.strict_matching,
                        "acoustid_app_key": self.acoustid_app_key,
                        "acoustid_user_key": self.acoustid_user_key,
                    },
                    json_file,
                    indent=4,
                )

        except Exception as e:
            self.general_logger.error(f"Error Saving Config: {str(e)}")

    def connect(self):
        socketio.emit("lidarr_update", {"status": self.lidarr_status, "data": self.lidarr_items})
        socketio.emit("ytdlp_update", {"status": self.ytdlp_status, "data": self.ytdlp_items, "percent_completion": self.percent_completion})
        self.clients_connected_counter += 1

    def disconnect(self):
        self.clients_connected_counter = max(0, self.clients_connected_counter - 1)

    def schedule_checker(self):
        try:
            while True:
                current_hour = time.localtime().tm_hour
                within_time_window = any(t == current_hour for t in self.sync_schedule)

                if within_time_window:
                    self.general_logger.warning(f"Time to Start - as in a time window: {self.sync_schedule}")
                    self.get_wanted_albums_from_lidarr()
                    if self.lidarr_items:
                        x = list(range(len(self.lidarr_items)))
                        self.add_items_to_download(x)
                    else:
                        self.general_logger.warning("No Missing Albums")

                    self.general_logger.warning("Big sleep for 1 Hour")
                    time.sleep(3600)
                    self.general_logger.warning(f"Checking every 10 minutes as not in a sync time window: {self.sync_schedule}")
                else:
                    time.sleep(600)

        except Exception as e:
            self.general_logger.error(f"Error in Scheduler: {str(e)}")
            self.general_logger.error(f"Scheduler Stopped")

    def get_wanted_albums_from_lidarr(self):
        try:
            self.general_logger.warning(f"Accessing Lidarr API")
            self.lidarr_status = "busy"
            self.lidarr_stop_event.clear()
            self.lidarr_items = []
            page = 1
            while True:
                if self.lidarr_stop_event.is_set():
                    return
                endpoint = f"{self.lidarr_address}/api/v1/wanted/missing?includeArtist=true"
                params = {"page": page}
                headers = {"X-Api-Key": self.lidarr_api_key}
                response = requests.get(endpoint, params=params, headers=headers, timeout=self.lidarr_api_timeout)
                if response.status_code == 200:
                    wanted_missing_albums = response.json()
                    if not wanted_missing_albums["records"]:
                        break
                    for album in wanted_missing_albums["records"]:
                        if self.lidarr_stop_event.is_set():
                            break
                        parsed_date = datetime.fromisoformat(album["releaseDate"].replace("Z", "+00:00"))
                        album_year = parsed_date.year
                        album_name = _general.convert_to_lidarr_format(album["title"])
                        album_folder = f"{album_name} ({album_year})"
                        album_full_path = os.path.join(album["artist"]["path"], album_folder)
                        album_release_id = album["releases"][0]["id"]
                        new_item = {
                            "artist_id": album["artistId"],
                            "artist_path": album["artist"]["path"],
                            "artist": album["artist"]["artistName"],
                            "album_name": album_name,
                            "album_folder": album_folder,
                            "album_full_path": album_full_path,
                            "album_year": album_year,
                            "album_id": album["id"],
                            "album_release_id": album_release_id,
                            "album_genres": ", ".join(album["genres"]),
                            "track_count": 0,
                            "missing_count": 0,
                            "missing_tracks": [],
                            "checked": True,
                            "status": "",
                        }
                        self.lidarr_items.append(new_item)

                    page += 1
                else:
                    self.general_logger.error(f"Lidarr Wanted API Error Code: {response.status_code}")
                    self.general_logger.error(f"Lidarr Wanted API Error Text: {response.text}")
                    socketio.emit("new_toast_msg", {"title": f"Lidarr API Error: {response.status_code}", "message": response.text})
                    break

            self.lidarr_items.sort(key=lambda x: (x["artist"], x["album_name"]))

            with concurrent.futures.ThreadPoolExecutor(max_workers=self.thread_limit) as executor:
                self.lidarr_futures = [executor.submit(self.get_missing_tracks_for_album, album) for album in self.lidarr_items]
                concurrent.futures.wait(self.lidarr_futures)

            self.lidarr_status = "stopped" if self.lidarr_stop_event.is_set() else "complete"

        except Exception as e:
            self.general_logger.error(f"Error Getting Missing Albums: {str(e)}")
            self.lidarr_status = "error"
            socketio.emit("new_toast_msg", {"title": "Error Getting Missing Albums", "message": str(e)})

        finally:
            socketio.emit("lidarr_update", {"status": self.lidarr_status, "data": self.lidarr_items})

    def get_missing_tracks_for_album(self, req_album):
        self.general_logger.warning(f'Reading Missing Track list of {req_album["artist"]} - {req_album["album_name"]} from Lidarr API')
        endpoint = f"{self.lidarr_address}/api/v1/track"
        params = {"albumId": req_album["album_id"]}
        headers = {"X-Api-Key": self.lidarr_api_key}
        try:
            response = requests.get(endpoint, params=params, headers=headers, timeout=self.lidarr_api_timeout)
            if response.status_code == 200:
                tracks = response.json()
                track_count = len(tracks)
                for track in tracks:
                    if self.lidarr_stop_event.is_set():
                        return
                    if not track.get("hasFile", False):
                        new_item = {
                            "artist": req_album["artist"],
                            "track_title": track["title"],
                            "track_number": track["trackNumber"],
                            "absolute_track_number": track["absoluteTrackNumber"],
                            "track_id": track["id"],
                            "link": "",
                            "title_of_link": "",
                            "link_source": "",
                            "duration_ms": track.get("duration") or 0,
                            "recording_id": track.get("foreignRecordingId") or "",
                            "album_name": req_album["album_name"],
                        }
                        req_album["missing_tracks"].append(new_item)

                req_album["track_count"] = track_count
                req_album["missing_count"] = len(req_album["missing_tracks"])

            else:
                self.general_logger.error(req_album["album_name"])
                self.general_logger.error(f"Lidarr Track API Error Code: {response.status_code}")
                self.general_logger.error(f"Lidarr Track API Error Text: {response.text}")

        except Exception as e:
            self.general_logger.error(req_album["album_name"])
            self.general_logger.error(f"Error Getting Missing Tracks: {str(e)}")
            socketio.emit("new_toast_msg", {"title": "Error Getting Missing Tracks", "message": str(e)})

    def attempt_lidarr_song_import(self, req_album, song, filename):
        try:
            self.general_logger.warning(f"Attempting import of song via Lidarr API")
            endpoint = f"{self.lidarr_address}/api/v1/manualimport"
            headers = {"X-Api-Key": self.lidarr_api_key, "Content-Type": "application/json"}
            full_file_path = os.path.join(req_album["album_full_path"], filename)
            data = {
                "id": song["track_id"],
                "path": full_file_path,
                "name": song["track_title"],
                "artistId": req_album["artist_id"],
                "albumId": req_album["album_id"],
                "albumReleaseId": req_album["album_release_id"],
                "quality": {},
                "releaseGroup": "",
                "indexerFlags": 0,
                "downloadId": "",
                "additionalFile": False,
                "replaceExistingFiles": False,
                "disableReleaseSwitching": False,
                "rejections": [],
            }
            response = requests.post(endpoint, json=[data], headers=headers)
            if response.status_code == 202:
                self.general_logger.warning(f"Song import initiated")
            else:
                self.general_logger.error(f"Import Attempt - Failed to initiate song import: {response.status_code}")
                self.general_logger.error(f"Import Attempt - Error message: {response.text}")

        except Exception as e:
            self.general_logger.error(f"Error occurred while attempting import of song: {str(e)}")

    def trigger_lidarr_scan(self):
        try:
            endpoint = "/api/v1/rootfolder"
            headers = {"X-Api-Key": self.lidarr_api_key}
            root_folder_list = []
            response = requests.get(f"{self.lidarr_address}{endpoint}", headers=headers)
            endpoint = "/api/v1/command"
            if response.status_code == 200:
                root_folders = response.json()
                for folder in root_folders:
                    root_folder_list.append(folder["path"])
            else:
                self.general_logger.warning(f"No Lidarr root folders found")

            if root_folder_list:
                data = {"name": "RescanFolders", "folders": root_folder_list}
                headers = {"X-Api-Key": self.lidarr_api_key, "Content-Type": "application/json"}
                response = requests.post(f"{self.lidarr_address}{endpoint}", json=data, headers=headers)
                if response.status_code != 201:
                    self.general_logger.warning(f"Failed to start lidarr library scan")

        except Exception as e:
            self.general_logger.error(f"Lidarr library scan failed: {str(e)}")

        else:
            self.general_logger.warning(f"Lidarr library scan started")

    def add_items_to_download(self, data):
        try:
            self.ytdlp_stop_event.clear()
            if self.ytdlp_status == "complete" or self.ytdlp_status == "stopped":
                self.ytdlp_items = []
                self.percent_completion = 0
            for i in range(len(self.lidarr_items)):
                if i in data:
                    self.lidarr_items[i]["status"] = "Queued"
                    self.lidarr_items[i]["checked"] = True
                    self.ytdlp_items.append(self.lidarr_items[i])
                else:
                    self.lidarr_items[i]["checked"] = False

            if self.ytdlp_in_progress_flag == False:
                self.index = 0
                self.ytdlp_in_progress_flag = True
                thread = threading.Thread(target=self.master_queue, name="Queue_Thread")
                thread.daemon = True
                thread.start()

        except Exception as e:
            self.general_logger.error(str(e))
            socketio.emit("new_toast_msg", {"title": "Error adding new items", "message": str(e)})

        finally:
            socketio.emit("ytdlp_update", {"status": self.ytdlp_status, "data": self.ytdlp_items, "percent_completion": self.percent_completion})
            socketio.emit("new_toast_msg", {"title": "Download Queue Updated", "message": "New Items added to Queue"})

    def master_queue(self):
        self.youtube_backoff.success()
        self.bandcamp_backoff.success()
        self.acoustid_backoff.success()
        try:
            while not self.ytdlp_stop_event.is_set() and self.index < len(self.ytdlp_items):
                self.ytdlp_status = "running"
                with concurrent.futures.ThreadPoolExecutor(max_workers=self.thread_limit) as executor:
                    self.ytdlp_futures = []
                    start_position = self.index
                    for req_album in self.ytdlp_items[start_position:]:
                        if self.ytdlp_stop_event.is_set():
                            break
                        self.ytdlp_futures.append(executor.submit(self.find_link_and_download, req_album))
                    concurrent.futures.wait(self.ytdlp_futures)

            if self.ytdlp_stop_event.is_set():
                self.ytdlp_status = "stopped"
                self.general_logger.warning("Downloading Stopped")
                self.ytdlp_in_progress_flag = False
            else:
                self.ytdlp_status = "complete"
                self.general_logger.warning("Downloading Finished")
                self.ytdlp_in_progress_flag = False
                if self.library_scan_on_completion:
                    self.trigger_lidarr_scan()

        except Exception as e:
            self.general_logger.error(f"Error in Master Queue: {str(e)}")
            self.ytdlp_status = "failed"
            socketio.emit("new_toast_msg", {"title": "Error in Master Queue", "message": str(e)})

        finally:
            socketio.emit("ytdlp_update", {"status": self.ytdlp_status, "data": self.ytdlp_items, "percent_completion": self.percent_completion})
            socketio.emit("new_toast_msg", {"title": "End of Session", "message": f"Downloading {self.ytdlp_status.capitalize()}"})

    def find_link_and_download(self, req_album):
        try:
            self._link_finder(req_album)
            if self.ytdlp_stop_event.is_set():
                return
            req_album["status"] = "Starting Download"
            artist_str = os.path.basename(req_album["artist_path"].rstrip("/"))
            album_name = req_album["album_name"]
            folder_with_year = req_album["album_folder"]
            grabbed_count = 0
            existing_count = 0
            error_count = 0
            rejected_count = 0
            source_counts = {"youtube": 0, "bandcamp": 0}
            song_links = [x for x in req_album["missing_tracks"] if x["link"] != ""]
            total_req = len(song_links)
            self.general_logger.warning(f"Valid link count of {total_req} for: {artist_str} - {album_name}")
            for song in song_links:
                if self.ytdlp_stop_event.is_set():
                    return
                else:
                    title = song["title_of_link"]
                    link = song["link"]
                    self.general_logger.warning(f"Starting Download of: {title}")
                    title_str = _general.convert_to_lidarr_format(title)
                    track_number = str(song["absolute_track_number"]).zfill(2)
                    file_name = os.path.join(artist_str, folder_with_year, f"{artist_str} - {album_name} - {track_number} - {title_str}")
                    full_file_path = os.path.join(self.download_folder, file_name)
                    full_file_path_with_ext = f"{full_file_path}.{self.preferred_codec}"

                    if os.path.exists(full_file_path_with_ext):
                        existing_count += 1
                        self._count_link_source(source_counts, song)
                        self.general_logger.warning(f"File Already Exists: {artist_str} - {title_str}")
                    else:
                        try:
                            temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
                            # B2: escape literal % as %% for yt-dlp's output template.
                            safe_file_name = file_name.replace("%", "%%")
                            ydl_opts = {
                                "logger": self.general_logger,
                                "ffmpeg_location": "/usr/bin/ffmpeg",
                                "format": "bestaudio",
                                "outtmpl": f"{safe_file_name}.%(ext)s",
                                "paths": {"home": self.download_folder, "temp": temp_dir.name},
                                "quiet": False,
                                "progress_hooks": [self.progress_callback],
                                "writethumbnail": True,
                                "postprocessors": [
                                    {
                                        "key": "FFmpegExtractAudio",
                                        "preferredcodec": self.preferred_codec,
                                        "preferredquality": "0",
                                    },
                                    {
                                        "key": "EmbedThumbnail",
                                    },
                                    {
                                        "key": "FFmpegMetadata",
                                    },
                                ],
                            }
                            if song.get("link_source") == "bandcamp":
                                # Honest User-Agent; no cookies are ever sent to Bandcamp.
                                ydl_opts["http_headers"] = BANDCAMP_HEADERS
                            elif self.cookies_path:
                                ydl_opts["cookiefile"] = self.cookies_path

                            # Use slice A's unified back-off sessions.
                            backoff_session = self.bandcamp_backoff if song.get("link_source") == "bandcamp" else self.youtube_backoff

                            def _download():
                                # Context manager closes the downloader (upstream #76 memory-leak fix).
                                with yt_dlp.YoutubeDL(ydl_opts) as yt_downloader:
                                    yt_downloader.download([link])

                            try:
                                backoff_session.run(_download)
                            except _backoff.BackoffExhausted:
                                raise
                            except _backoff.BackoffStopped:
                                raise

                            self.general_logger.warning(f"DL Complete : {link}")
                            if self._acoustid_check(song, req_album, full_file_path_with_ext) == _acoustid.REJECT:
                                rejected_count += 1
                            else:
                                _general.add_metadata(self.general_logger, song, req_album, full_file_path_with_ext)
                                grabbed_count += 1
                                self._count_link_source(source_counts, song)
                                if self.attempt_lidarr_import:
                                    self.attempt_lidarr_song_import(req_album, song, f"{artist_str} - {album_name} - {track_number} - {title_str}.{self.preferred_codec}")

                            self.ytdlp_stop_event.wait(self.sleep_interval)
                            if self.ytdlp_stop_event.is_set():
                                return

                        except _backoff.BackoffExhausted:
                            raise
                        except _backoff.BackoffStopped:
                            raise
                        except Exception as e:
                            self.general_logger.error(f"Error downloading song: {link}. Error message: {e}")
                            error_count += 1

                        finally:
                            temp_dir.cleanup()

                song_processed_count = grabbed_count + error_count + existing_count + rejected_count
                req_album["status"] = f"Processed: {song_processed_count} of {total_req}"
                self.percent_completion = 100 * (self.index / len(self.ytdlp_items)) if self.ytdlp_items else 0
                socketio.emit("ytdlp_update", {"status": self.ytdlp_status, "data": self.ytdlp_items, "percent_completion": self.percent_completion})

            if self.ytdlp_stop_event.is_set():
                req_album["status"] = "Download Stopped"
            else:
                if total_req < req_album["missing_count"]:
                    req_album["status"] = "Album Incomplete"
                elif grabbed_count + existing_count == total_req:
                    req_album["status"] = "Download Complete"
                elif error_count == total_req:
                    req_album["status"] = "Download Failed"
                else:
                    req_album["status"] = "Partially Complete"
            req_album["status"] += self._source_summary(source_counts, rejected_count)

        except _backoff.BackoffStopped:
            req_album["status"] = "Download Stopped"

        except _backoff.BackoffExhausted as e:
            message = "YouTube is blocking LidaTube. Try uploading a cookies file in Settings."
            self.general_logger.error(f"{message} ({str(e)})")
            socketio.emit("new_toast_msg", {"title": "YouTube is blocking", "message": message})
            req_album["status"] = "Stopped: YouTube is blocking"
            self.ytdlp_stop_event.set()

        except Exception as e:
            self.general_logger.error(f"Error Downloading: {str(e)}")
            req_album["status"] = "Download Error"

        finally:
            self.index += 1
            self.percent_completion = 100 * (self.index / len(self.ytdlp_items)) if self.ytdlp_items else 0
            socketio.emit("ytdlp_update", {"status": self.ytdlp_status, "data": self.ytdlp_items, "percent_completion": self.percent_completion})

    def _count_link_source(self, source_counts, song):
        source = song.get("link_source", "")
        if source in source_counts:
            source_counts[source] += 1

    def _source_summary(self, source_counts, rejected_count=0):
        labels = {"youtube": "YouTube", "bandcamp": "Bandcamp"}
        parts = [f"{labels[source]} {count}" for source, count in source_counts.items() if count > 0]
        if rejected_count:
            parts.append(f"rejected {rejected_count}")
        return f" ({', '.join(parts)})" if parts else ""

    def _acoustid_check(self, song, req_album, file_path):
        """AcoustID check (charter section F). Returns pass, reject or unverified. A reject deletes the file."""
        if not (self.acoustid_app_key and self.acoustid_user_key):
            return _acoustid.UNVERIFIED
        label = f'{req_album["artist"]} - {song["track_title"]}'
        try:
            duration, fp = _acoustid.fingerprint(file_path)
            client = _acoustid.Client(self.acoustid_app_key, self.acoustid_user_key)
            results = self.acoustid_backoff.run(client.lookup, duration, fp)
            result = _acoustid.verdict(results, song.get("recording_id", ""), song["track_title"], req_album["artist"])
        except _acoustid.UserKeyRequired:
            self.general_logger.error(f"AcoustID needs a User key. Kept unverified: {label}")
            return _acoustid.UNVERIFIED
        except _backoff.BackoffStopped:
            raise
        except _backoff.BackoffExhausted:
            self.general_logger.error(f"AcoustID is refusing lookups. Kept unverified: {label}")
            return _acoustid.UNVERIFIED
        except Exception as e:
            # Never log the exception's request details: keys travel in the POST body.
            self.general_logger.error(f"AcoustID check failed ({type(e).__name__}). Kept unverified: {label}")
            return _acoustid.UNVERIFIED

        if result == _acoustid.REJECT:
            try:
                os.remove(file_path)
            except OSError as e:
                self.general_logger.error(f"Could not delete rejected file {file_path}: {e}")
            self._remember_rejected(song)
            self.general_logger.warning(f'Rejected by AcoustID: {label} ({song["link"]})')
        elif result == _acoustid.PASS:
            self.general_logger.warning(f"AcoustID verified: {label}")
        else:
            self.general_logger.warning(f"AcoustID unverified (kept): {label}")
        return result

    def _load_rejected_links(self):
        try:
            if os.path.exists(self.rejected_links_file):
                with open(self.rejected_links_file, "r") as json_file:
                    data = json.load(json_file)
                return {str(k): list(v) for k, v in data.items()}
        except Exception as e:
            self.general_logger.error(f"Error loading rejected links: {str(e)}")
        return {}

    def _remember_rejected(self, song):
        with self.rejected_links_lock:
            links = self.rejected_links.setdefault(str(song["track_id"]), [])
            key = _link_key(song["link"])
            if key not in links:
                links.append(key)
            try:
                tmp_path = f"{self.rejected_links_file}.tmp"
                with open(tmp_path, "w") as json_file:
                    json.dump(self.rejected_links, json_file, indent=4)
                os.replace(tmp_path, self.rejected_links_file)
            except Exception as e:
                self.general_logger.error(f"Error saving rejected links: {str(e)}")

    def _is_rejected(self, missing_track, link):
        rejected = self.rejected_links.get(str(missing_track.get("track_id")))
        return bool(rejected and link and _link_key(link) in rejected)

    def progress_callback(self, d):
        if self.ytdlp_stop_event.is_set():
            raise Exception("Cancelled")
        if d["status"] == "finished":
            self.general_logger.warning("Download complete")

        elif d["status"] == "downloading":
            self.general_logger.warning(f'Downloaded {d["_percent_str"]} of {d["_total_bytes_str"]} at {d["_speed_str"]}')

    def _link_finder(self, req_album):
        try:
            self.general_logger.warning(f'Searching for: {req_album["artist"]} - {req_album["album_name"]}')
            artist = req_album["artist"]
            album_name = req_album["album_name"]
            number_tracks_in_album = req_album["track_count"]
            number_of_missing_tracks = req_album["missing_count"]
            query_text = f"{artist} - {album_name}"

            cleaned_artist = _general.string_cleaner(artist).lower()
            cleaned_album = _general.string_cleaner(album_name).lower()

            whole_album_required = number_tracks_in_album == number_of_missing_tracks
            if whole_album_required:
                self._get_album_links(req_album, artist, album_name, cleaned_artist, cleaned_album, query_text)

            # Check if there are links for each track
            number_of_links = len([x["link"] for x in req_album["missing_tracks"] if x["link"] != ""])
            all_tracks_found = number_of_links == len(req_album["missing_tracks"])
            if all_tracks_found:
                req_album["status"] = "All Tracks Found"
                socketio.emit("ytdlp_update", {"status": self.ytdlp_status, "data": self.ytdlp_items, "percent_completion": self.percent_completion})
                self.general_logger.warning(f'Links found for all tracks of: {req_album["artist"]} - {req_album["album_name"]}')
            else:
                req_album["status"] = "Searching"
                socketio.emit("ytdlp_update", {"status": self.ytdlp_status, "data": self.ytdlp_items, "percent_completion": self.percent_completion})
                self._get_song_links(req_album, artist, cleaned_artist)

                # Second Check
                number_of_links = len([x["link"] for x in req_album["missing_tracks"] if x["link"] != ""])
                all_tracks_found = number_of_links == len(req_album["missing_tracks"])
                if all_tracks_found:
                    req_album["status"] = "All Tracks Found"
                    socketio.emit("ytdlp_update", {"status": self.ytdlp_status, "data": self.ytdlp_items, "percent_completion": self.percent_completion})
                    self.general_logger.warning(f'Links found for all Tracks of: {req_album["artist"]} - {req_album["album_name"]}')
                else:
                    self.general_logger.warning(f'Not all tracks found, searching again: {req_album["artist"]} - {req_album["album_name"]}')
                    self._get_song_links_secondary(req_album, artist, cleaned_artist)

            # Bandcamp fallback: only for tracks YouTube could not supply, and only when enabled.
            if self.bandcamp_fallback and not self.ytdlp_stop_event.is_set():
                if any(x["link"] == "" for x in req_album["missing_tracks"]):
                    if self.preferred_codec == "mp3":
                        self._get_bandcamp_links(req_album, artist, album_name, cleaned_artist, cleaned_album)
                    else:
                        self.general_logger.warning(f'Bandcamp fallback skipped (preferred_codec is {self.preferred_codec}, Bandcamp only offers 128 kbps MP3): {req_album["artist"]} - {req_album["album_name"]}')

            for track in req_album["missing_tracks"]:
                if track["link"] != "":
                    self.general_logger.warning(f'Link source {track.get("link_source", "")}: {req_album["artist"]} - {track["track_title"]}')

        except (_backoff.BackoffExhausted, _backoff.BackoffStopped):
            raise
        except Exception as e:
            self.general_logger.error(f"Error in Link Finder: {str(e)}")

    def _get_bandcamp_links(self, req_album, artist, album_name, cleaned_artist, cleaned_album):
        try:
            self.general_logger.warning(f'Searching Bandcamp for: {req_album["artist"]} - {req_album["album_name"]}')
            payload = {"search_text": f"{artist} {album_name}", "search_filter": "a", "full_page": False, "fan_id": None}
            response = self.bandcamp_backoff.run(self._bandcamp_post, payload)
            results = response.json().get("auto", {}).get("results", []) or []

            # Adapt Bandcamp results to the shape album_matcher expects.
            candidates = []
            for result in results:
                url = result.get("item_url_path", "")
                if result.get("type") != "a" or not url.startswith("https://"):
                    continue
                candidates.append({"type": "Album", "title": result.get("name", ""), "artists": [{"name": result.get("band_name", "")}], "url": url})

            album_match = _matcher.album_matcher(self.minimum_match_ratio, artist, album_name, cleaned_artist, cleaned_album, candidates)
            if not album_match:
                self.general_logger.warning(f'No matching Bandcamp album for: {req_album["artist"]} - {req_album["album_name"]}')
                return
            if self.ytdlp_stop_event.is_set():
                return

            ydl_opts = {"quiet": True, "no_warnings": True, "ignoreerrors": True, "http_headers": BANDCAMP_HEADERS, "logger": self.general_logger}
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                album_info = self.bandcamp_backoff.run(ydl.extract_info, album_match["url"], download=False)

            # Tracks without a stream (Bandcamp "file": null) have no formats and are never linked.
            streamable_tracks = [e for e in (album_info or {}).get("entries") or [] if e and e.get("formats")]
            self.general_logger.warning(f'Bandcamp album {album_match["url"]} has {len(streamable_tracks)} streamable tracks')

            for missing_track in req_album["missing_tracks"]:
                if self.ytdlp_stop_event.is_set():
                    return
                if missing_track["link"] != "":
                    continue
                missing_track_title = _general.string_cleaner(missing_track["track_title"])
                for track in streamable_tracks:
                    track_title = track.get("track") or track.get("title") or ""
                    if not self._strict_ok(missing_track, track_title, track.get("duration"), STRICT_TOLERANCE_SECONDS, track.get("webpage_url") or track.get("original_url")):
                        continue
                    if fuzz.ratio(_general.string_cleaner(track_title), missing_track_title) > 90:
                        missing_track["link"] = track.get("webpage_url") or track.get("original_url")
                        missing_track["title_of_link"] = track_title
                        missing_track["link_source"] = "bandcamp"
                        break

            number_of_links = len([x for x in req_album["missing_tracks"] if x.get("link_source") == "bandcamp"])
            self.general_logger.warning(f'Bandcamp supplied {number_of_links} tracks for: {req_album["artist"]} - {req_album["album_name"]}')

        except _backoff.BackoffStopped:
            return
        except _backoff.BackoffExhausted as e:
            self.general_logger.error(f'Bandcamp skipped for {req_album["artist"]} - {req_album["album_name"]}: {str(e)}')
        except Exception as e:
            self.general_logger.error(f"Error in Bandcamp Search: {str(e)}")

    def _bandcamp_post(self, payload):
        response = requests.post(BANDCAMP_SEARCH_URL, json=payload, headers=BANDCAMP_HEADERS, timeout=30)
        response.raise_for_status()
        return response

    def _strict_ok(self, missing_track, candidate_title, candidate_duration, tolerance_seconds, candidate_link=""):
        """Strict matching (charter section D): reject other versions and wrong lengths.
        Links AcoustID rejected for this track (charter section F) are always skipped."""
        if self._is_rejected(missing_track, candidate_link):
            return False
        if not self.strict_matching:
            return True
        # Markers in the album name count as wanted too, so a live album accepts live tracks.
        wanted_text = f'{missing_track["track_title"]} {missing_track.get("album_name", "")}'
        return _matcher.candidate_ok(wanted_text, missing_track.get("duration_ms", 0), candidate_title, candidate_duration, tolerance_seconds)

    def _strict_filter(self, missing_track, search_results, tolerance_seconds):
        if not search_results:
            return search_results
        kept = [r for r in search_results if self._strict_ok(missing_track, r.get("title", ""), r.get("duration_seconds") or r.get("duration"), tolerance_seconds, _result_link(r))]
        if len(kept) != len(search_results):
            self.general_logger.warning(f'Strict matching rejected {len(search_results) - len(kept)} of {len(search_results)} results for: {missing_track["artist"]} - {missing_track["track_title"]}')
        return kept

    def _get_song_links_secondary(self, req_album, artist, cleaned_artist):
        try:
            ytmusic = YTMusic()
            for missing_track in req_album["missing_tracks"]:
                if self.ytdlp_stop_event.is_set():
                    return
                if missing_track["link"] == "":
                    song_title = missing_track["track_title"]
                    cleaned_song_title = _general.string_cleaner(song_title).lower()
                    query_text = f'{missing_track["artist"]} - {missing_track["track_title"]}'
                    search_results = self.youtube_backoff.run(ytmusic.search, query=query_text, filter="songs", limit=20)
                    search_results = self._strict_filter(missing_track, search_results, STRICT_TOLERANCE_SECONDS)
                    song_match = _matcher.song_matcher(self.minimum_match_ratio, artist, cleaned_artist, song_title, cleaned_song_title, search_results)
                    if song_match:
                        missing_track["link"] = f'https://www.youtube.com/watch?v={song_match["videoId"]}'
                        missing_track["title_of_link"] = song_match["title"]
                        missing_track["link_source"] = "youtube"
                    elif self.fallback_to_top_result:
                        if search_results:
                            missing_track["link"] = f'https://www.youtube.com/watch?v={search_results[0]["videoId"]}'
                            missing_track["title_of_link"] = search_results[0]["title"]
                            missing_track["link_source"] = "youtube"
                    else:
                        song_title = missing_track["track_title"]
                        search_results = self._yt_search(query_text)
                        search_results = self._strict_filter(missing_track, search_results, STRICT_TOLERANCE_VIDEO_SECONDS)
                        song_match = _matcher.song_matcher_yt(self.minimum_match_ratio, query_text, search_results)
                        if song_match:
                            if self.secondary_search == "YTS":
                                missing_track["link"] = song_match["link"]
                                missing_track["title_of_link"] = song_match["title"]
                                missing_track["link_source"] = "youtube"
                            elif self.secondary_search == "YTDLP":
                                missing_track["link"] = song_match["webpage_url"]
                                missing_track["title_of_link"] = song_match["title"]
                                missing_track["link_source"] = "youtube"

            number_of_links = len([x["link"] for x in req_album["missing_tracks"] if x["link"] != ""])
            self.general_logger.warning(f'Found {number_of_links} of the missing {len(req_album["missing_tracks"])} tracks: {req_album["artist"]} - {req_album["album_name"]}')

        except (_backoff.BackoffExhausted, _backoff.BackoffStopped):
            raise
        except Exception as e:
            self.general_logger.error(f"Error in Secondary Search: {str(e)}")

    def _get_song_links(self, req_album, artist, cleaned_artist):
        try:
            ytmusic = YTMusic()
            self.general_logger.warning(f'Searching for individual Tracks: {req_album["artist"]} - {req_album["album_name"]}')
            for missing_track in req_album["missing_tracks"]:
                if self.ytdlp_stop_event.is_set():
                    return
                if missing_track["link"] == "":
                    song_title = missing_track["track_title"]
                    cleaned_song_title = _general.string_cleaner(song_title).lower()

                    query_text = f'{missing_track["artist"]} - {missing_track["track_title"]}'
                    search_results = self.youtube_backoff.run(ytmusic.search, query=query_text, filter="songs", limit=5)
                    search_results = self._strict_filter(missing_track, search_results, STRICT_TOLERANCE_SECONDS)
                    song_match = _matcher.song_matcher(self.minimum_match_ratio, artist, cleaned_artist, song_title, cleaned_song_title, search_results)
                    if song_match:
                        missing_track["link"] = f'https://www.youtube.com/watch?v={song_match["videoId"]}'
                        missing_track["title_of_link"] = song_match["title"]
                        missing_track["link_source"] = "youtube"

                    elif self.fallback_to_top_result:
                        if search_results:
                            missing_track["link"] = f'https://www.youtube.com/watch?v={search_results[0]["videoId"]}'
                            missing_track["title_of_link"] = search_results[0]["title"]
                            missing_track["link_source"] = "youtube"

        except (_backoff.BackoffExhausted, _backoff.BackoffStopped):
            raise
        except Exception as e:
            self.general_logger.error(f"Error in Song Search: {str(e)}")

    def _get_album_links(self, req_album, artist, album_name, cleaned_artist, cleaned_album, query_text):
        try:
            ytmusic = YTMusic()
            search_results = self.youtube_backoff.run(ytmusic.search, query=query_text, filter="albums", limit=10)

            self.general_logger.warning(f'Searching for Whole Album: {req_album["artist"]} - {req_album["album_name"]}')
            album_match = _matcher.album_matcher(self.minimum_match_ratio, artist, album_name, cleaned_artist, cleaned_album, search_results)
            if album_match:
                req_album["status"] = "Album Found"
                album_details = self.youtube_backoff.run(ytmusic.get_album, album_match["browseId"])

                for track in album_details["tracks"]:
                    if self.ytdlp_stop_event.is_set():
                        return
                    for missing_track in req_album["missing_tracks"]:
                        missing_track_title = _general.string_cleaner(missing_track["track_title"])
                        song_title = _general.string_cleaner(track["title"])
                        if not self._strict_ok(missing_track, track["title"], track.get("duration_seconds"), STRICT_TOLERANCE_SECONDS, _result_link(track)):
                            continue
                        if fuzz.ratio(song_title, missing_track_title) > 90:
                            missing_track["link"] = f'https://www.youtube.com/watch?v={track["videoId"]}'
                            missing_track["title_of_link"] = track["title"]
                            missing_track["link_source"] = "youtube"
                            break

            elif self.fallback_to_top_result:
                if search_results:
                    req_album["status"] = "Album Found"
                    album_details = self.youtube_backoff.run(ytmusic.get_album, search_results[0]["browseId"])

                    for track in album_details["tracks"]:
                        if self.ytdlp_stop_event.is_set():
                            return
                        for missing_track in req_album["missing_tracks"]:
                            missing_track_title = _general.string_cleaner(missing_track["track_title"])
                            song_title = _general.string_cleaner(track["title"])
                            if not self._strict_ok(missing_track, track["title"], track.get("duration_seconds"), STRICT_TOLERANCE_SECONDS, _result_link(track)):
                                continue
                            if fuzz.ratio(song_title, missing_track_title) > 90:
                                missing_track["link"] = f'https://www.youtube.com/watch?v={track["videoId"]}'
                                missing_track["title_of_link"] = track["title"]
                                missing_track["link_source"] = "youtube"
                                break
                else:
                    self.general_logger.warning(f'No search results for album: {req_album["artist"]} - {req_album["album_name"]}')

            else:
                self.general_logger.warning(f'No matching album for: {req_album["artist"]} - {req_album["album_name"]}')

        except (_backoff.BackoffExhausted, _backoff.BackoffStopped):
            raise
        except Exception as e:
            self.general_logger.error(f"Error in Album Search: {str(e)}")

    def _yt_search(self, query_text):
        try:
            if self.secondary_search == "YTDLP":
                ydl_opts = {
                    "default_search": "ytsearch10",
                    "quiet": True,
                }
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    search = self.youtube_backoff.run(ydl.extract_info, query_text, download=False)
                    search_results = search.get("entries", [])

            elif self.secondary_search == "YTS":
                search_results = self.youtube_backoff.run(lambda: youtubesearchpython.VideosSearch(query_text, limit=10).result()["result"])

            if self.ytdlp_stop_event.is_set():
                return
            else:
                return search_results

        except (_backoff.BackoffExhausted, _backoff.BackoffStopped):
            raise
        except Exception as e:
            self.general_logger.error(f"Error in YouTube Search: {str(e)}")

    def reset_lidarr(self):
        self.lidarr_stop_event.set()
        for future in self.lidarr_futures:
            if not future.done():
                future.cancel()
        self.lidarr_items = []

    def stop_ytdlp(self):
        try:
            self.ytdlp_stop_event.set()
            for future in self.ytdlp_futures:
                if not future.done():
                    future.cancel()
            for x in self.ytdlp_items[self.index :]:
                x["status"] = "Download Stopped"

        except Exception as e:
            self.general_logger.error(f"Error Stopping yt_dlp: {str(e)}")

        finally:
            self.ytdlp_status = "stopped"
            socketio.emit("ytdlp_update", {"status": self.ytdlp_status, "data": self.ytdlp_items, "percent_completion": self.percent_completion})

    def reset_ytdlp(self):
        try:
            self.ytdlp_stop_event.set()
            for future in self.ytdlp_futures:
                if not future.done():
                    future.cancel()
            self.ytdlp_items = []
            self.percent_completion = 0

        except Exception as e:
            self.general_logger.error(f"Error Stopping yt_dlp: {str(e)}")

        else:
            self.general_logger.warning("Reset Complete")

        finally:
            socketio.emit("ytdlp_update", {"status": self.ytdlp_status, "data": self.ytdlp_items, "percent_completion": self.percent_completion})

    def update_settings(self, data):
        try:
            if "lidarr_address" in data:
                self.lidarr_address = data["lidarr_address"]
            # A1: blank key field leaves the stored key unchanged; mask is ignored.
            if "lidarr_api_key" in data:
                api_key = data["lidarr_api_key"]
                if api_key and api_key != SECRET_MASK:
                    self.lidarr_api_key = api_key
            if "sleep_interval" in data:
                self.sleep_interval = float(data["sleep_interval"])
            if "minimum_match_ratio" in data:
                self.minimum_match_ratio = float(data["minimum_match_ratio"])
            if "sync_schedule" in data:
                self.sync_schedule = self.parse_sync_schedule(data["sync_schedule"])
            bandcamp_fallback_val = data.get("bandcamp_fallback", self.bandcamp_fallback)
            self.bandcamp_fallback = bandcamp_fallback_val is True or bandcamp_fallback_val == "true"
            strict_matching_val = data.get("strict_matching", self.strict_matching)
            self.strict_matching = strict_matching_val is True or strict_matching_val == "true"
            # AcoustID keys: blank (or the mask) keeps the stored key, like the Lidarr key (charter A1/F).
            for key in ("acoustid_app_key", "acoustid_user_key"):
                value = (data.get(key) or "").strip()
                if value and value != SECRET_MASK:
                    setattr(self, key, value)

        except Exception as e:
            self.general_logger.error(f"Failed to update settings: {str(e)}")

    def parse_sync_schedule(self, input_string):
        try:
            ret = []
            if input_string != "":
                raw_sync_schedule = [int(re.sub(r"\D", "", start_time.strip())) for start_time in input_string.split(",")]
                temp_sync_schedule = [0 if x < 0 or x > 23 else x for x in raw_sync_schedule]
                cleaned_sync_schedule = sorted(list(set(temp_sync_schedule)))
                ret = cleaned_sync_schedule

        except Exception as e:
            self.general_logger.error(f"Time not in correct format: {str(e)}")
            self.general_logger.error(f"Schedule Set to {ret}")

        finally:
            return ret

    def load_settings(self):
        data = {
            "lidarr_address": self.lidarr_address,
            "lidarr_api_key": SECRET_MASK if self.lidarr_api_key else "",
            "sleep_interval": self.sleep_interval,
            "sync_schedule": self.sync_schedule,
            "minimum_match_ratio": self.minimum_match_ratio,
            "bandcamp_fallback": self.bandcamp_fallback,
            "strict_matching": self.strict_matching,
            "acoustid_app_key": SECRET_MASK if self.acoustid_app_key else "",
            "acoustid_user_key": SECRET_MASK if self.acoustid_user_key else "",
            "cookies_uploaded": self.cookies_path is not None,
        }
        socketio.emit("settings_loaded", data, to=request.sid)

    def upload_cookies(self, file_bytes: bytes) -> str:
        """E: validate and atomically write a YouTube cookies file.

        Returns a success or error message.
        """
        MAX_SIZE = 1 * 1024 * 1024  # 1 MB
        if not file_bytes:
            return "Error: empty file"
        if len(file_bytes) > MAX_SIZE:
            return "Error: file exceeds 1 MB limit"

        try:
            text = file_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            return "Error: file is not valid UTF-8"

        lines = text.strip().splitlines()
        # Exact Netscape cookie header
        if not lines or lines[0] not in ("# Netscape HTTP Cookie File", "# HTTP Cookie File"):
            return "Error: missing Netscape cookie header"

        # Count cookie lines: exactly 7 tab-separated fields
        # #HttpOnly_ lines are real cookies in yt-dlp's format; skip in count but preserve in file
        cookie_count = 0
        for line in lines:
            if not line.strip():
                continue
            if line.startswith("#"):
                continue  # comment or #HttpOnly_ line, preserve but don't count
            fields = line.split("\t")
            if len(fields) != 7:
                return "Error: malformed cookie line (expected exactly 7 tab-separated fields)"
            cookie_count += 1

        if cookie_count == 0:
            return "Error: no cookies found in file"

        # Atomic write with restrictive permissions
        target = os.path.join(self.config_folder, "cookies.txt")
        tmp_fd, tmp_path = tempfile.mkstemp(dir=self.config_folder, suffix=".tmp")
        try:
            with os.fdopen(tmp_fd, "w") as tmp_file:
                tmp_file.write(text)
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
        except Exception as e:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            return f"Error writing cookies file: {e}"

        self.cookies_path = target
        self.general_logger.warning(f"Cookies file uploaded ({cookie_count} cookies)")
        return f"Success: {cookie_count} cookies saved"

    def delete_cookies(self) -> str:
        """E: Delete the YouTube cookies file."""
        if not self.cookies_path or not os.path.exists(self.cookies_path):
            return "Error: no cookies file to delete"
        try:
            os.unlink(self.cookies_path)
        except Exception as e:
            return f"Error deleting cookies file: {e}"
        self.cookies_path = None
        self.general_logger.warning("Cookies file deleted")
        return "Success: cookies file deleted"


app = Flask(__name__)
app.secret_key = secrets.token_hex(32)
socketio = SocketIO(app, max_http_buffer_size=2_000_000)
data_handler = DataHandler()


@app.route("/")
def home():
    return render_template("base.html")


@socketio.on("lidarr_get_wanted")
def lidarr():
    thread = threading.Thread(target=data_handler.get_wanted_albums_from_lidarr, name="Lidarr_Thread")
    thread.daemon = True
    thread.start()


@socketio.on("stop_lidarr")
def stop_lidarr():
    data_handler.lidarr_stop_event.set()


@socketio.on("reset_lidarr")
def reset_lidarr():
    data_handler.reset_lidarr()


@socketio.on("stop_ytdlp")
def stop_ytdlp():
    data_handler.stop_ytdlp()


@socketio.on("reset_ytdlp")
def reset_ytdlp():
    data_handler.reset_ytdlp()


@socketio.on("add_to_download_list")
def add_to_download_list(data):
    data_handler.add_items_to_download(data)


@socketio.on("connect")
def connection():
    data_handler.connect()


@socketio.on("disconnect")
def disconnect():
    data_handler.disconnect()


@socketio.on("load_settings")
def load_settings():
    data_handler.load_settings()


@socketio.on("update_settings")
def update_settings(data):
    data_handler.update_settings(data)
    data_handler.save_config_to_file()


@socketio.on("upload_cookies")
def upload_cookies(data):
    """E: YouTube cookies file upload over Socket.IO (not HTTP route).

    Receives the file contents as a base64-encoded string in data["contents"].
    """
    try:
        file_bytes = base64.b64decode(data["contents"])
    except Exception as e:
        socketio.emit("cookies_upload_result", {"status": "error", "message": f"Error decoding file: {e}"}, to=request.sid)
        return
    result = data_handler.upload_cookies(file_bytes)
    status = "ok" if result.startswith("Success") else "error"
    socketio.emit("cookies_upload_result", {"status": status, "message": result, "present": data_handler.cookies_path is not None}, to=request.sid)


@socketio.on("delete_cookies")
def delete_cookies():
    """E: Delete the YouTube cookies file."""
    result = data_handler.delete_cookies()
    status = "ok" if result.startswith("Success") else "error"
    socketio.emit("cookies_upload_result", {"status": status, "message": result, "present": data_handler.cookies_path is not None}, to=request.sid)


if __name__ == "__main__":
    socketio.run(app, host="0.0.0.0", port=5000)
