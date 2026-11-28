import subprocess
import threading
import time
from datetime import datetime
from enum import Enum, auto
from pathlib import Path
from queue import Empty, Queue

from plugins import Plugin
from podcast_feeds import (
    PodcastStore,
    parse_time,
    save_plugin_config,
    validate_feed,
)


class Command(Enum):
    PAUSE = auto()
    RESUME = auto()
    SET_VOLUME = auto()
    SKIP = auto()
    STOP = auto()


class AudioPlayerPlugin(Plugin):
    name = "audio_player"
    title = "Player"
    icon = "🔊"
    order = 0

    def __init__(self, controller, config: dict):
        super().__init__(controller, config)

        self.rate: int = int(config.get("playback_rate", 16000))
        self.volume: int = max(0, min(100, int(config.get("volume", 60))))
        self.output_mode: str = (
            "device" if config.get("output_mode", "camera") == "device" else "camera"
        )

        self.max_audio_minutes: int = int(config.get("max_audio_minutes", 40))
        self.playlist_horizon_hours: float = float(
            config.get("playlist_horizon_hours", 3.5)
        )
        self.podcast_keep_per_feed: int = int(config.get("podcast_keep_per_feed", 10))
        self.feed_interval: int = int(config.get("feed_interval", 60))
        self.max_items_per_feed: int = int(config.get("max_items_per_feed", 5))
        self.max_age_days: int = int(config.get("max_age_days", 14))

        sched = config.get("schedule") or {}
        auto_stop = config.get("auto_stop") or {}
        self.auto_stop_enabled: bool = bool(auto_stop.get("enabled", True))
        self.stop_time = parse_time(
            auto_stop.get("time") or sched.get("stop_time", "23:00")
        )

        auto_start = config.get("auto_start") or {}
        self.auto_start_enabled: bool = bool(auto_start.get("enabled", False))
        self.auto_start_time: str = str(auto_start.get("time", "08:00"))
        self._auto_triggered_today = False

        raw_feeds = config.get("feeds") or {}
        self.feeds: dict[str, dict] = {
            name: {"url": info["url"], "enabled": bool(info.get("enabled", True))}
            for name, info in raw_feeds.items()
            if isinstance(info, dict) and info.get("url")
        }

        base_cache = Path(__file__).resolve().parent.parent / "cache"
        self._cache_dir = base_cache / "player_media" / "a"
        self._meta_dir = base_cache / "meta" / "player_pc"
        self._podcast_store = PodcastStore(self._cache_dir, self._meta_dir, self.log)
        pc_count = self._podcast_store.load_meta_cache()
        if pc_count:
            self.log.info("restored player meta cache: %d feeds", pc_count)

        self.cmd_queue: Queue = Queue()
        self._lock = threading.Lock()
        self._abort_event = threading.Event()
        self._resume_event = threading.Event()
        self._resume_event.set()
        self._file_done_event = threading.Event()
        self._feed_stop_event = threading.Event()

        self._thread: threading.Thread | None = None
        self._pc_feed_thread: threading.Thread | None = None
        self._sha_backfill_thread: threading.Thread | None = None
        self._scheduler_thread: threading.Thread | None = None
        self._pc_refresh_count = 0

        self.playlist: list[dict] = []
        self.current_index: int = -1
        self.current_item_id: str = ""
        self.paused: bool = False
        self.playing: bool = False
        self.streaming: bool = False
        self._skip_requested: bool = False
        self._stop_requested: bool = False
        self._play_start: float = 0.0
        self._paused_at: float = 0.0
        self._paused_accum: float = 0.0
        self._media_duration_local: int = 0

    def _past_stop_time(self) -> bool:
        if not self.auto_stop_enabled:
            return False
        now = datetime.now().time()
        if self.stop_time.hour < 6:
            if now.hour < 6:
                return now >= self.stop_time
            return True
        if now.hour < 6:
            return False
        return now >= self.stop_time

    def _save_config(self):
        with self._lock:
            data = {
                "playback_rate": self.rate,
                "volume": self.volume,
                "output_mode": self.output_mode,
                "max_audio_minutes": self.max_audio_minutes,
                "playlist_horizon_hours": self.playlist_horizon_hours,
                "podcast_keep_per_feed": self.podcast_keep_per_feed,
                "feed_interval": self.feed_interval,
                "max_items_per_feed": self.max_items_per_feed,
                "max_age_days": self.max_age_days,
                "schedule": {
                    "stop_time": self.stop_time.strftime("%H:%M"),
                },
                "auto_stop": {
                    "enabled": self.auto_stop_enabled,
                    "time": self.stop_time.strftime("%H:%M"),
                },
                "auto_start": {
                    "enabled": self.auto_start_enabled,
                    "time": self.auto_start_time,
                },
                "feeds": {
                    name: {"url": info["url"], "enabled": info.get("enabled", True)}
                    for name, info in self.feeds.items()
                },
            }
        save_plugin_config("audio_player", data, logger=self.log)

    def _build_preview_playlist(self) -> list[dict]:
        with self._lock:
            feeds = {k: dict(v) for k, v in self.feeds.items()}
            max_min = self.max_audio_minutes
            horizon = self.playlist_horizon_hours
        return self._podcast_store.build_audio_pool(feeds, max_min, horizon)

    def _replan_locked(self) -> bool:
        feeds = {k: dict(v) for k, v in self.feeds.items()}
        planned = self._podcast_store.build_audio_pool(
            feeds, self.max_audio_minutes, self.playlist_horizon_hours
        )
        self.playlist = planned
        self.current_index = 0 if planned else -1
        self.log.info("player replan → %d items", len(planned))
        return bool(planned)

    def _refresh_single_feed(self, feed_name: str, feed_url: str) -> None:
        with self._lock:
            keep = self.podcast_keep_per_feed
            max_min = self.max_audio_minutes
            max_age = self.max_age_days
            max_items = self.max_items_per_feed
        try:
            self._podcast_store.refresh_feed(
                feed_name, feed_url, keep, max_min, max_age, max_items
            )
        except Exception as e:
            self.log.warning("podcast feed: failed %s: %s", feed_name, e)

    def _pc_feed_loop(self):
        first_pass = True
        while not self._feed_stop_event.is_set():
            with self._lock:
                feed_list = list(self.feeds.items())
                interval = self.feed_interval
            for feed_name, info in feed_list:
                if self._feed_stop_event.is_set():
                    return
                if not info.get("enabled", True):
                    continue
                self._refresh_single_feed(feed_name, info["url"])
                delay = 0.5 if first_pass else interval
                self._feed_stop_event.wait(delay)
            self._pc_refresh_count += 1
            if self._pc_refresh_count % 5 == 0:
                self._podcast_store.cleanup_cache(self.max_age_days)
            first_pass = False

    def _backfill_sha_loop(self):
        self._podcast_store.backfill_fingerprints(self._feed_stop_event)

    def _process_commands(self):
        while True:
            try:
                cmd, arg = self.cmd_queue.get_nowait()
            except Empty:
                return

            if cmd == Command.PAUSE:
                if not self.paused:
                    self.paused = True
                    self._paused_at = time.time()
                    self._resume_event.clear()
                    self._emit_state()

            elif cmd == Command.RESUME:
                if self.paused:
                    if self._paused_at > 0:
                        self._paused_accum += max(0.0, time.time() - self._paused_at)
                        self._paused_at = 0.0
                    self.paused = False
                    self._resume_event.set()
                    self._emit_state()

            elif cmd == Command.SET_VOLUME:
                self.volume = max(0, min(100, int(arg)))
                self._emit_state()

            elif cmd == Command.SKIP:
                self._skip_requested = True
                if self.paused:
                    self.paused = False
                    self._paused_at = 0.0
                self._abort_event.set()
                self._file_done_event.set()
                self._resume_event.set()

            elif cmd == Command.STOP:
                self._stop_requested = True
                self.playing = False
                self.paused = False
                self._abort_event.set()
                self._file_done_event.set()
                self._resume_event.set()

    def _camera_tick(self):
        self._process_commands()
        if self.paused and self.playing:
            self._wait_while_paused()

    def _emit_state(self):
        if self.controller:
            self.controller.emit("audio_player:state_changed", state=self.get_state())

    def get_state(self) -> dict:
        if self.paused:
            state = "paused"
        elif self.streaming:
            state = "playing"
        elif self.playing:
            state = "preparing"
        else:
            state = "idle"

        if state == "idle":
            playlist = self._build_preview_playlist()
            curr_idx = -1
            current = None
            elapsed = 0.0
            media_dur = 0
        else:
            with self._lock:
                playlist = [dict(x) for x in self.playlist]
                curr_idx = self.current_index
                current = dict(playlist[curr_idx]) if 0 <= curr_idx < len(playlist) else None
                media_dur = self._media_duration_local
                if self._play_start > 0:
                    ref = self._paused_at if self.paused and self._paused_at > 0 else time.time()
                    elapsed = max(0.0, ref - self._play_start - self._paused_accum)
                else:
                    elapsed = 0.0

        with self._lock:
            feeds_snapshot = {
                name: {
                    "url": info.get("url", ""),
                    "enabled": info.get("enabled", True),
                }
                for name, info in self.feeds.items()
            }

        return {
            "state": state,
            "status": state,
            "playing": self.playing,
            "paused": self.paused,
            "streaming": self.streaming,
            "playlist": playlist,
            "current_index": curr_idx,
            "current": current,
            "queue_count": len(playlist),
            "media_position": elapsed,
            "media_duration": media_dur,
            "volume": self.volume,
            "output_mode": self.output_mode,
            "feeds": feeds_snapshot,
            "past_stop_time": self._past_stop_time(),
            "stop_time": self.stop_time.strftime("%H:%M"),
            "auto_stop": {
                "enabled": self.auto_stop_enabled,
                "time": self.stop_time.strftime("%H:%M"),
            },
            "auto_start": {
                "enabled": self.auto_start_enabled,
                "time": self.auto_start_time,
            },
            "params": {
                "max_audio_minutes": self.max_audio_minutes,
                "playlist_horizon_hours": self.playlist_horizon_hours,
                "max_age_days": self.max_age_days,
            },
        }

    def _wait_while_paused(self):
        while self.playing and self.paused and not self._stop_requested:
            self._process_commands()
            if not self.paused or not self.playing:
                break
            self._resume_event.wait(timeout=0.5)

    def _play_loop(self):
        try:
            self.playing = True
            self._stop_requested = False
            consecutive_failures = 0

            while self.playing and not self._stop_requested:
                self._process_commands()
                if self.paused:
                    self._wait_while_paused()
                if not self.playing or self._stop_requested:
                    break
                if self._past_stop_time():
                    self.log.info("past stop time, stopping")
                    self.playing = False
                    break

                with self._lock:
                    if self.current_index < 0 or self.current_index >= len(self.playlist):
                        if not self._replan_locked():
                            self.log.warning("player playlist empty, stopping")
                            self.playing = False
                            break
                    item = dict(self.playlist[self.current_index])

                ck = item.get("_cache_key", "")
                path = self._podcast_store.cache_path(ck)
                if not path.exists():
                    self.log.warning("missing cached audio for %s, skipping", item.get("title"))
                    consecutive_failures += 1
                    with self._lock:
                        self.current_index += 1
                    if consecutive_failures >= max(1, len(self.playlist)):
                        self.playing = False
                        break
                    continue

                self._abort_event.clear()
                self._file_done_event.clear()
                self._skip_requested = False

                with self._lock:
                    self.current_item_id = item.get("id", "")
                    self._play_start = time.time()
                    self._paused_at = 0.0
                    self._paused_accum = 0.0
                    self._media_duration_local = int(item.get("duration") or 0)
                self.streaming = True
                self._emit_state()

                gain_db = float(item.get("gain_db") or 0.0)
                self.log.info(
                    "playing [%d/%d] %s (%s, dur=%ds, gain=%.1fdB)",
                    self.current_index + 1,
                    len(self.playlist),
                    item.get("title"),
                    self.output_mode,
                    self._media_duration_local,
                    gain_db,
                )

                ok = False
                try:
                    if self.output_mode == "device":
                        while (
                            self.playing
                            and not self._stop_requested
                            and not self._file_done_event.is_set()
                            and not self._abort_event.is_set()
                        ):
                            self._process_commands()
                            if self.paused:
                                self._wait_while_paused()
                            if self._past_stop_time():
                                self.playing = False
                                self._abort_event.set()
                                break
                            self._file_done_event.wait(timeout=0.2)
                        ok = True
                    else:
                        camera = self.controller.camera
                        ok = camera.play_pcm_file(
                            str(path),
                            rate=self.rate,
                            volume=self.volume,
                            gain_db=gain_db,
                            abort_event=self._abort_event,
                            tick_callback=self._camera_tick,
                            volume_getter=lambda: self.volume,
                        )
                        if not ok and not self._skip_requested and not self._stop_requested:
                            ok = False
                        else:
                            ok = True
                except Exception as e:
                    self.log.warning("playback error for %s: %s", item.get("title"), e)
                    ok = False
                finally:
                    self.streaming = False

                self._process_commands()
                if not self.playing or self._stop_requested:
                    break

                if ok:
                    consecutive_failures = 0
                else:
                    consecutive_failures += 1
                    if consecutive_failures >= max(3, len(self.playlist)):
                        self.log.error("too many consecutive playback errors, stopping")
                        self.playing = False
                        break
                    time.sleep(1.5)

                with self._lock:
                    self.current_index += 1
                    self.current_item_id = ""
                self._skip_requested = False
                time.sleep(0.15)
        except Exception:
            self.log.exception("play loop crashed")
        finally:
            self.playing = False
            self.paused = False
            self.streaming = False
            self._skip_requested = False
            self._stop_requested = False
            with self._lock:
                self.current_index = -1
                self.current_item_id = ""
                self.playlist = []
                self._play_start = 0.0
                self._paused_at = 0.0
                self._paused_accum = 0.0
                self._media_duration_local = 0
            self._emit_state()

    def _scheduler_loop(self):
        last_date = datetime.now().date()
        while self.running:
            now = datetime.now()
            if now.date() != last_date:
                self._auto_triggered_today = False
                last_date = now.date()
            if (
                self.auto_start_enabled
                and not self._auto_triggered_today
                and now.strftime("%H:%M") == self.auto_start_time
            ):
                self._auto_triggered_today = True
                if not self.playing and not self._past_stop_time():
                    self.log.info("auto-start at %s", self.auto_start_time)
                    self.start_playback()
            time.sleep(30)

    def start(self):
        super().start()
        self._feed_stop_event.clear()
        self._podcast_store.cleanup_stale_parts()
        self._pc_feed_thread = threading.Thread(target=self._pc_feed_loop, daemon=True)
        self._pc_feed_thread.start()
        self._sha_backfill_thread = threading.Thread(
            target=self._backfill_sha_loop, daemon=True
        )
        self._sha_backfill_thread.start()
        self._scheduler_thread = threading.Thread(
            target=self._scheduler_loop, daemon=True
        )
        self._scheduler_thread.start()
        self.log.info("ready (podcast feeds)")

    def stop(self):
        self._feed_stop_event.set()
        self.stop_playback()
        if self._thread:
            self._thread.join(timeout=5)
        if self._pc_feed_thread:
            self._pc_feed_thread.join(timeout=5)
        if self._sha_backfill_thread:
            self._sha_backfill_thread.join(timeout=5)
        super().stop()
        self.log.info("stopped")

    def start_playback(self) -> str | None:
        if self._past_stop_time():
            return "past stop time"
        if self._thread and self._thread.is_alive():
            self.stop_playback()
            self._thread.join(timeout=3)
            self._thread = None
        while not self.cmd_queue.empty():
            try:
                self.cmd_queue.get_nowait()
            except Empty:
                break
        with self._lock:
            if not self._replan_locked():
                return "playlist empty, waiting for podcasts to download"
        self._abort_event.clear()
        self._resume_event.set()
        self._file_done_event.clear()
        self._skip_requested = False
        self._stop_requested = False
        self.paused = False
        self.streaming = False
        self._thread = threading.Thread(target=self._play_loop, daemon=True)
        self._thread.start()
        self._podcast_store.cleanup_cache(self.max_age_days)
        return None

    def stop_playback(self):
        self._stop_requested = True
        self.playing = False
        self.streaming = False
        self._abort_event.set()
        self._file_done_event.set()
        self._resume_event.set()
        self.cmd_queue.put((Command.STOP, None))

    def skip_track(self) -> str | None:
        if not self.playing:
            return "not playing"
        if self._past_stop_time():
            self.stop_playback()
            return None
        self.cmd_queue.put((Command.SKIP, None))
        return None

    def pause(self):
        self.cmd_queue.put((Command.PAUSE, None))

    def resume(self):
        self.cmd_queue.put((Command.RESUME, None))
        self._resume_event.set()

    def set_volume(self, volume: int):
        self.cmd_queue.put((Command.SET_VOLUME, volume))

    def register_routes(self, app):
        from fastapi import Request

        @self.router.get("/status")
        async def status():
            return self.get_state()

        @self.router.post("/play")
        async def play_route():
            err = self.start_playback()
            if err:
                return {"ok": False, "error": err}
            return {"ok": True}

        @self.router.post("/stop")
        async def stop_route():
            self.stop_playback()
            return {"ok": True}

        @self.router.post("/skip")
        async def skip_route():
            err = self.skip_track()
            if err:
                return {"ok": False, "error": err}
            return {"ok": True}

        @self.router.post("/pause")
        async def pause_route():
            if not self.playing:
                return {"ok": False, "error": "not playing"}
            if self.paused:
                self.resume()
            else:
                self.pause()
            return {"ok": True}

        @self.router.post("/volume")
        async def volume_route(request: Request):
            data = await request.json()
            self.set_volume(data.get("volume", self.volume))
            self._save_config()
            return {"ok": True}

        @self.router.post("/stop_time")
        async def stop_time_route(request: Request):
            data = await request.json()
            time_str = data.get("time", "")
            if time_str:
                self.stop_time = parse_time(time_str)
                self._save_config()
                if self._past_stop_time() and self.playing:
                    self.stop_playback()
            return {"ok": True}

        @self.router.post("/output_mode")
        async def output_mode_route(request: Request):
            data = await request.json()
            mode = str(data.get("mode", "")).lower()
            if mode not in ("camera", "device"):
                return {"ok": False, "error": "invalid mode"}
            if self.playing:
                return {"ok": False, "error": "stop playback first"}
            self.output_mode = mode
            self._save_config()
            self.log.info("output_mode → %s", mode)
            return {"ok": True, "mode": self.output_mode}

        @self.router.get("/cached_media/{key}")
        async def serve_cached_media(key: str):
            from fastapi.responses import FileResponse, Response

            if not key or "/" in key or "\\" in key or ".." in key:
                return Response(status_code=404)
            path = self._podcast_store.cache_path(key)
            if not path.exists():
                return Response(status_code=404)
            return FileResponse(str(path), media_type="audio/mpeg")

        @self.router.get("/audio_proxy")
        async def audio_proxy(key: str, gain_db: float = 0.0):
            from fastapi.responses import Response, StreamingResponse

            if not key or "/" in key or "\\" in key or ".." in key:
                return Response(status_code=404)
            path = self._podcast_store.cache_path(key)
            if not path.exists():
                return Response(status_code=404)

            gain_db = max(-15.0, min(15.0, float(gain_db)))
            proc = subprocess.Popen(
                [
                    "ffmpeg",
                    "-fflags", "+nobuffer",
                    "-i", str(path),
                    "-af", f"volume={gain_db}dB",
                    "-f", "mp3", "-",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )

            def _proxy():
                try:
                    while True:
                        chunk = proc.stdout.read(4096)
                        if not chunk:
                            break
                        yield chunk
                finally:
                    try:
                        if proc.stdout:
                            proc.stdout.close()
                    except Exception:
                        pass
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait()

            return StreamingResponse(_proxy(), media_type="audio/mpeg")

        @self.router.post("/file_done")
        async def file_done(request: Request):
            item_id = ""
            try:
                data = await request.json()
                item_id = data.get("item_id", "")
            except Exception:
                pass
            if item_id and self.current_item_id and item_id != self.current_item_id:
                return {"ok": True, "ignored": True}
            self._file_done_event.set()
            return {"ok": True}

        @self.router.post("/restart_camera")
        async def restart_camera():
            import asyncio

            self.stop_playback()
            camera = self.controller.camera
            try:
                loop = asyncio.get_running_loop()
                await asyncio.wait_for(
                    loop.run_in_executor(None, camera.reboot), timeout=15
                )
            except asyncio.TimeoutError:
                return {"ok": False, "error": "reboot timed out"}
            except Exception as e:
                return {"ok": False, "error": str(e)}
            return {"ok": True}

        @self.router.post("/auto_start")
        async def auto_start_route(request: Request):
            data = await request.json()
            if "enabled" in data:
                self.auto_start_enabled = bool(data["enabled"])
            if "time" in data and data["time"]:
                self.auto_start_time = str(data["time"])
            self._save_config()
            return {
                "ok": True,
                "enabled": self.auto_start_enabled,
                "time": self.auto_start_time,
            }

        @self.router.post("/auto_stop")
        async def auto_stop_route(request: Request):
            data = await request.json()
            if "enabled" in data:
                self.auto_stop_enabled = bool(data["enabled"])
            if "time" in data and data["time"]:
                self.stop_time = parse_time(str(data["time"]))
            self._save_config()
            if self._past_stop_time() and self.playing:
                self.stop_playback()
            return {
                "ok": True,
                "enabled": self.auto_stop_enabled,
                "time": self.stop_time.strftime("%H:%M"),
            }

        @self.router.post("/settings")
        async def settings_route(request: Request):
            data = await request.json()
            with self._lock:
                if "max_audio_minutes" in data:
                    self.max_audio_minutes = max(1, min(180, int(data["max_audio_minutes"])))
                if "playlist_horizon_hours" in data:
                    self.playlist_horizon_hours = max(0.5, min(24.0, float(data["playlist_horizon_hours"])))
                if "max_age_days" in data:
                    self.max_age_days = max(1, min(90, int(data["max_age_days"])))
            self._save_config()
            return {
                "ok": True,
                "params": {
                    "max_audio_minutes": self.max_audio_minutes,
                    "playlist_horizon_hours": self.playlist_horizon_hours,
                    "max_age_days": self.max_age_days,
                },
            }

        @self.router.post("/toggle_feed")
        async def toggle_feed(request: Request):
            data = await request.json()
            feed_name = data.get("feed_name", "")
            enabled = bool(data.get("enabled", True))
            refresh_url = ""
            with self._lock:
                if feed_name in self.feeds:
                    self.feeds[feed_name]["enabled"] = enabled
                    if enabled and not self._podcast_store.pc_cache.get(feed_name):
                        refresh_url = self.feeds[feed_name].get("url", "")
            self._save_config()
            if refresh_url:
                threading.Thread(
                    target=self._refresh_single_feed,
                    args=(feed_name, refresh_url),
                    daemon=True,
                ).start()
            return {"ok": True}

        @self.router.post("/add_feed")
        async def add_feed(request: Request):
            import asyncio

            data = await request.json()
            url = (data.get("url") or "").strip()
            if not url:
                return {"ok": False, "error": "Enter a feed URL"}
            with self._lock:
                for name, info in self.feeds.items():
                    if info.get("url") == url:
                        return {"ok": False, "error": f'Feed already exists: "{name}"'}
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(None, validate_feed, url)
            if not result.get("ok"):
                return {"ok": False, "error": result.get("error", "Invalid feed")}
            feed_title = result["title"]
            with self._lock:
                if feed_title in self.feeds:
                    return {
                        "ok": False,
                        "error": f'Feed "{feed_title}" already exists',
                    }
                self.feeds[feed_title] = {"url": url, "enabled": True}
            self._podcast_store.init_feed(feed_title)
            self._save_config()
            threading.Thread(
                target=self._refresh_single_feed,
                args=(feed_title, url),
                daemon=True,
            ).start()
            return {"ok": True, "feed_name": feed_title}

        app.include_router(self.router)

    def ui_section(self) -> str:
        return """
        <div class="plugin-section" id="plugin-audio_player">
          <div class="yt-status-line" style="display:flex; justify-content:space-between; align-items:center; gap:8px">
            <span id="ap-status" style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap; flex:1">Idle</span>
            <span class="camera-status" id="ap-camera-status" style="flex-shrink:0">&#x25CF; Connected</span>
          </div>
          <div id="ap-errmsg" style="display:none; padding:8px 12px; background:#2a1515; border:1px solid #ff4444; border-radius:8px; font-size:13px; color:#ff8888; margin-bottom:12px"></div>

          <div class="volume-row">
            <span class="vol-label">Volume</span>
            <input type="range" class="vol-slider" id="ap-volume-slider" min="0" max="100"
                   oninput="apSetVolume(this.value)">
            <span class="vol-value" id="ap-volume-display">60</span>
          </div>

          <div class="auto-stop-row">
            <span class="auto-stop-label">Output</span>
            <div class="series-pills" id="ap-output-mode" style="margin:0">
              <button class="series-pill" data-mode="camera" onclick="apSetOutputMode('camera')">Camera</button>
              <button class="series-pill" data-mode="device" onclick="apSetOutputMode('device')">Device</button>
            </div>
          </div>

          <audio id="ap-audio" style="display:none"></audio>

          <div class="auto-stop-row">
            <span class="auto-stop-label">Auto-start</span>
            <span class="auto-stop-value" id="ap-auto-start-display" onclick="apEditAutoStart()">--:--</span>
            <input type="time" id="ap-auto-start-input" style="display:none" onchange="apSaveAutoStart()">
            <label class="switch">
              <input type="checkbox" id="ap-auto-start-toggle" onchange="apSetAutoStartToggle()">
              <span class="track"><span class="thumb"></span></span>
            </label>
          </div>

          <div class="auto-stop-row">
            <span class="auto-stop-label">Auto-stop</span>
            <span class="auto-stop-value" id="ap-auto-stop-display" onclick="apEditAutoStop()">--:--</span>
            <input type="time" id="ap-auto-stop-input" style="display:none" onchange="apSaveAutoStop()">
            <label class="switch">
              <input type="checkbox" id="ap-auto-stop-toggle" onchange="apSetAutoStopToggle()" checked>
              <span class="track"><span class="thumb"></span></span>
            </label>
          </div>

          <details class="collapsible" id="ap-settings-section">
            <summary>Settings</summary>
            <div style="display:flex;flex-direction:column;gap:10px;padding:4px 0 8px">
              <div class="auto-stop-row" style="margin:0">
                <span class="auto-stop-label">Max audio (min)</span>
                <input type="number" id="ap-param-max-audio" min="1" max="180" step="1"
                  style="width:72px;background:var(--card-hover);border:1px solid #333;border-radius:8px;color:var(--accent);font-size:18px;font-weight:500;padding:6px 8px;text-align:right"
                  onchange="apSaveSettings()">
              </div>
              <div class="auto-stop-row" style="margin:0">
                <span class="auto-stop-label">Horizon (hours)</span>
                <input type="number" id="ap-param-horizon" min="0.5" max="24" step="0.5"
                  style="width:72px;background:var(--card-hover);border:1px solid #333;border-radius:8px;color:var(--accent);font-size:18px;font-weight:500;padding:6px 8px;text-align:right"
                  onchange="apSaveSettings()">
              </div>
              <div class="auto-stop-row" style="margin:0">
                <span class="auto-stop-label">Max age (days)</span>
                <input type="number" id="ap-param-max-age" min="1" max="90" step="1"
                  style="width:72px;background:var(--card-hover);border:1px solid #333;border-radius:8px;color:var(--accent);font-size:18px;font-weight:500;padding:6px 8px;text-align:right"
                  onchange="apSaveSettings()">
              </div>
              <div class="auto-stop-row" style="margin:0">
                <span class="auto-stop-label">Camera</span>
                <button class="restart-btn" onclick="apRestartCamera()"
                  style="margin:0; padding:6px 14px; font-size:13px">&#x21BB; Restart Camera</button>
              </div>
            </div>
          </details>

          <details class="collapsible" id="ap-feeds-section">
            <summary>Podcasts</summary>
            <div class="series-pills" id="ap-feed-pills"></div>
            <div class="yt-add-channel-row">
              <input type="text" id="ap-add-feed-input" placeholder="https://example.com/feed.xml" maxlength="500" onkeydown="if(event.key==='Enter')apAddFeed()">
              <button onclick="apAddFeed()">+ Add</button>
            </div>
          </details>

          <div class="transport" id="ap-controls" style="gap:12px">
            <button class="transport-btn transport-play" onclick="apPlay()" id="ap-play-btn">&#x25B6;</button>
            <button class="transport-btn" onclick="apPauseToggle()" id="ap-pause-btn" style="display:none">&#x23F8;</button>
            <button class="transport-btn transport-play stop-btn" onclick="apStop()" id="ap-stop-btn" style="display:none">&#x23F9;</button>
            <button class="transport-btn" onclick="apSkip()" id="ap-skip-btn" style="display:none">&#x23ED;</button>
          </div>

          <div class="series-picker" id="ap-queue-section" style="display:none">
            <div class="series-label" style="display:flex; justify-content:space-between; align-items:center">
              <span>Playlist</span>
              <span id="ap-queue-count" style="font-size:12px; color:var(--text-dim)">0</span>
            </div>
            <div id="ap-queue-list" style="max-height:360px; overflow-y:auto; margin-top:8px"></div>
          </div>
        </div>
        """

    def ui_js(self) -> str:
        return """
        let apState = {};

        function apShowError(msg) {
          const el = document.getElementById('ap-errmsg');
          el.textContent = msg;
          el.style.display = '';
          setTimeout(function(){ el.style.display = 'none'; }, 10000);
        }
        function apHideError() {
          document.getElementById('ap-errmsg').style.display = 'none';
        }
        async function apFetch(url, body) {
          try {
            const opts = { method: 'POST' };
            if (body) { opts.body = JSON.stringify(body); opts.headers = { 'Content-Type': 'application/json' }; }
            const ctrl = new AbortController();
            var t = setTimeout(function() { ctrl.abort(); }, 60000);
            opts.signal = ctrl.signal;
            const r = await fetch(url, opts);
            clearTimeout(t);
            return await r.json();
          } catch(e) { console.error(e); return null; }
        }
        function apEsc(s) { return (''+s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }
        function apFormatDate(ts) {
          if (!ts) return '';
          var d = new Date(ts * 1000);
          var m = d.getMonth() + 1, day = d.getDate();
          return (m < 10 ? '0' : '') + m + '/' + (day < 10 ? '0' : '') + day;
        }
        function apFmtDur(sec) {
          sec = Math.floor(sec || 0);
          var m = Math.floor(sec / 60), s = sec % 60;
          return m + ':' + (s < 10 ? '0' : '') + s;
        }
        function apApplyScroll(row, text) {
          if (!row) return;
          var el = row.querySelector('.yt-qi-title');
          if (!el) return;
          requestAnimationFrame(function() {
            var titleEl = row.querySelector('.yt-qi-title');
            if (!titleEl) return;
            if (titleEl.querySelector('.scroll-wrap')) return;
            if (titleEl.scrollWidth <= titleEl.clientWidth) return;
            var e2 = apEsc(text);
            titleEl.innerHTML = '<span class="scroll-wrap" style="--dur:' + Math.max(6, text.length / 6) + 's"><span>' + e2 + '&nbsp;&nbsp;&nbsp;</span><span aria-hidden="true">' + e2 + '&nbsp;&nbsp;&nbsp;</span></span>';
          });
        }

        async function apPlay() {
          apHideError();
          const r = await apFetch('/api/audio_player/play');
          if (!r || !r.ok) apShowError(r ? r.error : 'Play failed');
        }
        async function apStop() {
          await apFetch('/api/audio_player/stop');
        }
        async function apPauseToggle() {
          const r = await apFetch('/api/audio_player/pause');
          if (r && !r.ok && r.error) apShowError(r.error);
        }
        async function apSkip() {
          const r = await apFetch('/api/audio_player/skip');
          if (r && !r.ok && r.error) apShowError(r.error);
        }
        async function apSetVolume(val) {
          document.getElementById('ap-volume-display').textContent = val;
          await apFetch('/api/audio_player/volume', { volume: parseInt(val, 10) });
        }
        async function apSetOutputMode(mode) {
          const r = await apFetch('/api/audio_player/output_mode', { mode: mode });
          if (r && !r.ok && r.error) { apShowError(r.error); return; }
          var pills = document.querySelectorAll('#ap-output-mode .series-pill');
          pills.forEach(function(p) { p.classList.toggle('active', p.getAttribute('data-mode') === mode); });
        }
        function apEditAutoStop() {
          var input = document.getElementById('ap-auto-stop-input');
          if (input.showPicker) input.showPicker(); else input.click();
        }
        async function apSaveAutoStop() {
          var val = document.getElementById('ap-auto-stop-input').value;
          if (val) {
            document.getElementById('ap-auto-stop-display').textContent = val;
            await apFetch('/api/audio_player/auto_stop', { time: val });
          }
        }
        async function apSetAutoStopToggle() {
          var on = document.getElementById('ap-auto-stop-toggle').checked;
          await apFetch('/api/audio_player/auto_stop', { enabled: on });
        }
        function apEditAutoStart() {
          var input = document.getElementById('ap-auto-start-input');
          if (input.showPicker) input.showPicker(); else input.click();
        }
        async function apSaveAutoStart() {
          var val = document.getElementById('ap-auto-start-input').value;
          if (val) {
            document.getElementById('ap-auto-start-display').textContent = val;
            await apFetch('/api/audio_player/auto_start', { time: val });
          }
        }
        async function apSetAutoStartToggle() {
          var on = document.getElementById('ap-auto-start-toggle').checked;
          await apFetch('/api/audio_player/auto_start', { enabled: on });
        }
        async function apRestartCamera() {
          if (!confirm('Reboot the camera? Audio will stop, camera offline ~1-2 min.')) return;
          await apFetch('/api/audio_player/restart_camera');
        }

        var apParamsFp = '';
        function apFillParams(s) {
          var p = s.params;
          if (!p) return;
          var fp = [p.max_audio_minutes, p.playlist_horizon_hours, p.max_age_days].join('|');
          if (fp === apParamsFp) return;
          var ae = document.activeElement;
          if (ae && ae.id && ae.id.indexOf('ap-param-') === 0) return;
          apParamsFp = fp;
          document.getElementById('ap-param-max-audio').value = p.max_audio_minutes;
          document.getElementById('ap-param-horizon').value = p.playlist_horizon_hours;
          document.getElementById('ap-param-max-age').value = p.max_age_days;
        }
        async function apSaveSettings() {
          apHideError();
          var body = {
            max_audio_minutes: parseInt(document.getElementById('ap-param-max-audio').value, 10),
            playlist_horizon_hours: parseFloat(document.getElementById('ap-param-horizon').value),
            max_age_days: parseInt(document.getElementById('ap-param-max-age').value, 10)
          };
          if (isNaN(body.max_audio_minutes) || isNaN(body.playlist_horizon_hours) || isNaN(body.max_age_days)) {
            apShowError('Invalid settings');
            return;
          }
          const r = await apFetch('/api/audio_player/settings', body);
          if (!r || !r.ok) {
            apShowError(r ? (r.error || 'Settings failed') : 'Settings failed');
            return;
          }
          apParamsFp = '';
          apFillParams(r);
        }
        async function apToggleFeed(feedName, enabled) {
          await apFetch('/api/audio_player/toggle_feed', { feed_name: feedName, enabled: enabled });
        }
        async function apAddFeed() {
          const input = document.getElementById('ap-add-feed-input');
          const url = (input.value || '').trim();
          if (!url) return;
          const r = await apFetch('/api/audio_player/add_feed', { url: url });
          if (r && r.ok) input.value = '';
          else apShowError(r ? r.error : 'Failed to add feed');
        }

        var apAudioEl = document.getElementById('ap-audio');
        var apAudioLoadedId = '';
        var apAudioLoadedUrl = '';
        var apAudioWasPaused = false;
        if (apAudioEl) {
          apAudioEl.addEventListener('ended', function() {
            var finishedId = apAudioLoadedId;
            apAudioLoadedId = '';
            apAudioLoadedUrl = '';
            apFetch('/api/audio_player/file_done', { item_id: finishedId });
          });
          apAudioEl.addEventListener('error', function() {
            var failedId = apAudioLoadedId;
            if (!failedId) return;
            apAudioLoadedId = '';
            apAudioLoadedUrl = '';
            apFetch('/api/audio_player/file_done', { item_id: failedId });
          });
        }

        var apQueueFingerprint = '';
        var apPrevIndex = -1;
        function apRenderQueue(s) {
          const container = document.getElementById('ap-queue-list');
          const section = document.getElementById('ap-queue-section');
          const idx = s.current_index;
          const isEmpty = !s.playlist || !s.playlist.length;
          if (isEmpty) {
            apQueueFingerprint = '';
            apPrevIndex = -1;
            section.style.display = 'none';
            return;
          }
          section.style.display = '';
          var fp = JSON.stringify(s.playlist.map(function(v) { return v.id; }));
          var sameData = fp === apQueueFingerprint;
          var sameIdx = idx === apPrevIndex;
          var active = (s.state === 'playing' || s.state === 'paused' || s.state === 'preparing');
          if (sameData && sameIdx) {
            var cr = idx >= 0 && idx < container.children.length ? container.children[idx] : null;
            if (cr && s.playlist[idx]) {
              cr.className = 'yt-queue-item' + (active ? ' playing' : '') + ' current';
              apApplyScroll(cr, s.playlist[idx].title || '');
            }
          } else if (sameData) {
            var oldIdx = apPrevIndex;
            apPrevIndex = idx;
            var oldRow = oldIdx >= 0 && oldIdx < container.children.length ? container.children[oldIdx] : null;
            if (oldRow) {
              oldRow.className = 'yt-queue-item';
              var oldTitleEl = oldRow.querySelector('.yt-qi-title');
              if (oldTitleEl && s.playlist[oldIdx]) oldTitleEl.textContent = s.playlist[oldIdx].title || '';
            }
            var newRow = idx >= 0 && idx < container.children.length ? container.children[idx] : null;
            if (newRow) {
              newRow.className = 'yt-queue-item' + (active ? ' playing' : '') + ' current';
              var titleEl = newRow.querySelector('.yt-qi-title');
              if (titleEl && s.playlist[idx]) titleEl.textContent = s.playlist[idx].title || '';
              apApplyScroll(newRow, s.playlist[idx].title || '');
              newRow.scrollIntoView({ block: 'nearest' });
            }
          } else {
            apQueueFingerprint = fp;
            apPrevIndex = idx;
            let html = '';
            for (let i = 0; i < s.playlist.length; i++) {
              const v = s.playlist[i];
              const isCurrent = i === idx;
              const playing = isCurrent && active;
              const cls = 'yt-queue-item' + (playing ? ' playing' : '') + (isCurrent ? ' current' : '');
              const dur = v.duration ? apFmtDur(v.duration) : '';
              const title = v.title || '', escaped2 = apEsc(title);
              html += '<div class="' + cls + '">' +
                '<span class="yt-qi-indicator">A</span>' +
                '<span class="yt-qi-date">' + (v.published ? apFormatDate(v.published) : '') + '</span>' +
                '<span class="yt-qi-handle">' + apEsc(v.source || '').substring(0, 14) + '</span>' +
                '<span class="yt-qi-title">' + escaped2 + '</span>' +
                '<span class="yt-qi-dur">' + dur + '</span>' +
                '</div>';
            }
            container.innerHTML = html;
            if (idx >= 0 && idx < s.playlist.length) {
              var el = container.children[idx];
              if (el) {
                el.scrollIntoView({ block: 'nearest' });
                apApplyScroll(el, s.playlist[idx].title || '');
              }
            }
          }
          var oldBars = container.querySelectorAll('.yt-queue-item:not(.playing) .qi-progress');
          oldBars.forEach(function(el){ el.remove(); });
          var pos = s.media_position || 0;
          var dur = s.media_duration || 0;
          if (s.output_mode === 'device' && apAudioEl && apAudioEl.duration > 0) {
            pos = apAudioEl.currentTime || 0;
            dur = apAudioEl.duration || dur;
          }
          if (active && dur > 0 && idx >= 0) {
            var row = container.querySelector('.yt-queue-item.playing') || container.children[idx];
            if (row) {
              var pct = Math.min(100, Math.max(0, pos / dur * 100));
              var fill = row.querySelector('.qi-progress-fill');
              if (fill) {
                fill.style.width = pct + '%';
              } else {
                var bar = document.createElement('div');
                bar.className = 'qi-progress';
                bar.innerHTML = '<div class="qi-progress-fill" style="width:' + pct + '%"></div>';
                row.appendChild(bar);
              }
            }
          }
          var totalSec = 0;
          (s.playlist || []).forEach(function(v){ totalSec += (v.duration || 0); });
          document.getElementById('ap-queue-count').textContent =
            (s.playlist || []).length + ' · ' + apFmtDur(totalSec);
        }

        function apRenderFeeds(s) {
          const container = document.getElementById('ap-feed-pills');
          if (!s.feeds) return;
          const names = Object.keys(s.feeds);
          container.innerHTML = names.map(function(n) {
            const checked = s.feeds[n].enabled;
            return '<label class="yt-ch-label' + (checked ? ' active' : '') + '" ' +
              'onclick="apToggleFeed(decodeURIComponent(\\'' + encodeURIComponent(n) + '\\'), ' + (!checked) + ')">' +
              apEsc(n).substring(0, 18) + '</label>';
          }).join('');
        }

        document.getElementById('ap-queue-list').addEventListener('click', function(e) {
          var row = e.target.closest('.yt-queue-item');
          if (!row) return;
          var idx = Array.prototype.indexOf.call(row.parentNode.children, row);
          if (row.classList.contains('current')) return;
          var isSelected = row.classList.toggle('selected');
          if (isSelected) {
            for (var i = 0; i < row.parentNode.children.length; i++) {
              var child = row.parentNode.children[i];
              if (child !== row && child.classList.contains('selected')) {
                child.classList.remove('selected');
                if (apState.playlist && apState.playlist[i]) {
                  var pt = child.querySelector('.yt-qi-title');
                  if (pt) pt.textContent = apState.playlist[i].title || '';
                }
              }
            }
            if (apState.playlist && apState.playlist[idx])
              apApplyScroll(row, apState.playlist[idx].title || '');
          } else {
            if (apState.playlist && apState.playlist[idx]) {
              var titleEl = row.querySelector('.yt-qi-title');
              if (titleEl) titleEl.textContent = apState.playlist[idx].title || '';
            }
          }
        });

        async function apPoll() {
          try {
            const r = await fetch('/api/audio_player/status');
            const s = await r.json();
            apState = s;

            var statusEl = document.getElementById('ap-status');
            if (s.state === 'idle') {
              statusEl.textContent = 'Idle';
            } else if (s.state === 'paused' && s.current) {
              statusEl.textContent = '⏸ ' + (s.current.title || '');
            } else if (s.current) {
              statusEl.textContent = '🎧 ' + (s.current.title || '');
            } else {
              statusEl.textContent = 'Preparing\u2026';
            }
            if (s.past_stop_time) {
              statusEl.textContent += ' · past stop time';
            }

            var aso = s.auto_stop || {};
            document.getElementById('ap-auto-stop-display').textContent = aso.time || '--:--';
            document.getElementById('ap-auto-stop-input').value = aso.time || '';
            document.getElementById('ap-auto-stop-toggle').checked = aso.enabled !== false;
            var as = s.auto_start || {};
            document.getElementById('ap-auto-start-display').textContent = as.time || '--:--';
            document.getElementById('ap-auto-start-input').value = as.time || '';
            document.getElementById('ap-auto-start-toggle').checked = !!as.enabled;

            document.getElementById('ap-volume-slider').value = s.volume;
            document.getElementById('ap-volume-display').textContent = s.volume;

            var om = s.output_mode || 'camera';
            document.querySelectorAll('#ap-output-mode .series-pill').forEach(function(p) {
              p.classList.toggle('active', p.getAttribute('data-mode') === om);
              p.disabled = s.state !== 'idle';
            });

            if (apAudioEl) {
              if (om === 'device') {
                apAudioEl.volume = (s.volume || 0) / 100;
                if (s.state === 'idle') {
                  apAudioEl.pause();
                  apAudioEl.removeAttribute('src');
                  apAudioLoadedId = '';
                  apAudioLoadedUrl = '';
                  apAudioWasPaused = false;
                } else if (s.paused) {
                  apAudioEl.pause();
                  apAudioWasPaused = true;
                } else if (s.current && s.current._cache_key) {
                  var ck = s.current._cache_key;
                  var g = s.current.gain_db || 0;
                  var srcUrl = Math.abs(g) > 1.5
                    ? ('/api/audio_player/audio_proxy?key=' + encodeURIComponent(ck) + '&gain_db=' + encodeURIComponent(g))
                    : ('/api/audio_player/cached_media/' + encodeURIComponent(ck));
                  if (apAudioLoadedId !== s.current.id || apAudioLoadedUrl !== srcUrl) {
                    apAudioWasPaused = false;
                    apAudioLoadedId = s.current.id;
                    apAudioLoadedUrl = srcUrl;
                    apAudioEl.src = srcUrl;
                    apAudioEl.play().catch(function(){});
                  } else if (apAudioWasPaused) {
                    apAudioWasPaused = false;
                    apAudioEl.play().catch(function(){});
                  }
                }
              } else {
                if (!apAudioEl.paused) apAudioEl.pause();
                apAudioLoadedId = '';
                apAudioLoadedUrl = '';
                apAudioWasPaused = false;
              }
            }

            var active = (s.state !== 'idle');
            document.getElementById('ap-play-btn').style.display = active ? 'none' : '';
            document.getElementById('ap-pause-btn').style.display = active ? '' : 'none';
            document.getElementById('ap-pause-btn').innerHTML = s.paused ? '&#x25B6;' : '&#x23F8;';
            document.getElementById('ap-stop-btn').style.display = active ? '' : 'none';
            document.getElementById('ap-skip-btn').style.display = active ? '' : 'none';

            apFillParams(s);
            apRenderQueue(s);
            apRenderFeeds(s);
          } catch(e) { console.error('Audio player poll failed', e); }
        }
        setInterval(apPoll, 1500);
        apPoll();
        """
