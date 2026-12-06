"""Stream Deck transport controls with live Qobuz playback feedback and artwork."""

from __future__ import annotations

import asyncio
from io import BytesIO
import logging
from pathlib import Path
import re

import aiohttp

from .config import StreamDeckConfig
from .artwork import (
    PERIPHERAL_ACTIONS, _artwork_tiles, _label_image, _page_indicator,
    _transport_image, peripheral_glyph, peripheral_tile,
)
from .spectrum import Spectrum, render_canvas
from .pcm_receiver import receive_spectrum
from .display import TileDisplay, slice_tiles

logger = logging.getLogger(__name__)

# Stream Deck Original: 5 columns x 3 rows.
# Experimental 5x3 full-deck artwork mosaic. Keys 0/1/2 still control playback.
KEY_ACTIONS = {0: "previous", 1: "toggle", 2: "next"}
ART_KEYS = tuple(range(15))
# Virtual pixels of physical space between adjacent LCDs; tune to your device.


def _alsa_sample_rate_khz() -> str | None:
    """Read the active USB DAC playback rate from ALSA's negotiated hw_params."""
    # The DAC has appeared as card 3, but card numbers can change after reboot.
    for pcm in sorted(Path("/proc/asound").glob("card*/pcm*p/sub*/hw_params")):
        try:
            params = pcm.read_text()
            if "closed" in params:
                continue
            rate = re.search(r"^rate:\s*(\d+)", params, re.MULTILINE)
            if rate:
                hz = int(rate.group(1))
                if 8000 <= hz <= 384000:
                    return f"{hz / 1000:g}"
        except OSError:
            continue
    return None


async def _download_artwork(http: aiohttp.ClientSession, url: str):
    """Download a complete cover; leave the current image intact on failure."""
    for attempt in range(2):
        try:
            async with http.get(url) as response:
                response.raise_for_status()
                if int(response.headers.get("Content-Length", 0)) > 4_000_000:
                    raise ValueError("Artwork exceeds 4 MB")
                data = await response.read()
                if len(data) > 4_000_000:
                    raise ValueError("Artwork exceeds 4 MB")
            from PIL import Image
            with Image.open(BytesIO(data)) as source:
                source.load()
            return data
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Artwork attempt %d failed: %s", attempt + 1, url, exc_info=True)
    return None

async def run_streamdeck(config: StreamDeckConfig, dispatch, get_status, ir_enabled: bool = False, play_album=None, home_assistant=None, playback=None) -> None:
    try:
        from StreamDeck.DeviceManager import DeviceManager
    except ImportError as exc:
        raise RuntimeError(
            "Stream Deck support is not installed; run: uv sync --extra streamdeck"
        ) from exc

    decks = DeviceManager().enumerate()
    if not decks:
        raise RuntimeError("No Stream Deck found")

    deck = decks[0]
    deck.open()
    deck.reset()
    deck.set_brightness(max(0, min(config.brightness, 100)))
    display = TileDisplay(deck)
    logger.info("Stream Deck: %s (spectrum target %.1f FPS)",
                deck.get_serial_number(), config.spectrum_fps)

    rendered: dict[int, str] = {}

    def show(key: int, label: str) -> None:
        if key >= deck.key_count() or rendered.get(key) == label:
            return
        deck.set_key_image(key, _label_image(deck, label))
        rendered[key] = label

    for key, label in {0: "PREV", 2: "NEXT", 5: "IDLE"}.items():
        show(key, label)

    loop = asyncio.get_running_loop()
    from .recents import AlbumKeyPresses, RecentAlbums, render_recents
    recents = RecentAlbums()
    recent_artwork = {}
    recent_art_retry = {}
    recent_keys = {}
    launching_album = False
    display_mode = 0
    display_revision = 0
    spectrum = Spectrum(bands=config.spectrum_bands)
    pcm_latest: dict = {}
    spectrum_delay_ms = config.spectrum_delay_ms
    logger.info("Spectrum additional display delay: %.0f ms", spectrum_delay_ms)

    def toggle_display() -> None:
        nonlocal display_mode, display_revision, last_render_state
        album_presses.cancel()
        light_presses.cancel()
        display_mode = (display_mode + 1) % (5 if play_album is not None else 4)
        display_revision += 1
        last_render_state = None
        display.invalidate()
        logger.info("Stream Deck display mode: %s",
                    ("artwork + all info", "artwork + title",
                     "spectrum + title", "spectrum only", "recent albums")[display_mode])

    key_actions = {
        key: action for key, action in config.buttons.items()
        if (ir_enabled or action not in {"volume_down", "volume_up"})
        and (playback is not None or action != "sources")
    }

    async def launch_album(album_id):
        nonlocal launching_album
        if launching_album:
            return
        launching_album = True
        try:
            await play_album(album_id)
        except Exception:
            logger.exception("Could not launch recent album %s", album_id)
        finally:
            launching_album = False

    album_presses = AlbumKeyPresses(
        loop, lambda album_id: asyncio.create_task(launch_album(album_id)),
        recents.toggle_pin, config.album_hold_seconds,
    )

    from .light_presses import LightKeyPresses
    light_presses = LightKeyPresses(
        dispatch,
        home_assistant.hold_seconds if home_assistant else 0.7,
        home_assistant.repeat_seconds if home_assistant else 0.3,
    )

    from .source_menu import PAGE_SIZE, SourceMenu

    source_player = playback
    menu = SourceMenu(source_player.config) if source_player else None
    menu_task = None
    source_revision = -1
    last_labels = None
    source_tiles = {key: _label_image(deck, "SOURCES") for key, action in key_actions.items()
                    if menu is not None and action == "sources"}

    peripheral_tiles = {
        key: peripheral_tile(deck, action) for key, action in key_actions.items()
        if menu is not None and action in PERIPHERAL_ACTIONS
    }

    def show_tiles(tiles, *, native=False):
        if not native and not source_tiles:
            display.show(tiles)
            return
        if not native:
            from StreamDeck.ImageHelpers import PILHelper
            tiles = [PILHelper.to_native_format(deck, tile.convert("RGB")) for tile in tiles]
        for key, tile in source_tiles.items():
            tiles[key] = tile
        display.show_native(tiles)

    def change_menu(view=""):
        nonlocal last_render_state
        album_presses.cancel()
        light_presses.cancel()
        menu.open(view)
        last_render_state = None
        rendered.clear()
        display.invalidate()

    async def browse(folder=None):
        change_menu("loading")
        try:
            menu.root, menu.folder, menu.entries = await asyncio.to_thread(menu.list_folder, folder)
        except (OSError, ValueError):
            logger.warning("Could not list the music folder", exc_info=True)
            menu.root = menu.folder = None
            menu.entries = []
            menu.message = "Unavailable"
        menu.view = "files"

    def menu_key(key):
        nonlocal menu_task
        if menu.view == "loading":
            return
        if key == 14:
            change_menu("" if menu.view == "sources" else "sources")
        elif menu.view == "sources":
            if key == 0:
                change_menu()
                menu_task = asyncio.create_task(playback.select("qobuz"))
            elif key == 1:
                change_menu("radio")
            elif key == 2:
                menu_task = asyncio.create_task(browse())
        elif key == 10 and menu.page:
            menu.page -= 1
        elif key == 12 and (menu.page + 1) * PAGE_SIZE < len(menu.entries):
            menu.page += 1
        elif key == 13 and menu.view == "files" and menu.folder != menu.root:
            menu_task = asyncio.create_task(browse(menu.folder.parent))
        elif 0 <= key < PAGE_SIZE:
            index = menu.page * PAGE_SIZE + key
            if index >= len(menu.entries):
                return
            entry = menu.entries[index]
            if menu.view == "radio":
                change_menu()
                menu_task = asyncio.create_task(playback.select("radio", entry[0], (entry[1],)))
            elif entry[2]:
                menu_task = asyncio.create_task(browse(entry[1]))
            else:
                tracks = tuple(str(path) for _, path, folder in menu.entries[index:] if not folder)
                change_menu()
                menu_task = asyncio.create_task(playback.select("files", entry[0], tracks))

    def handle_key(key, state):
        # Resolve the key and page on the event loop, never the USB callback thread.
        if not state:
            album_presses.release(key)
            light_presses.release(key)
            return
        if menu is not None:
            if menu_task is not None and not menu_task.done():
                # A switch or directory scan already owns this menu.
                if menu.view or key_actions.get(key) == "sources":
                    return
            if menu.view:
                if key_actions.get(key) == "sources" and menu.view == "sources":
                    change_menu()
                else:
                    menu_key(key)
                return
            if key_actions.get(key) == "sources":
                change_menu("sources")
                return
        if key_actions.get(key) == "display":
            toggle_display()
        elif display_mode == 4 and (source_player is None or source_player.source == "qobuz"):
            album_id = recent_keys.get(key)
            if album_id:
                album_presses.press(key, album_id)
        elif action := key_actions.get(key):
            if home_assistant and home_assistant.enabled and action in {"light_down", "light_up"}:
                light_presses.press(key, action)
            else:
                asyncio.create_task(dispatch(action))

    def on_key_change(_deck, key: int, state: bool) -> None:
        loop.call_soon_threadsafe(handle_key, key, state)

    deck.set_key_callback(on_key_change)

    artwork_bytes = None
    last_art_url = None
    failed_art_retry_at = 0.0
    last_render_state = None
    title_started_at = loop.time()
    last_title = None
    last_now_playing = {}

    # Network polling never waits on Stream Deck USB transfers. Rendering uses the
    # most recently published status, including while artwork is downloading.
    latest_status: dict = {}
    status_error = False
    last_render_state = None
    frame_count = 0
    frame_total_seconds = 0.0
    frame_max_seconds = 0.0
    frame_report_at = loop.time()

    async def poll_status() -> None:
        nonlocal artwork_bytes, last_art_url, failed_art_retry_at, last_now_playing, latest_status, status_error
        timeout = aiohttp.ClientTimeout(total=6)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            while True:
                try:
                    status = await get_status()
                    if status.get("source", "qobuz") == "qobuz":
                        recents.observe(status)
                    latest_status = status
                    status_error = False
                    if status.get("source", "qobuz") != "qobuz":
                        last_now_playing = {}
                        artwork_bytes = None
                        last_art_url = None
                    playback = status.get("status", "disconnected")
                    reported_now_playing = status.get("now_playing") or {}
                    # Keep complete metadata across transient track transitions.
                    if reported_now_playing.get("title"):
                        last_now_playing = reported_now_playing
                    now_playing = reported_now_playing or last_now_playing
                    playing = playback == "playing"
                    art_url = now_playing.get("album_art_url") or ""
                    now = loop.time()
                    if art_url and (art_url != last_art_url or now >= failed_art_retry_at):
                        data = await _download_artwork(http, art_url)
                        if data is not None:
                            artwork_bytes = data
                            last_art_url = art_url
                            failed_art_retry_at = float("inf")
                        else:
                            last_art_url = art_url
                            failed_art_retry_at = now + 30.0
                    # Missing artwork URLs are transient during track changes.
                    # Never clear the current cover while waiting for the next.

                except asyncio.CancelledError:
                    raise
                except Exception:
                    status_error = True
                    logger.warning("Could not poll Qobuz status", exc_info=True)
                await asyncio.sleep(0.3)

    async def poll_recent_artwork():
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as http:
            while True:
                if display_mode == 4:
                    for item in list(recents.items[:15]):
                        url = item.get("album_art_url")
                        if url and url not in recent_artwork and loop.time() >= recent_art_retry.get(url, 0):
                            data = await _download_artwork(http, url)
                            if data is not None:
                                recent_artwork[url] = data
                            else:
                                recent_art_retry[url] = loop.time() + 30
                    # Bound the in-memory artwork cache to the saved history.
                    keep = {item.get("album_art_url") for item in recents.items[:15]}
                    for url in list(recent_artwork):
                        if url not in keep:
                            del recent_artwork[url]
                await asyncio.sleep(0.5)

    async def render_feedback() -> None:
        nonlocal last_render_state, title_started_at, last_title
        nonlocal frame_count, frame_total_seconds, frame_max_seconds, frame_report_at
        nonlocal source_revision, spectrum, last_labels
        # Yield between frames; status polling runs as a separate coroutine.
        while True:
            frame_started = loop.time()
            try:
                status = latest_status
                if source_player is not None:
                    if source_revision != source_player.revision:
                        source_revision = source_player.revision
                        pcm_latest.clear()
                        spectrum = Spectrum(bands=config.spectrum_bands)
                        display.invalidate()
                        rendered.clear()
                        last_render_state = None
                    if source_player.busy:
                        status = {"source": "switching", "status": "starting"}
                    elif status.get("source") != source_player.source:
                        status = {"source": source_player.source, "status": "starting",
                                  "error": source_player.error}
                    source = status.get("source", "qobuz")
                    if menu.view or source != "qobuz" or status.get("error"):
                        if menu.view:
                            labels = menu.labels()
                        else:
                            labels = {
                                5: status.get("error") or status.get("status", "").upper(),
                                6: (status.get("now_playing") or {}).get("title", ""),
                                7: source.upper(),
                            }
                            controls = {"sources": "SOURCES", "previous": "PREV", "next": "NEXT",
                                        "play": "PLAY", "pause": "PAUSE",
                                        "toggle": "PAUSE" if status.get("status") == "playing" else "PLAY"}
                            labels.update({key: controls[action] for key, action in key_actions.items()
                                           if action in controls})
                        label_state = (menu.view, labels)
                        if label_state != last_labels:
                            tiles = [_label_image(deck, labels.get(key, "")) for key in range(15)]
                            if not menu.view:
                                for key, tile in peripheral_tiles.items():
                                    tiles[key] = tile
                            await asyncio.to_thread(display.show_native, tiles)
                            last_labels = label_state
                        rendered.clear()
                        last_render_state = None
                        await asyncio.sleep(0.1)
                        continue
                if last_labels is not None:
                    display.invalidate()
                    rendered.clear()
                    for key in range(deck.key_count()):
                        show(key, "")
                    last_labels = None
                playback = status.get("status", "disconnected")
                now_playing = status.get("now_playing") or last_now_playing
                playing = playback == "playing"
                metadata = tuple(str(now_playing.get(field) or "")
                                 for field in ("artist", "album", "title"))
                marquee_text = " ".join(part for part in
                                           (metadata[2], metadata[1]) if part)
                display_metadata = (metadata[0], metadata[1], marquee_text)
                if marquee_text != last_title:
                    last_title = marquee_text
                    title_started_at = loop.time()
                words = marquee_text.split()
                title_offset = 0
                if len(words) > 5:
                    # Hold the opening five words for 3 seconds before scrolling.
                    elapsed = max(0.0, loop.time() - title_started_at)
                    last_offset = len(words) - 5
                    step_seconds = 0.5
                    initial_hold_seconds = 3.0
                    end_hold_seconds = 3.0
                    cycle = (initial_hold_seconds
                             + last_offset * step_seconds
                             + end_hold_seconds)
                    phase = elapsed % cycle
                    if phase >= initial_hold_seconds:
                        title_offset = min(
                            last_offset,
                            1 + int((phase - initial_hold_seconds) / step_seconds),
                        )
                duration = now_playing.get("duration_seconds")
                position = now_playing.get("position_seconds")
                remaining = None
                if duration is not None and position is not None and float(duration) > 0:
                    duration = float(duration)
                    position = max(0.0, min(float(position), duration))
                    seconds = max(0, int(duration - position + 0.999))
                    remaining = (f"{seconds // 3600:02d}:"
                                 f"{(seconds // 60) % 60:02d}:{seconds % 60:02d}")
                # Qobuz metadata quality, not an ALSA-confirmed output format.
                quality = str(now_playing.get("quality") or "")
                # Example: "FLAC Hi-Res (up to 24-bit/96kHz)" -> "24/96".
                # This is Qobuz's advertised quality, not verified ALSA PCM.
                bit_match = re.search(
                    r"(16|24|32)\s*(?:-?bit|bits?)?\s*/\s*"
                    r"(44\.1|48|88\.2|96|176\.4|192|352\.8|384)\s*(?:kHz)?",
                    quality, re.IGNORECASE,
                )
                advertised_bits = bit_match.group(1) if bit_match else ""
                actual_rate = _alsa_sample_rate_khz() if playing else None
                quality = (f"{advertised_bits}/{actual_rate}" if advertised_bits and actual_rate
                           else f"{advertised_bits}/{bit_match.group(2)}" if bit_match
                           else "")
                if display_mode == 4:
                    available = [key for key in range(15) if key_actions.get(key) != "display"]
                    # Resolve keys from the same album snapshot used for this frame.
                    items = list(recents.items[:len(available)])
                    recent_keys.clear()
                    recent_keys.update({key: item["album_id"] for key, item in zip(available, items)})
                    tiles = render_recents(deck.key_image_format()["size"], items,
                                           recent_artwork, key_actions)
                    await asyncio.to_thread(show_tiles, tiles)
                    last_render_state = None
                elif display_mode >= 2:
                    # Render the latest real PCM FFT, or silence when unavailable.
                    from PIL import Image, ImageDraw, ImageFont
                    from StreamDeck.ImageHelpers import PILHelper
                    # Display analysed PCM after the configured receiver-side delay.
                    queue = pcm_latest.get("queue", [])
                    due = None
                    target_time = loop.time() - spectrum_delay_ms / 1000.0
                    while queue and queue[0][0] <= target_time:
                        due = queue.pop(0)[1]
                    if due is not None:
                        pcm_latest["display_bands"] = due
                        pcm_latest["display_at"] = loop.time()
                    fresh = loop.time() - pcm_latest.get("display_at", -1e9) < 0.3
                    levels = pcm_latest.get("display_bands") if fresh and playing else None
                    # Scale visual height only; the decoded audio and FFT stay unchanged.
                    targets = ([min(1.0, value * config.spectrum_gain) for value in levels]
                               if levels is not None else [0.0] * len(spectrum.levels))
                    spectrum.update(targets)
                    canvas = render_canvas(spectrum, deck.key_image_format()["size"], palette=config.spectrum_palette)
                    if display_mode == 2:
                        # Put the five-key marquee on the top row in spectrum mode.
                        # Artwork layouts retain their middle-row marquee.
                        kw, kh = deck.key_image_format()["size"]
                        gap = 30
                        band_y = 0
                        overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
                        draw = ImageDraw.Draw(overlay)
                        draw.rounded_rectangle(
                            (0, band_y + 12, canvas.width, band_y + kh - 8),
                            radius=10, fill=(0, 0, 0, 155))
                        visible = words[title_offset:title_offset + 5]
                        start_col = (5 - len(visible)) // 2 if len(words) <= 5 else 0
                        for slot, word in enumerate(visible):
                            col = start_col + slot
                            x = col * (kw + gap)
                            if title_offset + slot >= len(metadata[2].split()):
                                # Match the album tint used by the artwork marquee.
                                draw.rounded_rectangle(
                                    (x + 2, band_y + 12, x + kw - 2, band_y + kh - 8),
                                    radius=7, fill=(24, 54, 88, 175),
                                )
                            font = None
                            for size in range(19, 5, -1):
                                candidate = ImageFont.truetype("DejaVuSans.ttf", size)
                                bounds = draw.textbbox((0, 0), word, font=candidate)
                                if bounds[2] - bounds[0] <= kw - 12:
                                    font = candidate
                                    break
                            if font is None:
                                font = ImageFont.truetype("DejaVuSans.ttf", 6)
                            # Truncate only extreme words that cannot fit at 6pt.
                            fitted = word
                            while fitted and draw.textbbox((0, 0), fitted, font=font)[2] > kw - 12:
                                fitted = fitted[:-1]
                            color = ((160, 220, 255, 255)
                                     if title_offset + slot >= len(metadata[2].split())
                                     else (255, 255, 255, 255))
                            draw.text((x + kw // 2, band_y + kh // 2),
                                      fitted, font=font, anchor="mm", fill=color)
                        # Volume controls on page 3 follow the configured key positions.
                        for key, action in key_actions.items():
                            if action not in PERIPHERAL_ACTIONS:
                                continue
                            cx = (key % 5) * (kw + gap) + kw // 2
                            cy = (key // 5) * (kh + gap) + kh // 2
                            draw.ellipse((cx - 25, cy - 25, cx + 25, cy + 25),
                                         fill=(0, 0, 0, 115))
                            glyph = peripheral_glyph(action)
                            overlay.alpha_composite(glyph, (cx - 24, cy - 24))
                        canvas = Image.alpha_composite(canvas.convert("RGBA"), overlay).convert("RGB")
                    canvas = _page_indicator(canvas, deck.key_image_format()["size"], key_actions)
                    await asyncio.to_thread(show_tiles, slice_tiles(canvas, deck.key_image_format()["size"]))
                    last_render_state = None
                elif artwork_bytes is not None:
                    show_overlays = display_mode == 0
                    state = (last_art_url, playing, display_metadata, remaining, quality, display_revision, title_offset)
                    if state != last_render_state:
                        tiles = _artwork_tiles(deck, artwork_bytes, playing, display_metadata,
                                               remaining, None, quality, show_overlays, title_offset, len(metadata[2].split()), control_actions=key_actions)
                        await asyncio.to_thread(show_tiles, tiles, native=True)
                        last_render_state = state
                else:
                    from PIL import Image
                    from StreamDeck.ImageHelpers import PILHelper
                    size = deck.key_image_format()["size"]
                    for key, action in key_actions.items():
                        if action == "sources" and menu is not None:
                            show(key, "SOURCES")
                        if action == "display":
                            # Use a one-key canvas while offline or without artwork.
                            image = _page_indicator(Image.new("RGB", size), size, {0: "display"})
                            deck.set_key_image(key, PILHelper.to_native_format(deck, image))
                    show(0, "PREV")
                    show(2, "NEXT")
                    show(5, playback.upper())
                    show(6, str(now_playing.get("title") or "")[:16])
                    show(7, str(now_playing.get("artist") or "")[:16])
                    deck.set_key_image(1, _transport_image(deck, playing))
                    for key, action in key_actions.items():
                        if action in {"light_down", "light_up"}:
                            from .light_icons import light_icon
                            from StreamDeck.ImageHelpers import PILHelper
                            image = PILHelper.create_image(deck)
                            glyph = light_icon(action == "light_up")
                            image.paste(glyph, ((image.width - 48) // 2, (image.height - 48) // 2), glyph)
                            deck.set_key_image(key, PILHelper.to_native_format(deck, image))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Could not render Stream Deck feedback", exc_info=True)
                if artwork_bytes is None and status_error:
                    show(5, "OFFLINE")
            elapsed = loop.time() - frame_started
            frame_count += 1
            frame_total_seconds += elapsed
            frame_max_seconds = max(frame_max_seconds, elapsed)
            if loop.time() - frame_report_at >= 10.0:
                window = loop.time() - frame_report_at
                logger.info("Stream Deck render: %.1f FPS, mean %.1f ms, max %.1f ms, %s mode",
                            frame_count / window, frame_total_seconds / frame_count * 1000,
                            frame_max_seconds * 1000, display_mode)
                frame_report_at = loop.time()
                frame_count = 0
                frame_total_seconds = 0.0
                frame_max_seconds = 0.0
            target = 1 / config.spectrum_fps if display_mode in (2, 3) else 0.2
            await asyncio.sleep(max(0, target - elapsed))

    receiver_task = asyncio.create_task(receive_spectrum(pcm_latest, bands=config.spectrum_bands))
    poll_task = asyncio.create_task(poll_status())
    recents_task = asyncio.create_task(poll_recent_artwork())
    feedback_task = asyncio.create_task(render_feedback())
    try:
        await asyncio.Event().wait()
    finally:
        if menu_task is not None:
            if menu.view == "loading":
                menu_task.cancel()
            await asyncio.gather(menu_task, return_exceptions=True)
        album_presses.cancel()
        await light_presses.close()
        recents_task.cancel()
        feedback_task.cancel()
        poll_task.cancel()
        receiver_task.cancel()
        await asyncio.gather(recents_task, feedback_task, poll_task, receiver_task, return_exceptions=True)
        deck.reset()
        deck.close()

