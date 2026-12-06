"""Direct ALSA source switching."""
import asyncio
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory

import aiohttp

logger = logging.getLogger(__name__)
UNIT = "qobuz-proxy.service"


class Playback:
    def __init__(self, proxy, config):
        self.proxy = proxy
        self.config = config
        self.source = "qobuz"
        self.error = ""
        self.busy = False
        self.revision = 0
        self._proxy_stopped = False
        self._lock = asyncio.Lock()
        self._process = None
        self._directory = None
        self._title = ""

    async def _systemctl(self, *args):
        proc = await asyncio.create_subprocess_exec(
            "systemctl", "--no-ask-password", *args, UNIT,
            stdout=asyncio.subprocess.PIPE,
        )
        output, _ = await proc.communicate()
        if proc.returncode:
            raise RuntimeError(f"systemctl {args[0]} failed for {UNIT}")
        return output.strip()

    async def _ipc(self, *command):
        async with asyncio.timeout(1):
            reader, writer = await asyncio.open_unix_connection(
                Path(self._directory.name) / "ipc"
            )
            try:
                writer.write(json.dumps({"command": command, "request_id": 1}).encode() + b"\n")
                await writer.drain()
                while line := await reader.readline():
                    reply = json.loads(line)
                    if reply.get("request_id") == 1:
                        if reply.get("error") != "success":
                            raise RuntimeError(f"mpv: {reply.get('error')}")
                        return reply.get("data")
                raise OSError("mpv IPC closed")
            finally:
                writer.close()
                await writer.wait_closed()

    async def _stop_local(self):
        if self._process is not None:
            if self._process.returncode is None:
                try:
                    self._process.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(self._process.wait(), 3)
                except TimeoutError:
                    try:
                        self._process.kill()
                    except ProcessLookupError:
                        pass
                    await self._process.wait()
            self._process = None
        if self._directory is not None:
            self._directory.cleanup()
            self._directory = None

    async def _restore_proxy(self, *, wait_ready=True):
        await self._systemctl("start")
        self._proxy_stopped = False
        if not wait_ready:
            return
        async with asyncio.timeout(15):
            while True:
                try:
                    status = await self.proxy.status()
                    if status.get("status") not in {None, "starting", "disconnected"}:
                        return
                except (aiohttp.ClientError, TimeoutError):
                    pass
                await asyncio.sleep(0.25)

    async def _start_local(self, media):
        await self._stop_local()
        await self._systemctl("stop")
        self._proxy_stopped = True
        if await self._systemctl("show", "--property=ActiveState", "--value") != b"inactive":
            raise RuntimeError("Qobuz Proxy did not become inactive")
        self._directory = TemporaryDirectory(prefix="qpc-")
        self._process = await asyncio.create_subprocess_exec(
            "mpv", f"--input-ipc-server={Path(self._directory.name) / 'ipc'}",
            f"--audio-device={self.config.audio_device}", "--no-video",
            "--term-status-msg=Wire bitrate: ${audio-bitrate}", "--volume=100",
            "--replaygain=no", "--audio-pitch-correction=no", "--", *media,
        )
        async with asyncio.timeout(20):
            while self._process.returncode is None:
                try:
                    if await self._ipc("get_property", "audio-out-params"):
                        return
                except (OSError, RuntimeError, TimeoutError):
                    pass
                await asyncio.sleep(0.2)
        raise RuntimeError(f"mpv exited with status {self._process.returncode}")

    async def select(self, source, title="", media=(), *, album_id=None):
        async with self._lock:
            self.busy = True
            self.error = ""
            self.revision += 1
            try:
                if source == "qobuz":
                    await self._stop_local()
                    await self._restore_proxy()
                    if album_id is not None:
                        await self.proxy.play_album(album_id)
                else:
                    await self._start_local(media)
                self.source = source
                self._title = title
            except Exception:
                self.error = "Playback failed"
                logger.exception("Could not switch to %s", source)
                await self._stop_local()
                self.source = "qobuz"
                if self._proxy_stopped:
                    try:
                        await self._restore_proxy()
                    except Exception:
                        logger.exception("Could not restore Qobuz Proxy")
            finally:
                self.busy = False

    async def status(self):
        if self.busy:
            return {"source": "switching", "status": "starting"}
        source, revision = self.source, self.revision
        if source == "qobuz":
            try:
                status = await self.proxy.status()
            except (aiohttp.ClientError, TimeoutError):
                status = {"status": "disconnected"}
        else:
            status = {"status": "stopped", "now_playing": {"title": self._title}}
            try:
                if self._process.returncode is None and await self._ipc("get_property", "audio-out-params"):
                    if await self._ipc("get_property", "pause"):
                        status["status"] = "paused"
                    elif await self._ipc("get_property", "paused-for-cache"):
                        status["status"] = "buffering"
                    else:
                        status["status"] = "playing"
                    if source == "files":
                        status["now_playing"]["title"] = await self._ipc("get_property", "media-title") or self._title
            except (OSError, RuntimeError, TimeoutError, AttributeError):
                pass
        if revision != self.revision or self.busy:
            return {"source": "switching", "status": "starting"}
        return {**status, "source": source, "error": self.error}

    async def action(self, action):
        async with self._lock:
            if self.source == "qobuz":
                return await self.proxy.action(action)
            if self._process.returncode is not None:
                return None
            if action == "toggle":
                await self._ipc("cycle", "pause")
            elif action in {"play", "pause"}:
                await self._ipc("set_property", "pause", action == "pause")
            elif self.source == "files":
                await self._ipc({"next": "playlist-next", "previous": "playlist-prev"}[action])
            return None

    async def play_album(self, album_id):
        if self.source == "qobuz" and not self.busy:
            async with self._lock:
                if self.source == "qobuz":
                    await self.proxy.play_album(album_id)
                    return
        await self.select("qobuz", album_id=album_id)

    async def close(self):
        async with self._lock:
            await self._stop_local()
            if self._proxy_stopped:
                await self._restore_proxy(wait_ready=False)
