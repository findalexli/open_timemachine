from __future__ import annotations

import argparse
import json
import os

from .core import Archive


def main():
    parser = argparse.ArgumentParser(description="Auditable historical web search")
    parser.add_argument("--db", default="data/archive.sqlite")
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("import-jsonl", "import-warc"):
        sub.add_parser(command).add_argument("path")
    cc = sub.add_parser("import-cc")
    cc.add_argument("--url", required=True)
    cc.add_argument("--index", required=True, help="e.g. CC-MAIN-2025-47")
    cc.add_argument("--as-of", required=True)
    cc.add_argument("--limit", type=int, default=5)
    sub.add_parser("freeze")
    for command, argument in (("search", "query"), ("fetch", "url")):
        p = sub.add_parser(command)
        p.add_argument(argument)
        p.add_argument("--as-of", required=True)
        p.add_argument("--snapshot")
        if command == "search":
            p.add_argument("-k", type=int, default=10)
    exp = sub.add_parser("export")
    exp.add_argument("path")
    exp.add_argument("--snapshot")
    serve = sub.add_parser("serve")
    serve.add_argument("--snapshot", required=True, help="pin corpus; run freeze first")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    archive = Archive(args.db)
    try:
        if args.command == "freeze":
            result = archive.freeze()
        elif args.command == "search":
            result = archive.search(args.query, args.as_of, k=args.k, snapshot=args.snapshot)
        elif args.command == "fetch":
            result = archive.fetch(args.url, args.as_of, snapshot=args.snapshot)
            if result is None:
                parser.exit(1, "no capture at or before cutoff\n")
        elif args.command == "export":
            result = {"exported": archive.export(args.path, args.snapshot)}
        elif args.command.startswith("import-"):
            from . import ingest

            if args.command == "import-cc":
                result = ingest.import_common_crawl(archive, args.url, args.index, args.as_of, args.limit)
            else:
                method = ingest.import_jsonl if args.command == "import-jsonl" else ingest.import_warc
                result = method(archive, args.path)
        elif args.command == "serve":
            import uvicorn

            from .api import create_app

            os.environ["CHRONICLE_DB"] = args.db
            uvicorn.run(create_app(args.db, args.snapshot), host=args.host, port=args.port)
            return
    except (ValueError, OSError) as exc:
        parser.exit(1, str(exc) + "\n")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if isinstance(result, dict) and result.get("rejected", 0):
        parser.exit(1, "import completed with rejected records; inspect errors above\n")


if __name__ == "__main__":
    main()
