import pytest

from qobuz_pi_control.config import PlaybackConfig
from qobuz_pi_control.playback import Playback
from qobuz_pi_control.source_menu import SourceMenu


class Proxy:
    async def status(self):
        return {"status": "paused"}


async def test_failed_mpv_start_restores_proxy(monkeypatch):
    player = Playback(Proxy(), PlaybackConfig())
    commands = []

    async def systemctl(*args):
        commands.append(args[0])
        return b"inactive"

    async def spawn(*args, **kwargs):
        raise FileNotFoundError("mpv")

    monkeypatch.setattr(player, "_systemctl", systemctl)
    monkeypatch.setattr("qobuz_pi_control.playback.asyncio.create_subprocess_exec", spawn)

    await player.select("radio", "Station", ("https://example.com/radio",))

    assert commands == ["stop", "show", "start"]
    assert player.source == "qobuz"
    assert (await player.status())["error"] == "Playback failed"
    assert player._directory is None


async def test_mpv_is_reaped_before_restarting_proxy(monkeypatch):
    player = Playback(Proxy(), PlaybackConfig())
    events = []

    class Process:
        returncode = None

        def terminate(self):
            events.append("terminate")

        async def wait(self):
            self.returncode = 0
            events.append("exit")

    async def systemctl(*args):
        events.append(args[0])

    monkeypatch.setattr(player, "_systemctl", systemctl)
    player._process = Process()
    player.source = "files"

    await player.select("qobuz")

    assert events == ["terminate", "exit", "start"]
    assert player.source == "qobuz"


def test_browser_filters_and_sorts_music(tmp_path):
    root = tmp_path / "Lossless rerip"
    root.mkdir()
    (root / "Disc 2").mkdir()
    for name in ("02.flac", "01.FLAC", "cover.jpg"):
        (root / name).touch()
    menu = SourceMenu(PlaybackConfig(music_root=str(root)))

    _, _, entries = menu.list_folder()

    assert [entry[0] for entry in entries] == ["Disc 2/", "01.FLAC", "02.flac"]
    with pytest.raises(ValueError, match="outside"):
        menu.list_folder(tmp_path)
