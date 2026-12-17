# pyright: standard
import json

from ghosthand import cli


class FakeRequest:
    def __init__(self, monkeypatch, results):
        self.results = results
        monkeypatch.setattr(cli, "request", self)

    def __call__(self, action, params=None, *, project_dir=None, start=True, on_event=None):
        _ = params, project_dir, start, on_event
        value = self.results[action]
        return value(params) if callable(value) else dict(value)


def test_exec_non_truncated_emits_no_top_header(monkeypatch, capsys):
    fake = FakeRequest(
        monkeypatch,
        {
            "exec": {
                "stdout": "exact raw line\nsecond line",
                "stderr": "",
                "exit_code": 0,
                "process_state": "exited",
                "duration_ms": 4,
                "timed_out": False,
                "stdout_truncated": False,
                "stderr_truncated": False,
            }
        },
    )
    assert cli.main(["exec", "printf ..."]) == 0
    captured = capsys.readouterr()
    assert captured.out == "exact raw line\nsecond line"
    assert captured.err == ""

    # Non-zero exit or timeout WITHOUT truncation still emits NO top [truncated ...] header.
    fake.results["exec"] = {
        "stdout": "before fail\n",
        "stderr": "err msg\n",
        "exit_code": 2,
        "process_state": "exited",
        "duration_ms": 9,
        "timed_out": False,
        "stdout_truncated": False,
        "stderr_truncated": False,
    }
    assert cli.main(["exec", "bad"]) == 2
    captured = capsys.readouterr()
    assert captured.err == "err msg\n"
    assert captured.out == (
        "before fail\n[exit_code=2 process_state=exited duration_ms=9]\n"
    )


def test_exec_truncated_stdout_emits_top_header_and_bottom_footer(monkeypatch, capsys):
    oid = "a" * 32
    FakeRequest(
        monkeypatch,
        {
            "exec": {
                "stdout": "head-line\n[... 30000 characters omitted ...]\ntail-line\n",
                "stderr": "",
                "exit_code": 0,
                "process_state": "exited",
                "duration_ms": 18,
                "timed_out": False,
                "stdout_truncated": True,
                "stderr_truncated": False,
                "output_id": oid,
                "stdout_omitted_offset": 4000,
                "stdout_omitted_end": 34000,
                "stdout_cached_chars": 40000,
                "stdout_total_chars": 40000,
            }
        },
    )
    assert cli.main(["exec", "big-cmd"]) == 0
    lines = capsys.readouterr().out.splitlines()
    expected_note = (
        f"stdout_truncated=true output_id={oid} "
        f"(cached=40000/40000; omitted=4000..34000; "
        f"read omitted: ghosthand output {oid} --omitted-only)"
    )
    assert lines[0] == f"[truncated {expected_note}]"
    assert lines[1:-1] == [
        "head-line",
        "[... 30000 characters omitted ...]",
        "tail-line",
    ]
    assert (
        lines[-1]
        == f"[exit_code=0 process_state=exited duration_ms=18 {expected_note}]"
    )


def test_exec_stderr_only_truncated_emits_top_header_with_stderr_hint(
    monkeypatch, capsys
):
    oid = "b" * 32
    FakeRequest(
        monkeypatch,
        {
            "exec": {
                "stdout": "",
                "stderr": "err-head\n[... 9000 characters omitted ...]\nerr-tail\n",
                "exit_code": 1,
                "process_state": "exited",
                "duration_ms": 25,
                "timed_out": False,
                "stdout_truncated": False,
                "stderr_truncated": True,
                "output_id": oid,
                "stderr_omitted_offset": 2000,
                "stderr_omitted_end": 11000,
                "stderr_cached_chars": 15000,
                "stderr_total_chars": 15000,
            }
        },
    )
    assert cli.main(["exec", "noisy-err"]) == 1
    captured = capsys.readouterr()
    assert "err-head" in captured.err
    expected_note = (
        f"stderr_truncated=true output_id={oid} "
        f"(stderr cached=15000/15000; omitted=2000..11000; "
        f"read omitted: ghosthand output {oid} --stream stderr --omitted-only)"
    )
    assert captured.out.splitlines() == [
        f"[truncated {expected_note}]",
        f"[exit_code=1 process_state=exited duration_ms=25 {expected_note}]",
    ]


def test_output_emits_top_pagination_header_and_bottom_footer(monkeypatch, capsys):
    oid = "c" * 32
    payload = {
        "stream": "stdout",
        "offset": 8000,
        "content": "page-line-1\npage-line-2\n",
        "next_offset": 16000,
        "cached_chars": 20000,
        "total_chars": 50000,
    }
    FakeRequest(monkeypatch, {"output": payload})

    assert cli.main(["output", oid, "--offset", "8000"]) == 0
    lines = capsys.readouterr().out.splitlines()
    expected_meta = (
        "stream=stdout offset=8000 next_offset=16000 "
        "cached_chars=20000 total_chars=50000 capture_truncated=true"
    )
    assert lines[0] == f"# {expected_meta}"
    assert lines[1:-1] == ["page-line-1", "page-line-2"]
    assert lines[-1] == f"[{expected_meta}]"

    assert cli.main(["output", oid, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == payload


def test_job_status_emits_top_header_and_bottom_footer(monkeypatch, capsys):
    job_id = "d" * 32
    payload = {
        "job_id": job_id,
        "state": "exited",
        "exit_code": 0,
        "content": "step 1 ok\nstep 2 done",
        "offset": 0,
        "next_offset": 21,
        "available_chars": 21,
        "log_truncated": True,
    }
    FakeRequest(monkeypatch, {"job_status": payload})

    assert cli.main(["job", "status", job_id]) == 0
    lines = capsys.readouterr().out.splitlines()
    expected_meta = (
        f"job_id={job_id} state=exited exit_code=0 "
        "next_offset=21 available_chars=21 log_truncated=true"
    )
    assert lines[0] == f"# {expected_meta}"
    assert lines[1:-1] == ["step 1 ok", "step 2 done"]
    assert lines[-1] == f"[{expected_meta}]"

    assert cli.main(["job", "status", job_id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == payload
