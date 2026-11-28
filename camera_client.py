import shutil
import socket
import subprocess
import threading
import time

import paramiko


def check_deps():
    if shutil.which("ffmpeg") is None:
        print("ffmpeg not found on PATH. Install ffmpeg first.")
        raise SystemExit(1)

    if shutil.which("play") is None:
        print("SoX 'play' command not found on camera side (expected).")
        print("Will stream PCM and assume 'play' exists on camera.")


def convert_to_pcm(file_path: str, rate: int = 16000) -> bytes:
    """Convert audio file to 16-bit mono PCM s16le via ffmpeg."""
    proc = subprocess.run(
        ["ffmpeg", "-i", str(file_path),
         "-f", "s16le", "-ar", str(rate), "-ac", "1", "-"],
        capture_output=True, timeout=300)
    if proc.returncode != 0:
        err = proc.stderr.decode(errors="replace")[:300]
        raise RuntimeError(f"ffmpeg failed for {file_path}: {err}")
    return proc.stdout


class CameraClient:
    """Shared SSH connection to Thingino camera for PCM audio streaming."""

    def __init__(self, config: dict):
        self.host = config["host"]
        self.user = config["user"]
        self.password = config["password"]
        self._client: paramiko.SSHClient | None = None
        self._lock = False
        self._connect_lock = threading.Lock()

    def connect(self):
        self._ensure_conn()

    def _ensure_conn(self) -> paramiko.SSHClient:
        with self._connect_lock:
            if self._client is not None:
                try:
                    stdin, stdout, stderr = self._client.exec_command("echo ok", timeout=2)
                    if stdout.read().decode().strip() == "ok":
                        return self._client
                except Exception:
                    try:
                        self._client.close()
                    except Exception:
                        pass
                    self._client = None

            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            print(f"Connecting to camera {self.host}...", flush=True)
            client.connect(self.host, username=self.user, password=self.password, timeout=10)
            self._client = client
            return client

    def _stream_pcm_chunks(
        self,
        chunks,
        rate: int = 16000,
        volume: int = 60,
        abort_event=None,
        tick_callback=None,
        volume_getter=None,
    ) -> bool:
        """Stream 1-second PCM chunks to camera. Returns False if aborted early."""
        client = self._ensure_conn()
        accumulated = 0.0
        playback_start = 0.0

        for chunk in chunks:
            if not chunk:
                continue
            if abort_event and abort_event.is_set():
                return False
            if tick_callback:
                t0 = time.time()
                tick_callback()
                paused_for = time.time() - t0
                if paused_for > 0.2 and playback_start > 0:
                    playback_start += paused_for
            if abort_event and abort_event.is_set():
                return False

            if playback_start > 0:
                elapsed = time.time() - playback_start
                remaining = accumulated - elapsed
                if remaining > 1.0:
                    time.sleep(remaining - 1.0)

            cur_vol = volume_getter() if volume_getter else volume
            stdin, stdout, stderr = client.exec_command(
                f"play -s -A -f pcm -r {rate} -v {cur_vol} -")
            stdin.write(chunk)
            stdin.flush()
            stdin.close()
            stdout.channel.recv_exit_status()

            if playback_start == 0:
                playback_start = time.time()
            accumulated += len(chunk) / (rate * 2)

        return True

    def play_pcm(self, pcm_data: bytes, rate: int = 16000, volume: int = 60,
                 abort_event=None, tick_callback=None, volume_getter=None) -> bool:
        """Stream in-memory PCM audio to camera. Returns False if aborted early."""
        bytes_per_second = rate * 2

        def _chunks():
            for i in range(0, len(pcm_data), bytes_per_second):
                yield pcm_data[i:i + bytes_per_second]

        return self._stream_pcm_chunks(
            _chunks(), rate=rate, volume=volume,
            abort_event=abort_event, tick_callback=tick_callback,
            volume_getter=volume_getter,
        )

    def play_pcm_file(
        self,
        file_path: str,
        rate: int = 16000,
        volume: int = 60,
        gain_db: float = 0.0,
        abort_event=None,
        tick_callback=None,
        volume_getter=None,
    ) -> bool:
        """Decode an audio file via ffmpeg in 1s PCM chunks and stream to camera."""
        bytes_per_second = rate * 2
        cmd = ["ffmpeg", "-v", "error", "-i", str(file_path)]
        if abs(gain_db) > 1.5:
            cmd.extend(["-af", f"volume={gain_db}dB"])
        cmd.extend(["-f", "s16le", "-ar", str(rate), "-ac", "1", "-"])

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        def _read_chunks():
            while True:
                if abort_event and abort_event.is_set():
                    break
                buf = b""
                while len(buf) < bytes_per_second:
                    part = proc.stdout.read(bytes_per_second - len(buf))
                    if not part:
                        break
                    buf += part
                if not buf:
                    break
                yield buf

        try:
            ok = self._stream_pcm_chunks(
                _read_chunks(), rate=rate, volume=volume,
                abort_event=abort_event, tick_callback=tick_callback,
                volume_getter=volume_getter,
            )
            if ok and proc.poll() is None:
                proc.wait(timeout=5)
            return ok
        finally:
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            try:
                if proc.stderr:
                    proc.stderr.close()
            except Exception:
                pass

    def is_connected(self) -> bool:
        if self._client is None:
            return False
        try:
            stdin, stdout, stderr = self._client.exec_command("echo ok", timeout=2)
            return stdout.read().decode().strip() == "ok"
        except Exception:
            return False

    def reboot(self):
        """Reboot camera via SSH. Connection will drop."""
        client = self._ensure_conn()
        try:
            client.exec_command("reboot")
        except Exception:
            pass
        try:
            self._client.close()
        except Exception:
            pass
        self._client = None

    def close(self):
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None
