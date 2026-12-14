"""Replay restart, evidence and repair cases against the same take entry point."""

from hashlib import sha256
import json
from pathlib import Path
import sys

import pytest

from fsf.production.contracts import ProductionError
from fsf.production.take_workflow import advance_take


class Renderer:
    def __init__(self, directory):
        self.directory = directory
        self.submissions = []
        self.ready = False

    def submit(self, request):
        repair = request["repair"]
        data = [b"ok", b"ok", b"bad", b"ok"] if request["window"] == 0 else [b"ok"] * 4
        if repair:
            data[2] = b"fixed"
        self.write(request, data)
        self.submissions.append(request)

    def path(self, key):
        return self.directory / key

    def write(self, request, frames):
        self.path(request["request_id"]).write_bytes(b"\n".join(frames))

    def lookup(self, key):
        path = self.path(key)
        return path if self.ready and path.exists() else None


class OtherRenderer(Renderer):
    """A separate submission adapter using a different staging operation."""

    def write(self, request, frames):
        path = self.path(request["request_id"])
        staged = path.with_suffix(".pending")
        staged.write_bytes(b"\n".join(frames))
        staged.replace(path)


@pytest.mark.parametrize(("renderer", "subject", "change"), [
    (Renderer, "technician", None),
    (OtherRenderer, "shadow", "stretch"),
])
def test_resume_same_candidate_and_repair_before_next_window(tmp_path, renderer, subject, change):
    adapter = renderer(tmp_path)
    brief = {"frames": 4, "checks": {
        "shape": {"target": subject, "range": [0, 4]},
        "camera": {"target": "set", "range": [0, 4], "protect": True},
    }}
    if change:
        brief["exceptions"] = [{"check": "shape", "target": subject, "range": [1, 2], "change": change}]
    plan = {"windows": [brief, brief], "max_repairs": 1, "adapter_id": renderer.__name__,
            "capabilities": {"layer": "interval", "full": "window"}}
    state = tmp_path / "state.json"
    reviewed = []

    def review(request):
        reviewed.append(request["candidate_sha256"])
        if len(reviewed) == 1:
            raise TimeoutError
        frames = Path(request["path"]).read_bytes().splitlines()
        faults = ([1] if change else []) + [i for i, value in enumerate(frames) if value == b"bad"]
        shape = {"status": "fail" if faults else "pass", "evidence": "decoded frames",
                 "target": subject, "frames": faults, "observed_change": change}
        return {**request, "checks": {"shape": shape, "camera": {"status": "pass", "evidence": "set lock"}},
                "boundary_checks": {str(frame): "pass" for frame in request["recheck_boundaries"]},
                "incoming_boundary": ({"previous_sha256": request["previous"]["sha256"], "status": "pass"}
                                      if request["previous"] else None)}

    def measure(candidate, brief):
        frames = Path(candidate["path"]).read_bytes().splitlines()
        return {"candidate_sha256": candidate["sha256"], "checks": {"camera": "fixed"},
                "frames": [sha256(frame).hexdigest() for frame in frames]}

    def propose(request):
        assert request["decision"]["allowed_tools"] == ["layer"]
        return {"tool": "layer", "parameters": {}}

    def run():
        return advance_take(state, plan, adapter=adapter, reviewer=review, propose=propose, measure=measure)

    assert run()["status"] == "waiting_candidate"
    assert run()["status"] == "waiting_candidate"
    assert len(adapter.submissions) == 1
    adapter.ready = True
    assert run()["status"] == "review"
    assert len(adapter.submissions) == 1
    delivered = run()
    assert delivered["status"] == "completed"
    assert reviewed[0] == reviewed[1]
    assert [item["window"] for item in adapter.submissions] == [0, 0, 1]
    assert adapter.submissions[2]["previous"]["sha256"] == delivered["accepted"][0]["sha256"]
    events = delivered["events"]
    assert events[2]["outside_frames_digest"]
    if change:
        assert events[1]["decision"]["exceptions_applied"][0]["frame"] == 1
        assert events[1]["decision"]["route"]["intervals"][0]["start"] == 2
    assert run() == delivered
    assert len(adapter.submissions) == 3
    with pytest.raises(ProductionError, match="TAKE_STATE_CHANGED"):
        advance_take(state, {**plan, "max_repairs": 2}, adapter=adapter,
                     reviewer=review, propose=propose, measure=measure)


def test_repair_cannot_change_frame_outside_approved_interval(tmp_path):
    class LeakyRenderer(Renderer):
        def write(self, request, frames):
            if request["repair"]:
                frames[0] = b"spillover"
            super().write(request, frames)

    adapter = LeakyRenderer(tmp_path)
    adapter.ready = True
    brief = {"frames": 4, "checks": {"shape": {"target": "dancer", "range": [0, 4]}}}
    plan = {"windows": [brief], "max_repairs": 1, "adapter_id": "leaky",
            "capabilities": {"local": "interval"}}

    def review(request):
        bad = b"bad" in Path(request["path"]).read_bytes()
        return {**request, "checks": {"shape": {"status": "fail" if bad else "pass",
                                               "target": "dancer", "frames": [2], "evidence": "decoded"}},
                "boundary_checks": {str(i): "pass" for i in request["recheck_boundaries"]}}

    def measure(candidate, _):
        return {"candidate_sha256": candidate["sha256"], "checks": {},
                "frames": [sha256(frame).hexdigest() for frame in Path(candidate["path"]).read_bytes().splitlines()]}

    with pytest.raises(ProductionError, match="TAKE_REPAIR_SPILLOVER"):
        advance_take(tmp_path/"state.json", plan, adapter=adapter, reviewer=review, measure=measure,
                     propose=lambda _: {"tool": "local", "parameters": {}})
    assert len(adapter.submissions) == 2


def test_advance_take_cli_switches_reviewer_without_resubmission(tmp_path, capsys):
    from fsf.cli.production import main

    candidate = tmp_path / "media.bin"
    candidate.write_bytes(b"frame")
    calls = tmp_path / "submissions.log"
    script = tmp_path / "adapter.py"
    script.write_text(
        "import hashlib, json, pathlib, sys\n"
        "data=json.load(sys.stdin); op=data['operation']; request=data['request']\n"
        "mode, candidate, calls=sys.argv[1:]\n"
        "if op=='submit':\n"
        "    with open(calls, 'a') as out: out.write(request['request_id']+'\\n')\n"
        "    print('{}')\n"
        "elif op=='lookup': print(json.dumps({'path':candidate}))\n"
        "elif op=='review' and mode=='empty': print('null')\n"
        "elif op=='review': print(json.dumps({**request,'checks':{'shape':"
        "{'status':'pass','evidence':'observed'}}}))\n"
        "elif op=='measure':\n"
        "    sha=hashlib.sha256(pathlib.Path(candidate).read_bytes()).hexdigest()\n"
        "    print(json.dumps({'candidate_sha256':sha,'frames':[sha],'checks':{}}))\n",
        encoding="utf-8",
    )

    def cmd(mode):
        return [sys.executable, str(script), mode, str(candidate), str(calls)]

    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"windows": [{"frames": 1, "checks": {
        "shape": {"range": [0, 1], "target": "object"}}}], "adapter_id": "command",
        "max_repairs": 0, "capabilities": {}}), encoding="utf-8")
    adapters = tmp_path / "adapters.json"
    adapters.write_text(json.dumps({"renderer": cmd("render"), "reviewers": [cmd("empty"), cmd("ok")],
                                    "planner": cmd("plan"), "measure": cmd("measure")}), encoding="utf-8")
    args = ["advance-take", str(plan), str(tmp_path/"state.json"), str(adapters)]
    for _ in range(2):
        assert main(args) == 0
        assert json.loads(capsys.readouterr().out)["result"]["status"] == "completed"
    assert len(calls.read_text().splitlines()) == 1
