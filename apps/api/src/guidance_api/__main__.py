"""``python -m guidance_api public|private [--host H] [--port P]``."""

import argparse

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(prog="guidance_api")
    parser.add_argument("service", choices=["public", "private"])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()
    port = args.port or (8000 if args.service == "public" else 8001)
    uvicorn.run(f"guidance_api.{args.service}_app:app", host=args.host, port=port)


if __name__ == "__main__":
    main()
