"""qobuz-pi-control service entry point."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal

from .client import QobuzProxyClient
from .config import load_config
from .flirc import run_flirc
from .infrared import Infrared
from .litra import Litra
from .playback import Playback
from .home_assistant import HomeAssistantLight
from .streamdeck import run_streamdeck

logger = logging.getLogger(__name__)


async def run(config_path: str, no_flirc: bool = False, no_streamdeck: bool = False) -> None:
    config = load_config(config_path)

    async with QobuzProxyClient(
        config.proxy.base_url,
        config.proxy.speaker_id,
        config.proxy.timeout_seconds,
    ) as client, HomeAssistantLight(config.home_assistant) as office_light:

        infrared = Infrared(config.ir)
        litra = Litra()
        playback = Playback(client, config.playback) if config.playback.enabled else None

        async def dispatch(action: str) -> None:
            try:
                if action in {"office_light_down", "office_light_up"}:
                    await office_light.adjust(action == "office_light_up")
                    return
                if action in {"light_down", "light_up"}:
                    await litra.adjust(action == "light_up")
                    return
                if action in {"volume_down", "volume_up"}:
                    await infrared.send(action)
                    return
                player = playback if playback is not None else client
                result = await player.action(action)
                if result is None:
                    return
                logger.info(
                    "%s: %s (%s)",
                    action,
                    "accepted" if result.accepted else "rejected",
                    result.speaker.get("status", "unknown"),
                )
            except Exception:
                logger.exception("Control action failed: %s", action)

        tasks = []
        if config.ir.enabled:
            tasks.append(asyncio.create_task(infrared.receive(dispatch)))
        if config.flirc.enabled and not no_flirc:
            tasks.append(asyncio.create_task(run_flirc(config.flirc, dispatch)))
        if config.streamdeck.enabled and not no_streamdeck:
            tasks.append(asyncio.create_task(run_streamdeck(
                config.streamdeck, dispatch, playback.status if playback else client.status, config.ir.enabled,
                play_album=playback.play_album if playback else client.play_album,
                home_assistant=config.home_assistant, playback=playback,
            )))

        if not tasks:
            raise RuntimeError("No control adapters enabled")

        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if playback is not None:
                await playback.close()


async def _run_service(args) -> None:
    task = asyncio.create_task(run(args.config, args.no_flirc, args.no_streamdeck))
    loop = asyncio.get_running_loop()
    if os.name == "posix":
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        pass
    finally:
        if os.name == "posix":
            loop.remove_signal_handler(signal.SIGTERM)


def main() -> None:
    parser = argparse.ArgumentParser(description="Physical controls for qobuz-proxy")
    parser.add_argument("--config", default="config.toml")
    parser.add_argument("--no-flirc", action="store_true")
    parser.add_argument("--no-streamdeck", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    asyncio.run(_run_service(args))


if __name__ == "__main__":
    main()

