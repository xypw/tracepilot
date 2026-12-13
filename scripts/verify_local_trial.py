"""Opt-in local model and real sandbox check on one disposable, synthetic repository."""
import argparse
import json
from pathlib import Path
from shutil import copytree
import subprocess
from tempfile import TemporaryDirectory

from patch_assistant.factory import build_model_workflow
from patch_assistant.models import RepairRequest, RunStatus

ROOT = Path(__file__).resolve().parents[1]


def run(limit, output):
    case = json.loads((ROOT/"evaluation_data/cases.json").read_text(encoding="utf8"))[0]
    report = {"fixture":case["case_id"],"model":"qwen3-vl:4b","budget":limit,"requests":0,
              "actions":[], "passed":False}
    with output.open("x",encoding="utf8") as target:
        json.dump(report, target)
    def save():
        output.write_text(json.dumps(report, indent=2, ensure_ascii=False)+"\n",encoding="utf8")
    with TemporaryDirectory(prefix="java-live-") as temp:
        work=Path(temp)/"fixture"
        copytree(ROOT/"evaluation_fixtures"/case["fixture"],work)
        original=(work/case["expected_file"]).read_bytes()
        for command in [["init","-q"],["add","src"],
                        ["-c","user.name=fixture","-c","user.email=fixture@example.invalid",
                         "-c","commit.gpgsign=false","commit","-qm","Synthetic baseline"]]:
            subprocess.run(["git",*command],cwd=work,check=True)
        flow, caller=build_model_workflow(work,state_dir=Path(temp)/"state",
                base_url="http://127.0.0.1:11434/v1",api_key="local-only",model=report["model"])
        def bounded(prompt):
            if report["requests"] >= limit:
                raise RuntimeError("local request limit reached")
            report["requests"]+=1
            save()
            try:
                reply=caller(prompt)
            except ValueError as exc:
                report.setdefault("rejected", []).append(type(exc).__name__)
                save()
                raise
            report["actions"].append(reply)
            save()
            return reply
        try:
            flow.planner.call_model=bounded
            flow.planner.max_steps=limit
            result=flow.start(RepairRequest(failure_text=case["failure_text"], test_target=case["test_target"]))
            report["trace"]=[item.model_dump() for item in result.trace]
            report["status"]=result.status.value
            report["unchanged_until_approval"]=(work/case["expected_file"]).read_bytes()==original
            report["diff"]=result.diff_preview
            report["passed"]=bool(result.status==RunStatus.WAITING_APPROVAL and result.proposal
                                  and result.proposal.relative_path==case["expected_file"]
                                  and report["unchanged_until_approval"]
                                  and any(item.tool=="regression_gate" for item in result.trace))
            save()
        finally:
            flow.close()
            caller.close()
    return report


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--requests",required=True,type=int,choices=range(1,13))
    parser.add_argument("--output",required=True,type=Path)
    options=parser.parse_args()
    result=run(options.requests,options.output)
    print(json.dumps(result,ensure_ascii=False))
    raise SystemExit(int(not result["passed"]))
