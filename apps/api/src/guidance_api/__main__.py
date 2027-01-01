"""``python -m guidance_api public|private|library [--host H] [--port P]``,
``openapi --service S`` or ``staff create|disable`` (library staff accounts, run on the server).
"""

import argparse
import sys
from pathlib import Path
from typing import cast

import uvicorn
from guidance_core import get_settings

from guidance_api.openapi_export import SERVICES, Service, export_json, write

PORTS = {"public": 8000, "private": 8001, "library": 8002}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="guidance_api")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in PORTS:
        run = sub.add_parser(name, help=f"serve the {name} app")
        run.add_argument("--host", default="127.0.0.1")
        run.add_argument("--port", type=int, default=None)
    spec = sub.add_parser("openapi", help="print the OpenAPI document (it is never served)")
    spec.add_argument("--service", choices=SERVICES, required=True)
    spec.add_argument("--out", type=Path, default=None, help="write here instead of stdout")
    staff = sub.add_parser("staff", help="manage library staff accounts (owner database role)")
    action = staff.add_subparsers(dest="action", required=True)
    create = action.add_parser("create", help="create an account; asks for the password")
    create.add_argument("--username", required=True)
    create.add_argument("--display-name", required=True, help="the named person")
    create.add_argument("--role", choices=("preparer", "approver", "admin"), required=True)
    disable = action.add_parser("disable", help="disable an account and end its sessions")
    disable.add_argument("--username", required=True)
    args = parser.parse_args(argv)

    if args.command == "staff":
        from guidance_api.library_staff import run

        run(args)
        return

    if args.command == "openapi":
        service = cast(Service, args.service)
        if args.out is not None:
            write(service, args.out)
        else:
            sys.stdout.reconfigure(encoding="utf-8", newline="\n")  # type: ignore[union-attr]
            sys.stdout.write(export_json(service))
        return
    if args.command == "library":  # fail now, not on the first upload
        from guidance_api.library_runtime import checked_blob_dir

        checked_blob_dir(get_settings().blob_dir)
    port = args.port or PORTS[args.command]
    uvicorn.run(f"guidance_api.{args.command}_app:app", host=args.host, port=port)


if __name__ == "__main__":
    main()
