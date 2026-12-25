import logging

from guidance_ingestion.testing import fake_policy_pdf
from guidance_worker import NeverBusy, run_once
from guidance_worker.loop import _embed, wait_while_busy
from worker_fakes import Harness


class ScriptedProbe:
    """Reports busy for the first ``busy_for`` checks, then idle."""

    def __init__(self, busy_for: int) -> None:
        self.busy_for, self.calls = busy_for, 0

    async def busy(self) -> bool:
        self.calls += 1
        return self.calls <= self.busy_for


class BrokenProbe:
    async def busy(self) -> bool:
        raise RuntimeError("probe down")


def _harness(tmp_path, probe, sleeps, **kw):
    async def fake_sleep(s: float) -> None:
        sleeps.append(s)

    return Harness(tmp_path, gpu_probe=probe, sleep=fake_sleep, **kw)


async def test_idle_probe_does_not_wait(tmp_path):
    sleeps: list[float] = []
    h = _harness(tmp_path, ScriptedProbe(0), sleeps)
    assert await wait_while_busy(h.deps) == 0.0
    assert sleeps == []


async def test_waits_while_busy_then_proceeds(tmp_path):
    sleeps: list[float] = []
    h = _harness(tmp_path, ScriptedProbe(3), sleeps, busy_poll_s=0.5)
    assert await wait_while_busy(h.deps) == 1.5
    assert sleeps == [0.5, 0.5, 0.5]


async def test_wait_is_bounded(tmp_path):
    sleeps: list[float] = []
    h = _harness(tmp_path, ScriptedProbe(10_000), sleeps, busy_poll_s=1.0, busy_wait_max_s=5.0)
    assert await wait_while_busy(h.deps) == 5.0
    assert len(sleeps) == 5


async def test_probe_failure_means_not_busy(tmp_path):
    sleeps: list[float] = []
    h = _harness(tmp_path, BrokenProbe(), sleeps)
    assert await wait_while_busy(h.deps) == 0.0 and sleeps == []


async def test_default_probe_is_never_busy(tmp_path):
    h = Harness(tmp_path)
    assert isinstance(h.deps.gpu_probe, NeverBusy)
    assert await wait_while_busy(h.deps) == 0.0


async def test_embed_checks_before_every_batch(tmp_path):
    sleeps: list[float] = []
    probe = ScriptedProbe(0)
    h = _harness(tmp_path, probe, sleeps, embed_batch=4)
    out = await _embed(h.deps, [f"c{i}" for i in range(10)])
    assert len(out) == 10 and [len(b) for b in h.gateway.embed_calls] == [4, 4, 2]
    assert probe.calls == 3


async def test_job_waits_before_extract_and_logs_seconds(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    sleeps: list[float] = []
    h = _harness(tmp_path, ScriptedProbe(2), sleeps)
    h.upload(fake_policy_pdf(1))
    assert await run_once(h.deps) is True
    assert h.docs.docs["doc1"]["status"] == "ready"
    assert sleeps  # waited at least once, then proceeded
    line = next(r.getMessage() for r in caplog.records if "ingest_done" in r.getMessage())
    assert "extract_s=" in line and "waited_s=" in line
