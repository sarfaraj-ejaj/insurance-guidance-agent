import asyncio

from guidance_core import configure_logging, get_settings

from guidance_worker.loop import build_deps, run_forever


def main() -> None:
    configure_logging(get_settings().log_level)
    asyncio.run(run_forever(build_deps()))


if __name__ == "__main__":
    main()
