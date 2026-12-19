import array as _array
import base64 as _b64
import json
import logging
import subprocess
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import time as dtime, timezone
from email.utils import parsedate_to_datetime
from hashlib import md5
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

import requests
import yaml

ITUNES_NS = {"itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd"}
NAMESPACES = {
    "itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
    "media": "http://search.yahoo.com/mrss/",
}
TARGET_LOUDNESS = -16.0
DOWNLOAD_COOLDOWN = 1800

_ENV_BIN_SEC = 0.2  # RMS bin size; 8min audio -> ~2500 points
_ENV_THRESHOLD = 0.99  # Pearson correlation at/above this = same content
_ENV_LEN_TOL = 0.05  # envelope lengths must agree within 5%

_IMAGE_VALIDATION_CACHE: dict[str, bool] = {}
_CONFIG_LOCK = threading.Lock()


def parse_time(time_str: str) -> dtime:
    parts = time_str.strip().split(":")
    return dtime(int(parts[0]), int(parts[1]))


def save_plugin_config(
    plugin_name: str,
    plugin_data: dict,
    config_path: Path | None = None,
    logger: logging.Logger | None = None,
) -> None:
    """Thread-safe atomic update of plugins.<plugin_name> in config.yaml."""
    path = config_path or (Path(__file__).resolve().parent / "config.yaml")
    with _CONFIG_LOCK:
        try:
            with open(path) as f:
                cfg = yaml.safe_load(f) or {}
            if "plugins" not in cfg:
                cfg["plugins"] = {}
            cfg["plugins"][plugin_name] = plugin_data
            tmp = path.with_suffix(".yaml.tmp")
            with open(tmp, "w") as f:
                yaml.dump(cfg, f, default_flow_style=False, allow_unicode=True)
            tmp.replace(path)
        except Exception as e:
            if logger:
                logger.error("failed to save config: %s", e)


def unlink_quiet(p: Path) -> None:
    p.unlink(missing_ok=True)


def parse_duration(raw: str) -> int:
    raw = (raw or "").strip()
    if not raw:
        return 0
    if "." in raw and ":" not in raw:
        try:
            return int(float(raw))
        except ValueError:
            pass
    if raw.isdigit():
        return int(raw)
    parts = raw.split(":")
    if parts and "." in parts[-1]:
        try:
            parts[-1] = str(int(float(parts[-1])))
        except ValueError:
            pass
    try:
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    except ValueError:
        pass
    return 0


def validate_feed(url: str) -> dict:
    with requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15) as r:
        if r.status_code != 200:
            return {"ok": False, "error": f"HTTP {r.status_code} — server returned error"}
        content = r.content
    try:
        root = ET.fromstring(content)
    except ET.ParseError as e:
        return {"ok": False, "error": f"Invalid XML: {e}"}
    tag = root.tag.lower()
    if tag == "rss":
        ch = root.find("channel")
        if ch is None:
            return {"ok": False, "error": "RSS has no <channel> element"}
    elif tag in ("feed",):
        return {"ok": False, "error": "Atom feeds are not supported (only RSS 2.0)"}
    else:
        return {"ok": False, "error": f"Not an RSS feed (root is <{tag}>)"}
    title = ch.findtext("title", "").strip()
    if not title:
        return {"ok": False, "error": "Feed has no title"}
    items = ch.findall("item")
    if not items:
        return {"ok": False, "error": "Feed has no episodes"}
    sample_url = ""
    for item in items:
        enclosure = item.find("enclosure")
        if enclosure is None:
            continue
        eurl = (enclosure.get("url") or "").strip()
        if eurl:
            sample_url = eurl
            break
    if not sample_url:
        return {"ok": False, "error": "No audio content found in any episode"}
    return {"ok": True, "title": title}


def _is_image_by_path(url: str) -> bool:
    try:
        path = urlparse(url).path.lower()
        return any(path.endswith(ext) for ext in [".jpg", ".jpeg", ".png", ".webp", ".gif"])
    except Exception:
        return False


def validate_image_url(url: str) -> bool:
    url = (url or "").strip()
    if not url:
        return False
    if url in _IMAGE_VALIDATION_CACHE:
        return _IMAGE_VALIDATION_CACHE[url]

    is_valid = False
    head_succeeded_but_rejected = False
    try:
        with requests.head(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=5) as r:
            if 200 <= r.status_code < 400:
                ctype = (r.headers.get("content-type") or "").lower()
                if ctype.startswith("image/"):
                    is_valid = True
                elif ctype.startswith("text/"):
                    head_succeeded_but_rejected = True
                elif _is_image_by_path(url):
                    is_valid = True

        if not is_valid and not head_succeeded_but_rejected:
            with requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=5, stream=True) as r:
                if r.status_code == 200:
                    ctype = (r.headers.get("content-type") or "").lower()
                    if ctype.startswith("image/"):
                        is_valid = True
                    elif not ctype.startswith("text/") and _is_image_by_path(url):
                        is_valid = True
    except Exception:
        is_valid = False

    _IMAGE_VALIDATION_CACHE[url] = is_valid
    return is_valid


def extract_images(el) -> list[str]:
    urls = []
    for img in el.findall("itunes:image", NAMESPACES):
        href = (img.get("href") or "").strip()
        if href:
            urls.append(href)

    for img in el.findall("image"):
        url = (img.findtext("url") or "").strip()
        if url:
            urls.append(url)

    for img in el.findall("media:thumbnail", NAMESPACES):
        url = (img.get("url") or "").strip()
        if url:
            urls.append(url)

    for img in el.findall("media:content", NAMESPACES):
        url = (img.get("url") or "").strip()
        medium = (img.get("medium") or "").lower()
        mtype = (img.get("type") or "").lower()
        if url and (medium == "image" or mtype.startswith("image/")):
            urls.append(url)

    return urls


def clean_cast_title(title: str) -> str:
    return "".join(
        c for c in title
        if unicodedata.category(c) != "So" and ord(c) <= 0xFFFF
    ).strip()


def measure_loudness(url: str, logger: logging.Logger | None = None) -> float:
    """Analyze first 60s of audio with ffmpeg loudnorm, return gain_db to hit TARGET_LOUDNESS."""
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-i", url, "-t", "60",
                "-af", "loudnorm=I=-16:print_format=json",
                "-f", "null", "-",
            ],
            capture_output=True, timeout=120,
        )
        stderr = proc.stderr.decode("utf-8", errors="replace")
        start = stderr.find("{")
        if start == -1:
            return 0.0
        json_str = stderr[start:]
        depth = 0
        end = -1
        for i, c in enumerate(json_str):
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        if end == -1:
            return 0.0
        data = json.loads(json_str[:end])
        input_i = float(data.get("input_i", 0))
        gain_db = TARGET_LOUDNESS - input_i
        return max(-15.0, min(15.0, gain_db))
    except Exception as e:
        if logger:
            logger.warning("loudness measurement failed: %s", e)
        return 0.0


def fetch_feed(feed_name: str, feed_url: str, keep: int) -> list[dict]:
    with requests.get(feed_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15) as r:
        r.raise_for_status()
        content = r.content
    root = ET.fromstring(content)
    ch = root.find("channel")
    if ch is None:
        return []
    items = ch.findall("item")

    channel_image = ""
    for url in extract_images(ch):
        if validate_image_url(url):
            channel_image = url
            break

    result = []
    for item in items:
        title = item.findtext("title", "Untitled")
        enclosure = item.find("enclosure")
        if enclosure is None:
            continue
        mp3_url = (enclosure.get("url") or "").strip()
        if not mp3_url:
            continue
        pub_raw = item.findtext("pubDate", "")
        pub_ts = int(time.time())
        if pub_raw:
            try:
                dt = parsedate_to_datetime(pub_raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                pub_ts = int(dt.timestamp())
            except Exception:
                pass
        guid = item.findtext("guid", "")
        dur_raw = item.findtext("duration", "") or item.findtext(
            "itunes:duration", "", ITUNES_NS
        )
        dur = parse_duration(dur_raw) if dur_raw else 0
        link = item.findtext("link", "")

        episode_image = ""
        for url in extract_images(item):
            if validate_image_url(url):
                episode_image = url
                break

        result.append(
            {
                "title": title,
                "url": mp3_url,
                "published": pub_ts,
                "duration": dur,
                "feed_name": feed_name,
                "feed_url": feed_url,
                "link": link,
                "image_url": episode_image or channel_image,
                "guid": guid,
            }
        )
    result.sort(key=lambda e: e["published"], reverse=True)
    if keep > 0:
        result = result[:keep]
    return result


def audio_cache_key(item: dict) -> str:
    guid = item.get("guid") or ""
    return md5((guid or item.get("url", "")).encode()).hexdigest()


def normalize_audio(e: dict) -> dict:
    url = e.get("url") or ""
    guid = e.get("guid") or ""
    ck = md5((guid or url).encode()).hexdigest()
    return {
        "id": f"a:{ck}",
        "kind": "audio",
        "title": e.get("title") or "",
        "published": int(e.get("published") or 0),
        "duration": int(e.get("duration") or 0),
        "source": e.get("feed_name") or "",
        "play_url": url,
        "link": e.get("link") or "",
        "gain_db": e.get("gain_db", 0.0),
        "image_url": e.get("image_url") or "",
        "guid": guid,
        "_cache_key": ck,
    }


def audio_fingerprint(path: Path, timeout: int = 120) -> str | None:
    """Perceptual fingerprint: RMS envelope of 8k mono s16le PCM, normalized to uint8 base64."""
    try:
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(path),
             "-ar", "8000", "-ac", "1", "-f", "s16le", "-"],
            capture_output=True, timeout=timeout,
        )
        if proc.returncode != 0 or not proc.stdout:
            return None
        pcm = _array.array("h", proc.stdout)
        per = int(8000 * _ENV_BIN_SEC)
        n = len(pcm) // per
        if n < 10:
            return None
        rms = [0.0] * n
        for i in range(n):
            s = 0
            base = i * per
            for j in range(base, base + per):
                v = pcm[j]
                s += v * v
            rms[i] = (s / per) ** 0.5
        peak = max(rms)
        if peak <= 0:
            return None
        return _b64.b64encode(
            bytes(min(255, int(round(x / peak * 255))) for x in rms)
        ).decode("ascii")
    except Exception:
        return None


def decode_fp(s: str) -> list[int] | None:
    try:
        return list(_b64.b64decode(s.encode("ascii")))
    except Exception:
        return None


def pearson(a: list[int], b: list[int]) -> float:
    """Pearson correlation over the shared prefix. -1.0 = not comparable."""
    n = min(len(a), len(b)) if a and b else 0
    if n < 10:
        return -1.0
    if abs(len(a) - len(b)) / max(len(a), len(b)) > _ENV_LEN_TOL:
        return -1.0
    a = a[:n]
    b = b[:n]
    ma = sum(a) / n
    mb = sum(b) / n
    sa = sb = sab = 0.0
    for x, y in zip(a, b):
        dx = x - ma
        dy = y - mb
        sa += dx * dx
        sb += dy * dy
        sab += dx * dy
    denom = (sa * sb) ** 0.5
    if denom == 0:
        return -1.0
    return sab / denom


def read_meta(path: Path) -> dict:
    try:
        return json.loads(path.with_suffix(".meta").read_text())
    except Exception:
        return {}


def select_candidates(
    items: list[dict],
    max_minutes: int,
    max_age_days: int,
    max_items_per_feed: int,
) -> list[dict]:
    max_dur = max_minutes * 60
    max_age = max_age_days * 86400
    now = time.time()
    out = []
    for it in items:
        dur = int(it.get("duration") or 0)
        pub = int(it.get("published") or 0)
        if dur <= 0 or dur > max_dur:
            continue
        if max_age > 0 and pub > 0 and now - pub > max_age:
            continue
        out.append(it)
    out.sort(key=lambda x: x.get("published", 0), reverse=True)
    return out[:max_items_per_feed]


def audio_cache_valid(path: Path) -> bool:
    if not path.exists():
        return False
    meta = path.with_suffix(".meta")
    if not meta.exists():
        return False
    try:
        m = json.loads(meta.read_text())
        expected = m.get("size", 0)
        if expected == 0:
            return False
        if abs(path.stat().st_size - expected) > 1024:
            return False
        with path.open("rb") as f:
            if f.read(1) == b"<":
                return False
        return True
    except Exception:
        return False


class PodcastStore:
    """Isolated per-plugin podcast RSS metadata, MP3 download, loudness, and dedup cache."""

    def __init__(self, audio_cache_dir: Path, meta_dir: Path, log: logging.Logger):
        self.audio_cache_dir = audio_cache_dir
        self.meta_dir = meta_dir
        self.log = log
        self.audio_cache_dir.mkdir(parents=True, exist_ok=True)
        self.meta_dir.mkdir(parents=True, exist_ok=True)

        self.pc_cache: dict[str, list[dict]] = {}
        self.gain_cache: dict[str, float] = {}
        self._data_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._downloading_keys: set[str] = set()
        self._download_fail_until: dict[str, float] = {}
        self._download_executor = ThreadPoolExecutor(max_workers=2)

    def cache_path(self, key: str) -> Path:
        return self.audio_cache_dir / f"{key}.mp3"

    def meta_path(self, feed_url: str) -> Path:
        return self.meta_dir / f"{md5(feed_url.encode()).hexdigest()}.json"

    def save_meta(self, feed_url: str, items: list[dict]) -> None:
        try:
            path = self.meta_path(feed_url)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(
                {"fetched_at": int(time.time()), "items": items},
                ensure_ascii=False,
            ))
            tmp.replace(path)
        except Exception as e:
            self.log.warning("save meta failed %s: %s", feed_url, e)

    def load_meta_cache(self) -> int:
        count = 0
        if not self.meta_dir.is_dir():
            return 0
        for p in self.meta_dir.glob("*.json"):
            try:
                data = json.loads(p.read_text())
                items = data.get("items", [])
                if not isinstance(items, list) or not items:
                    continue
                feed_name = items[0].get("feed_name") or p.stem
                with self._data_lock:
                    self.pc_cache[feed_name] = items
                    for ep in items:
                        ck = audio_cache_key(ep)
                        if ep.get("gain_db") is not None:
                            self.gain_cache[ck] = float(ep["gain_db"])
                count += 1
            except Exception:
                continue
        return count

    def init_feed(self, feed_name: str) -> None:
        with self._data_lock:
            self.pc_cache.setdefault(feed_name, [])

    def _should_skip_download(self, key: str) -> bool:
        with self._cache_lock:
            if key in self._downloading_keys:
                return True
            return self._download_fail_until.get(key, 0) > time.time()

    def _mark_download_fail(self, key: str) -> None:
        with self._cache_lock:
            self._download_fail_until[key] = time.time() + DOWNLOAD_COOLDOWN

    def _mark_download_ok(self, key: str) -> None:
        with self._cache_lock:
            self._download_fail_until.pop(key, None)

    def enqueue_download(self, key: str, url: str, published: int, expected_size: int = 0) -> None:
        if self._should_skip_download(key):
            return
        self._download_executor.submit(
            self.download_audio, key, url, published, expected_size
        )

    def download_audio(self, key: str, url: str, published: int, expected_size: int = 0) -> bool:
        target = self.cache_path(key)
        part = target.with_suffix(".part")
        with self._cache_lock:
            if key in self._downloading_keys:
                return False
            self._downloading_keys.add(key)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            unlink_quiet(part)
            actual_size = 0
            fp = ""
            for attempt in range(1, 4):
                try:
                    check_size = expected_size
                    with requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, stream=True, timeout=30) as r:
                        r.raise_for_status()
                        cl = int(r.headers.get("content-length", 0))
                        if cl > 0:
                            check_size = cl
                        with open(part, "wb") as f:
                            for chunk in r.iter_content(8192):
                                if chunk:
                                    f.write(chunk)
                    actual_size = part.stat().st_size
                    if actual_size > 0:
                        with part.open("rb") as f:
                            if f.read(1) == b"<":
                                raise ValueError("got HTML instead of audio")
                    if check_size > 0:
                        size_ok = abs(actual_size - check_size) <= 1024
                    else:
                        size_ok = actual_size >= 100 * 1024
                    if not size_ok:
                        raise ValueError(f"size mismatch: got {actual_size}, expected {check_size}")
                    fp = audio_fingerprint(part) or ""
                    if not fp:
                        raise ValueError("downloaded file is not decodable audio")
                    break
                except Exception:
                    unlink_quiet(part)
                    if attempt < 3:
                        self.log.info("cache retry %d/3 a/%s in %ds", attempt, key, attempt * 5)
                        time.sleep(attempt * 5)
            else:
                self._mark_download_fail(key)
                self.log.warning("cache failed after 3 retries: a/%s (retry in 30min)", key)
                return False
            part.rename(target)
            target.with_suffix(".meta").write_text(json.dumps({
                "size": actual_size,
                "published": published,
                "content_fp": fp,
            }))
            self._mark_download_ok(key)
            self.log.info("cached a/%s (%.1f MB)", key, actual_size / 1024 / 1024)
            return True
        finally:
            with self._cache_lock:
                self._downloading_keys.discard(key)

    def cleanup_stale_parts(self) -> None:
        for p in self.audio_cache_dir.glob("*.part"):
            unlink_quiet(p)

    def cleanup_cache(self, max_age_days: int) -> None:
        if max_age_days <= 0:
            return
        cutoff = time.time() - max_age_days * 86400
        for meta in self.audio_cache_dir.glob("*.meta"):
            try:
                pub = json.loads(meta.read_text()).get("published", 0)
                if pub > 0 and pub < cutoff:
                    unlink_quiet(meta.with_suffix(".mp3"))
                    unlink_quiet(meta)
            except Exception:
                pass
        for part in self.audio_cache_dir.glob("*.part"):
            try:
                with self._cache_lock:
                    busy = part.stem in self._downloading_keys
                if not busy and time.time() - part.stat().st_mtime > 3600:
                    unlink_quiet(part)
            except Exception:
                pass

    def backfill_fingerprints(self, stop_event: threading.Event) -> None:
        try:
            files = sorted(self.audio_cache_dir.glob("*.mp3"))
        except Exception:
            return
        done = 0
        for path in files:
            if stop_event.is_set():
                return
            try:
                meta_path = path.with_suffix(".meta")
                if not meta_path.exists():
                    continue
                meta = json.loads(meta_path.read_text())
                if meta.get("content_fp"):
                    if meta.pop("content_sha", None) is not None:
                        meta_path.write_text(json.dumps(meta))
                    continue
                fp = audio_fingerprint(path)
                if not fp:
                    continue
                meta["content_fp"] = fp
                meta.pop("content_sha", None)
                meta_path.write_text(json.dumps(meta))
                done += 1
            except Exception:
                continue
        if done:
            self.log.info("backfilled content_fp for %d cached audio files", done)

    def refresh_feed(
        self,
        feed_name: str,
        feed_url: str,
        keep: int,
        max_audio_minutes: int,
        max_age_days: int,
        max_items_per_feed: int,
    ) -> list[dict]:
        episodes = fetch_feed(feed_name, feed_url, keep)
        for ep in select_candidates(episodes, max_audio_minutes, max_age_days, max_items_per_feed):
            ck = audio_cache_key(ep)
            path = self.cache_path(ck)
            if audio_cache_valid(path):
                continue
            pub = int(ep.get("published") or time.time())
            self.enqueue_download(ck, ep.get("url", ""), pub, 0)
        for ep in episodes:
            ck = audio_cache_key(ep)
            path = self.cache_path(ck)
            if ep.get("duration", 0) >= 60 and path.exists():
                with self._data_lock:
                    cached_gain = self.gain_cache.get(ck)
                if cached_gain is None:
                    cached_gain = measure_loudness(str(path), self.log)
                    with self._data_lock:
                        self.gain_cache[ck] = cached_gain
                ep["gain_db"] = cached_gain
            else:
                ep["gain_db"] = 0.0
        with self._data_lock:
            self.pc_cache[feed_name] = episodes
        self.save_meta(feed_url, episodes)
        return episodes

    def build_audio_pool(
        self,
        feeds: dict[str, dict],
        max_audio_minutes: int,
        horizon_hours: float,
        url_builder: Callable[[str], str] | None = None,
    ) -> list[dict]:
        max_a = max_audio_minutes * 60
        horizon_sec = horizon_hours * 3600.0
        audios: list[dict] = []
        with self._data_lock:
            snapshot = {
                name: list(self.pc_cache.get(name, []))
                for name, info in feeds.items()
                if info.get("enabled", True)
            }
        for name, raw_list in snapshot.items():
            for raw in raw_list:
                item = normalize_audio(raw)
                if not item["play_url"]:
                    continue
                audios.append(item)
        audios.sort(key=lambda x: x["published"], reverse=True)

        seen_a: set[str] = set()
        uniq_a: list[dict] = []
        for it in audios:
            if it["id"] in seen_a:
                continue
            seen_a.add(it["id"])
            uniq_a.append(it)

        pool: list[dict] = []
        kept_envs: list[list[int]] = []
        kept_rss: dict[tuple[str, int, int], str] = {}
        acc = 0.0
        for it in uniq_a:
            ck = it.get("_cache_key", "")
            if not ck:
                continue
            path = self.cache_path(ck)
            if not audio_cache_valid(path):
                continue
            # Cross-posts can have different inserted ads. Compare the original
            # RSS duration before replacing it with the cached audio duration.
            title = " ".join(it["title"].casefold().split())
            rss_key = (title, it["published"], it["duration"])
            source = it["source"]
            has_rss_key = bool(title and source and it["published"] > 0 and it["duration"] > 0)
            if has_rss_key and rss_key in kept_rss and kept_rss[rss_key] != source:
                self.log.info("dedup audio (cross-feed RSS match): %s [%s]", it["title"], source)
                continue
            fp = read_meta(path).get("content_fp") or ""
            env = decode_fp(fp) if fp else None
            # Each fingerprint bin represents a full interval of decoded audio.
            # RSS duration can include ad slots absent from the cached file.
            if env and len(env) >= 10:
                # Estimate the discarded partial bin by its midpoint.
                it["duration"] = int((len(env) + 0.5) * _ENV_BIN_SEC + 0.5)
            if it["duration"] <= 0 or it["duration"] > max_a:
                continue
            if env is not None:
                if any(pearson(env, kept) >= _ENV_THRESHOLD for kept in kept_envs):
                    self.log.info("dedup audio (same content): %s [%s]",
                                  it.get("title"), it.get("source"))
                    continue
            if url_builder is not None:
                url = url_builder(ck)
                if not url:
                    continue
                it["play_url"] = url
            it["cache_path"] = str(path)
            pool.append(it)
            if has_rss_key:
                kept_rss[rss_key] = source
            if env is not None:
                kept_envs.append(env)
            acc += it["duration"]
            if acc >= horizon_sec:
                break
        return pool
