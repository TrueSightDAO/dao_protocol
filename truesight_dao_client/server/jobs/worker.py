"""``truesight-dao-worker``: the RQ worker for Edgar's job queue (KAN-293).

Runs ``native`` then ``default`` with the scheduler on (delayed retries need it).
Deployed as ``deploy/truesight-dao-worker.service``.
"""

from __future__ import annotations

import logging

from . import queue


def main() -> None:
    from rq import Queue, Worker

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    conn = queue.connection()
    queues = [Queue(name, connection=conn) for name in queue.QUEUES]
    Worker(queues, connection=conn).work(with_scheduler=True)


if __name__ == "__main__":  # pragma: no cover
    main()
