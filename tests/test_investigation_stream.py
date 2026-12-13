from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Event, Timer
from time import sleep

from fastapi.testclient import TestClient
import pytest

from patch_assistant.api import create_app
from patch_assistant.factory import build_offline_workflow
from patch_assistant.investigation import investigate
from patch_assistant.mcp_stream import MessageStream, tool_result
from patch_assistant.models import RepairRequest, RunStatus, TestResult as Result
from patch_assistant.process_scope import cancellation_scope, run_managed
from patch_assistant.security import WorkspacePolicy
from patch_assistant.trial_gate import TrialGate

STACK = "at demo.CustomerService.displayName(CustomerService.java:5)"
SOURCE = "src/main/java/demo/CustomerService.java"


def frame(message, mode):
    raw = json.dumps(message, ensure_ascii=False).encode()
    return raw+b"\r\n" if mode == "stdio" else b": ping\r\nevent: message\r\ndata: "+raw+b"\r\n\r\n"


@pytest.mark.parametrize("mode", ["stdio", "sse"])
def test_stream_split_utf8_crlf_and_multiple_frames(mode):
    item = {"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"text","text":"失败"}]}}
    data = frame(item, mode) * 2
    parser = MessageStream(mode)
    messages = [m for byte in data for m in parser.feed(bytes([byte]))]
    parser.finish()
    assert messages == [item,item]
    assert tool_result(iter([data]), mode, 1) == item["result"]
    with pytest.raises(ValueError):
        MessageStream(mode, limit=20).feed(data)
    with pytest.raises(ValueError):
        parser = MessageStream(mode)
        parser.feed(data[:-5])
        parser.finish()


def test_sse_multiline():
    parser = MessageStream("sse")
    result = parser.feed(b'data: {"jsonrpc":"2.0",\ndata: "id":2,"result":{}}\n\n')
    parser.finish()
    assert result[0]["id"] == 2


def test_mcp_entry_imports_log_only(java_fixture, tmp_path):
    workflow = build_offline_workflow(java_fixture, state_dir=tmp_path/"state",trusted_local_runner=True)
    before = (java_fixture / SOURCE).read_bytes()
    try:
        with TestClient(create_app(workflow)) as client:
            url = "/runs/from-mcp?transport=sse&request_id=1&test_target=demo.CustomerServiceTest"
            msg = {"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"text","text":STACK}]}}
            data = frame(msg, "sse")
            assert client.post(url,content=data*2).status_code == 422
            failed = {**msg, "result": {**msg["result"], "isError": True}}
            assert client.post(url, content=frame(failed, "sse")).status_code == 422
            assert client.post(url,content=data[:-3]).status_code == 422
            response = client.post(url, content=data)
            assert response.status_code == 200
            assert response.json()["status"] == "WAITING_APPROVAL"
            assert before == (java_fixture/SOURCE).read_bytes()
            assert any(item["tool"] == "static_evidence" for item in response.json()["trace"])
    finally:
        workflow.close()


def test_git_history_and_one_hop_graph(java_fixture):
    if not shutil.which("git"):
        pytest.skip("Git unavailable")
    root = java_fixture
    (root/SOURCE).write_text(
        "class CustomerService {\n"
        " static String helper() { return null; }\n"
        " static String displayName() { /*notACall()*/ return helper(); }\n"
        " static String caller() { return displayName(); }\n"
        " static void notACall() {}\n}",encoding="utf8")
    for args in (["init","-q"], ["add", SOURCE], ["-c","user.name=sample","-c",
                 "user.email=test@example.invalid","-c","commit.gpgsign=false","commit","-qm","fixture"]):
        subprocess.run(["git",*args], cwd=root, check=True)
    found = investigate(WorkspacePolicy(root), STACK)[0]
    assert len(found["commits"]) == 1
    assert any(x.endswith("#caller") for x in found["callers"])
    assert len(found["callees"]) == 1 and found["callees"][0].endswith("#helper")


def test_stock_failure_blocks_approval(java_fixture, tmp_path):
    workflow = build_offline_workflow(java_fixture, state_dir=tmp_path/"state",trusted_local_runner=True)
    original = (java_fixture / SOURCE).read_bytes()

    class Runner:
        def run(self, target):
            passed = target != "demo.StockTest"
            return Result(passed=passed,command=["fixture"],return_code=int(not passed),output_tail="")

    workflow.trial_gate = TrialGate(workflow.code_tools.policy,lambda _:Runner(),["demo.StockTest"])
    try:
        state = workflow.start(RepairRequest(failure_text=STACK,test_target="demo.CustomerServiceTest"))
        assert state.status == RunStatus.FAILED
        assert "StockTest" in state.error and state.proposal is None
        assert (java_fixture/SOURCE).read_bytes() == original
    finally:
        workflow.close()


@pytest.mark.parametrize("exit_mode", ["timeout","cancel","abnormal"])
def test_descendant_pipe_cleanup(tmp_path, exit_mode):
    marker = tmp_path / "orphan"
    ready = tmp_path / "started"
    child = "import time,pathlib,sys;time.sleep(1.4);pathlib.Path(sys.argv[1]).touch()"
    parent = ("import subprocess,sys,time,pathlib; "
              "subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]]); "
              "pathlib.Path(sys.argv[3]).touch(); " +
              ("sys.exit(13)" if exit_mode == "abnormal" else "time.sleep(10)"))
    cancel = Event()
    timer = Timer(.65,cancel.set)
    if exit_mode == "cancel":
        timer.start()
    try:
        with cancellation_scope(cancel):
            args = [sys.executable, "-c", parent, child, str(marker), str(ready)]
            if exit_mode == "abnormal":
                result = run_managed(args, timeout=4, capture_output=True)
                assert result.returncode == 13
            else:
                expected = RuntimeError if exit_mode == "cancel" else subprocess.TimeoutExpired
                with pytest.raises(expected):
                    run_managed(args, timeout=4 if exit_mode=="cancel" else .85, capture_output=True)
        assert ready.exists()
        sleep(1.6)
        assert not marker.exists()
    finally:
        timer.cancel()


@pytest.mark.parametrize("corrupt", [None, {}, {"tests": None, "actions": []}])
def test_broken_snapshot_never_starts_an_actual_test(tmp_path, monkeypatch, corrupt):
    from scripts import replay_trials
    cases = json.loads((replay_trials.ROOT/"evaluation_data/cases.json").read_text(encoding="utf8"))
    bad = tmp_path/"bad.json"
    bad.write_text(json.dumps({c["case_id"]: corrupt for c in cases}), encoding="utf8")
    monkeypatch.setattr(sys, "argv", ["replay_trials", "replay", str(bad)])
    monkeypatch.setattr(replay_trials, "exercise", lambda *_: pytest.fail("replayed corrupted snapshot"))
    with pytest.raises(SystemExit) as error:
        replay_trials.main()
    assert error.value.code == 2
