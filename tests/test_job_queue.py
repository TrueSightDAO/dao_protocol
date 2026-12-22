"""KAN-293: the durable job queue -- off is today's path; on enqueues once, durably."""

from __future__ import annotations

import pytest

fakeredis = pytest.importorskip("fakeredis")
rq = pytest.importorskip("rq")

from truesight_dao_client.server.jobs import queue, worker  # noqa: E402
from truesight_dao_client.server.native.base import IntakeMeta  # noqa: E402


class FakeBackground:
    def __init__(self):
        self.tasks = []

    def add_task(self, func, *args, **kwargs):
        self.tasks.append((func, args, kwargs))


def probe(*args, **kwargs):  # importable target for enqueued jobs
    return (args, kwargs)


@pytest.fixture
def redis_conn(monkeypatch):
    conn = fakeredis.FakeStrictRedis()
    monkeypatch.setattr(queue, "connection", lambda: conn)
    return conn


def test_off_by_default_runs_in_background_tasks(monkeypatch):
    monkeypatch.delenv(queue.MODE_ENV, raising=False)
    bg = FakeBackground()
    assert queue.enabled() is False
    assert queue.submit(bg, probe, "t", 1, job_key="dispatch-x", k=2) == "background"
    assert bg.tasks == [(probe, ("t", 1), {"k": 2})]


def test_on_enqueues_one_durable_job_with_retries(monkeypatch, redis_conn):
    monkeypatch.setenv(queue.MODE_ENV, " ON ")
    bg = FakeBackground()
    assert queue.submit(bg, probe, "t", job_key="dispatch-u1", k=2) == "queued"
    assert bg.tasks == []
    job = rq.Queue(queue.NATIVE_QUEUE, connection=redis_conn).fetch_job("dispatch-u1")
    assert job.args == ("t",) and job.kwargs == {"k": 2}
    assert job.retries_left == len(queue.RETRY_INTERVALS)
    assert list(job.retry_intervals) == list(queue.RETRY_INTERVALS)
    assert job.failure_callback is queue.on_final_failure


def test_the_same_submission_pending_is_not_enqueued_twice(monkeypatch, redis_conn):
    monkeypatch.setenv(queue.MODE_ENV, "on")
    bg = FakeBackground()
    assert queue.submit(bg, probe, "t", job_key="dispatch-u2") == "queued"
    assert queue.submit(bg, probe, "t", job_key="dispatch-u2") == "duplicate"
    assert rq.Queue(queue.NATIVE_QUEUE, connection=redis_conn).count == 1


def test_a_finished_job_id_may_be_reused(monkeypatch, redis_conn):
    monkeypatch.setenv(queue.MODE_ENV, "on")
    bg = FakeBackground()
    queue.submit(bg, probe, "t", job_key="dispatch-u3")
    q = rq.Queue(queue.NATIVE_QUEUE, connection=redis_conn)
    rq.SimpleWorker([q], connection=redis_conn).work(burst=True)
    assert q.fetch_job("dispatch-u3").get_status() == "finished"
    assert queue.submit(bg, probe, "t", job_key="dispatch-u3") == "queued"


def test_redis_down_falls_back_to_background_tasks(monkeypatch):
    monkeypatch.setenv(queue.MODE_ENV, "on")

    def down():
        raise ConnectionError("redis unreachable")

    monkeypatch.setattr(queue, "connection", down)
    bg = FakeBackground()
    assert queue.submit(bg, probe, "t", job_key="dispatch-u4") == "background"
    assert bg.tasks == [(probe, ("t",), {})]


def test_job_id_is_deterministic():
    meta = IntakeMeta(text="t", update_id="Edgar_1", message_id="m")
    assert queue.job_id_for("anything", meta) == "dispatch-Edgar_1"
    assert queue.job_id_for("same text") == queue.job_id_for("same text")
    assert queue.job_id_for("same text").startswith("dispatch-sha256-")
    assert queue.job_id_for("a") != queue.job_id_for("b")
    assert queue.job_id_for(None) == queue.job_id_for("")
    odd = IntakeMeta(text="t", update_id="a:b c/d", message_id="m")
    assert queue.job_id_for("t", odd) == "dispatch-a_b_c_d"


def test_redis_url_default_and_override(monkeypatch):
    monkeypatch.delenv(queue.REDIS_URL_ENV, raising=False)
    assert queue.redis_url() == queue.DEFAULT_REDIS_URL
    monkeypatch.setenv(queue.REDIS_URL_ENV, "redis://127.0.0.1:6380/1")
    assert queue.redis_url() == "redis://127.0.0.1:6380/1"


def test_connection_is_built_from_the_url(monkeypatch):
    import redis

    seen = {}
    monkeypatch.setattr(
        redis.Redis, "from_url", classmethod(lambda cls, url, **k: seen.update(url=url) or "C")
    )
    monkeypatch.delenv(queue.REDIS_URL_ENV, raising=False)
    assert queue.connection() == "C"
    assert seen["url"] == queue.DEFAULT_REDIS_URL


def test_on_final_failure_reports(monkeypatch, caplog):
    from truesight_dao_client.server.native import runner

    reported = []
    monkeypatch.setattr(runner, "report", lambda exc, flow: reported.append((type(exc), flow)))

    class Job:
        id = "dispatch-u5"

    class Retrying:
        id = "dispatch-u5"
        retries_left = 1

    class Retrying2(Retrying):
        retries_left = 2

    queue.on_final_failure(Retrying(), None, ValueError, ValueError("first"), None)
    queue.on_final_failure(Retrying2(), None, ValueError, ValueError("first"), None)
    assert reported == [] and "1 retry left" in caplog.text and "2 retries left" in caplog.text
    queue.on_final_failure(Job(), None, ValueError, ValueError("boom"), None)
    queue.on_final_failure(Job(), None, "Abandoned", "worker died", None)
    assert reported == [(ValueError, "queue"), (RuntimeError, "queue")]
    assert "failed after all retries" in caplog.text


def test_a_failing_job_is_retried_then_lands_in_the_failed_registry(monkeypatch, redis_conn):
    monkeypatch.setenv(queue.MODE_ENV, "on")
    monkeypatch.setattr(queue, "RETRY_INTERVALS", (0,))
    from truesight_dao_client.server.native import runner

    calls = []
    monkeypatch.setattr(runner, "report", lambda exc, flow: calls.append(str(exc)))
    queue.submit(FakeBackground(), _always_fails, job_key="dispatch-u6")
    q = rq.Queue(queue.NATIVE_QUEUE, connection=redis_conn)
    w = rq.SimpleWorker([q], connection=redis_conn)
    w.work(burst=True)
    w.work(burst=True)
    assert q.fetch_job("dispatch-u6").get_status() == "failed"
    assert calls == ["handler blew up"]


def _always_fails():
    raise RuntimeError("handler blew up")


def test_worker_main_listens_on_both_queues(monkeypatch, redis_conn):
    seen = {}

    class FakeWorker:
        def __init__(self, queues, connection):
            seen["queues"] = [q.name for q in queues]

        def work(self, with_scheduler):
            seen["with_scheduler"] = with_scheduler

    monkeypatch.setattr(rq, "Worker", FakeWorker)
    worker.main()
    assert seen == {"queues": ["native", "default"], "with_scheduler": True}
