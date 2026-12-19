"""The limited child process: clean environment, own group, limits, budgets, clean-up."""

import json
import os
import resource
import tempfile
import time
from pathlib import Path

from guidance_domain import PageQuality, TextSource
from guidance_ingestion import ExtractedDocument, PageText, Word
from guidance_ingestion.scan_fakes import fake_scan
from guidance_worker.isolation import bound, parse_isolated
from scan_support import CrashingOcr, HangingOcr, SlowOcr, is_running

PNG = "image/png"


def _report(data: bytes, content_type: str) -> ExtractedDocument:
    facts = {
        "env": sorted(os.environ),
        "environ_file": Path("/proc/self/environ").read_bytes().decode(),
        "leader": os.getpgid(0) == os.getpid(),
        "tmp": tempfile.gettempdir(),
        "mode": os.stat(tempfile.gettempdir()).st_mode & 0o777,
        "limits": [
            resource.getrlimit(r)[0]
            for r in (
                resource.RLIMIT_AS,
                resource.RLIMIT_CPU,
                resource.RLIMIT_FSIZE,
                resource.RLIMIT_NOFILE,
                resource.RLIMIT_CORE,
            )
        ],
    }
    return ExtractedDocument([PageText(1, json.dumps(facts))])


def test_child_is_isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("GUIDANCE_DATABASE_URL", "postgresql://SECRET-VALUE")
    out = parse_isolated(b"x", PNG, parse=_report, temp_root=str(tmp_path))
    assert out.kind == "ok" and out.doc is not None
    facts = json.loads(out.doc.pages[0].text)
    allowed = {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "OMP_THREAD_LIMIT", "TMPDIR"}
    assert set(facts["env"]) <= allowed | {"TESSDATA_PREFIX"}
    assert "SECRET-VALUE" not in facts["environ_file"]
    assert facts["leader"] is True
    assert facts["tmp"].startswith(str(tmp_path)) and facts["mode"] == 0o700
    memory, cpu, fsize, files, core = facts["limits"]
    assert memory == 1_536 * 1024 * 1024 and cpu == 600 and core == 0
    assert 20 * 1024 * 1024 <= fsize <= 128 * 1024 * 1024 and files <= 256
    assert list(tmp_path.iterdir()) == []


def test_hanging_engine_is_killed_with_its_children(tmp_path):
    root, pid_file = tmp_path / "root", tmp_path / "pid"
    root.mkdir()
    start = time.monotonic()
    out = parse_isolated(
        fake_scan("clean", fmt="png").data,
        PNG,
        ocr=HangingOcr(str(pid_file)),
        timeout_s=4,
        budget_s=6,
        temp_root=str(root),
    )
    assert out.kind == "ocr_timeout" and time.monotonic() - start < 20
    assert not is_running(int(pid_file.read_text()))
    assert list(root.iterdir()) == []


def test_helpers_left_behind_are_killed(tmp_path):
    pid_file = tmp_path / "pid"
    out = parse_isolated(
        fake_scan("clean", fmt="png").data, PNG, ocr=HangingOcr(str(pid_file), hang=False)
    )
    assert out.kind == "ok"
    assert not is_running(int(pid_file.read_text()))


def test_ocr_gets_the_document_budget_not_the_text_limit():
    out = parse_isolated(
        fake_scan("clean", fmt="png").data, PNG, ocr=SlowOcr(6), timeout_s=5, budget_s=30
    )
    assert out.kind == "ok" and out.doc is not None
    assert out.doc.pages[0].source is TextSource.ocr
    assert out.doc.pages[0].words


def test_crash_leaves_nothing(tmp_path):
    out = parse_isolated(
        fake_scan("clean", fmt="png").data, PNG, ocr=CrashingOcr(), temp_root=str(tmp_path)
    )
    assert (out.kind, out.error_class) == ("error", "ChildDied")
    assert list(tmp_path.iterdir()) == []


def test_bound_keeps_source_quality_and_words():
    words = (Word("abc", 90, (0, 0, 1, 1), 0, 3), Word("def", 80, (0, 0, 1, 1), 4, 7))
    page = PageText(1, "abc def", TextSource.ocr, PageQuality.poor, 85.0, ("blurry",), words)
    out, truncated = bound(ExtractedDocument([page]))
    assert not truncated and out.pages[0] == page
    big = [PageText(i, "x" * 399_995) for i in (1,)] + [
        PageText(2, "abc def", TextSource.ocr, words=words)
    ]
    out, truncated = bound(ExtractedDocument(big))
    assert truncated and out.pages[1].source is TextSource.ocr
    assert out.pages[1].text == "abc d" and out.pages[1].words == words[:1]
