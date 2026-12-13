"""``python -m guidance_knowledge ingest <dir> [--dry-run]``."""

import argparse
import sys

from guidance_knowledge.chunking import chunk
from guidance_knowledge.sources import load_sources


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="guidance_knowledge")
    sub = p.add_subparsers(dest="cmd", required=True)
    ing = sub.add_parser("ingest", help="load, chunk and embed a source directory")
    ing.add_argument("directory")
    ing.add_argument("--dry-run", action="store_true", help="chunk and count; no embedding")
    args = p.parse_args(argv)

    docs = load_sources(args.directory)
    n_chunks = sum(len(chunk(d)) for d in docs)
    print(f"sources={len(docs)} chunks={n_chunks}")
    if args.dry_run:
        return 0
    print(
        "error: a PassageStore is required to ingest and none is wired yet "
        "(the Postgres store arrives in a later wave). Use --dry-run to check the sources.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
