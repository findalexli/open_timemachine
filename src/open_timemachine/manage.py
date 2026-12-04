"""Administrative commands; schema setup is an explicit deployment operation."""

import argparse
import gzip
import json
import time

from .backend import Backend
from .config import Settings
from .jobs import JobQueue


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    sub.add_parser("stats")
    sync = sub.add_parser("sync-index")
    sync.add_argument("--limit", type=int, default=100)
    enqueue = sub.add_parser("enqueue")
    enqueue.add_argument("warc_path")
    retry = sub.add_parser("retry-job")
    retry.add_argument("job_id")
    batch = sub.add_parser("enqueue-manifest")
    batch.add_argument("path", help="Local Common Crawl warc.paths[.gz] manifest")
    batch.add_argument("--limit", type=int, required=True, help="Explicit maximum jobs to enqueue")
    args = parser.parse_args()
    settings = Settings.from_env()
    backend, queue = Backend(settings), JobQueue(settings)
    try:
        if args.command == "init":
            for attempt in range(30):
                try:
                    backend.initialize()
                    queue.initialize()
                    break
                except Exception:
                    if attempt == 29:
                        raise
                    time.sleep(2)
            result = {"initialized": True}
        elif args.command == "stats":
            result = backend.stats()
        elif args.command == "sync-index":
            result = {"indexed_urls": backend.sync_index(args.limit)}
        elif args.command == "retry-job":
            result = queue.retry_failed(args.job_id)
            if result is None:
                parser.error("unknown job")
        elif args.command == "enqueue":
            result = queue.enqueue(args.warc_path)
        else:
            if args.limit < 1:
                parser.error("--limit must be positive")
            opener = gzip.open if args.path.endswith(".gz") else open
            count = 0
            with opener(args.path, "rt") as stream:
                for line in stream:
                    if not line.strip():
                        continue
                    queue.enqueue(line.strip())
                    count += 1
                    if count >= args.limit:
                        break
            result = {"enqueued": count}
        print(json.dumps(result, default=str, indent=2))
    finally:
        backend.close()
        if hasattr(queue, "close"):
            queue.close()


if __name__ == "__main__":
    main()
