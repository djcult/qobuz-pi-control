from pathlib import Path

from qobuz_pi_control.config import load_config


def test_load_config(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text(
        """
[qobuz_proxy]
base_url = "http://pi:8689"
speaker_id = "living-room"

[flirc]
enabled = true
play_pause = "KEY_F20"
next = "KEY_F21"

[streamdeck]
enabled = false
brightness = 42
spectrum_delay_ms = 250
spectrum_gain = 1.8
spectrum_bands = 32
album_hold_seconds = 1.2
"""
    )
    config = load_config(path)
    assert config.proxy.base_url == "http://pi:8689"
    assert config.proxy.speaker_id == "living-room"
    assert config.flirc.mappings == {"KEY_F20": "toggle", "KEY_F21": "next"}
    assert config.streamdeck.enabled is False
    assert config.streamdeck.brightness == 42
    assert config.streamdeck.spectrum_delay_ms == 250
    assert config.streamdeck.spectrum_gain == 1.8
    assert config.streamdeck.spectrum_bands == 32
    assert config.streamdeck.album_hold_seconds == 1.2


def test_spectrum_delay_defaults_and_validation(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text("[streamdeck]\n")
    assert load_config(path).streamdeck.spectrum_delay_ms == 150
    assert load_config(path).streamdeck.spectrum_gain == 1.4
    assert load_config(path).streamdeck.spectrum_bands == 64
    assert load_config(path).streamdeck.album_hold_seconds == 0.7
    path.write_text("[streamdeck]\nspectrum_delay_ms = -1\n")
    import pytest
    with pytest.raises(ValueError, match="spectrum_delay_ms"):
        load_config(path)
    path.write_text("[streamdeck]\\nspectrum_gain = 0\\n".replace("\\n", "\n"))
    with pytest.raises(ValueError, match="spectrum_gain"):
        load_config(path)


def test_spectrum_band_validation(tmp_path: Path):
    import pytest
    path = tmp_path / "config.toml"
    for bands in (1, 16, 32, 48, 64, 80, 96, 128, 256):
        path.write_text(f"[streamdeck]\nspectrum_bands = {bands}\n")
        assert load_config(path).streamdeck.spectrum_bands == bands
    for value in ("0", "-1", "257", "48.5", "true", '"48"'):
        path.write_text(f"[streamdeck]\nspectrum_bands = {value}\n")
        with pytest.raises(ValueError, match="spectrum_bands"):
            load_config(path)


def test_album_hold_validation(tmp_path: Path):
    import pytest
    path = tmp_path / "config.toml"
    for value in ("0.2", "6", "nan", "inf"):
        path.write_text(f"[streamdeck]\nalbum_hold_seconds = {value}\n")
        with pytest.raises(ValueError, match="album_hold_seconds"):
            load_config(path)


def test_playback_adds_source_key_to_default_buttons(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text("[playback]\nenabled = true\n", encoding="utf-8")
    assert load_config(config).streamdeck.buttons[9] == "sources"

    config.write_text(
        '[playback]\nenabled = true\n[streamdeck.buttons]\n"9" = "display"\n',
        encoding="utf-8",
    )
    assert load_config(config).streamdeck.buttons == {9: "display"}
