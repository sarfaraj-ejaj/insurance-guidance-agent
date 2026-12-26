"""``python -m guidance_api public|private [--host H] [--port P]`` or ``openapi --service S``."""

import argparse
import sys
from pathlib import Path
from typing import cast

import uvicorn

from guidance_api.openapi_export import SERVICES, Service, export_json, write


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="guidance_api")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("public", "private"):
        run = sub.add_parser(name, help=f"serve the {name} app")
        run.add_argument("--host", default="127.0.0.1")
        run.add_argument("--port", type=int, default=None)
    spec = sub.add_parser("openapi", help="print the OpenAPI document (it is never served)")
    spec.add_argument("--service", choices=SERVICES, required=True)
    spec.add_argument("--out", type=Path, default=None, help="write here instead of stdout")
    args = parser.parse_args(argv)

    if args.command == "openapi":
        service = cast(Service, args.service)
        if args.out is not None:
            write(service, args.out)
        else:
            sys.stdout.reconfigure(encoding="utf-8", newline="\n")  # type: ignore[union-attr]
            sys.stdout.write(export_json(service))
        return
    port = args.port or (8000 if args.command == "public" else 8001)
    uvicorn.run(f"guidance_api.{args.command}_app:app", host=args.host, port=port)


if __name__ == "__main__":
    main()
