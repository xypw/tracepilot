"""Record and replay the built-in Java corpus. No approval or formal writes."""
import argparse
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from shutil import copytree

from patch_assistant.planner import AgenticPatchPlanner, RuleBasedPatchPlanner
from patch_assistant.security import WorkspacePolicy
from patch_assistant.models import TestResult
from patch_assistant.tools import CodeTools, JavacMainTestRunner

ROOT = Path(__file__).resolve().parents[1]


def signature(policy):
    files = [(p.relative_to(policy.root).as_posix(), policy.source_sha256(p.relative_to(policy.root).as_posix()))
             for p in policy.java_source_files()]
    return hashlib.sha256(json.dumps(files).encode()).hexdigest()


class FrozenTests:
    def __init__(self, root, output, frozen):
        self.root = root
        self.output = output
        self.frozen = frozen

    def run(self, target):
        key = target + ":" + signature(WorkspacePolicy(self.root))
        if self.frozen is None:
            result = JavacMainTestRunner(self.root).run(target)
            row = result.model_dump()
            row["command"] = ["javac/java", target]
            row["output_tail"] = row["output_tail"].replace(str(self.root), "<workspace>")
        else:
            row = self.frozen[key]
        self.output[key] = row
        return TestResult.model_validate(row)


def exercise(case, frozen):
    if frozen is not None and not isinstance(frozen.get("tests"), dict):
        raise ValueError("invalid test snapshot")
    with TemporaryDirectory() as temp:
        root = Path(temp) / "source"
        copytree(ROOT / "evaluation_fixtures" / case["fixture"], root)
        policy = WorkspacePolicy(root)
        files = CodeTools(policy).locate_stack_files(case["failure_text"])
        target = case["test_target"]
        tests = {}
        factory = lambda path: FrozenTests(path, tests, frozen["tests"] if frozen is not None else None)
        baseline = factory(root).run(target)
        if baseline.passed:
            raise ValueError("expected a baseline failure")
        if frozen is None:
            patch = RuleBasedPatchPlanner(policy).propose(
                failure_text=case["failure_text"], candidate_files=files, test_target=target)
            actions = [{"action": "read", "relative_path": patch.relative_path},
                       {"action": "patch", **patch.model_dump(include={
                           "relative_path", "old_text", "new_text", "explanation"})}]
        else:
            actions = frozen["actions"]
        remaining = iter(actions)
        prompts = []

        def mock(prompt):
            prompts.append(hashlib.sha256(prompt.encode()).hexdigest())
            return next(remaining)

        result = AgenticPatchPlanner(policy, mock, factory).propose(
            failure_text=case["failure_text"], candidate_files=files,
            test_target=target, baseline_result=baseline)
        if result.proposal.relative_path != case["expected_file"]:
            raise ValueError("unexpected patch location")
        record = {"actions": actions, "tests": tests, "prompts": prompts,
                  "digest": result.proposal.proposal_digest}
        if frozen is not None and record != frozen:
            raise ValueError("trial snapshot mismatch")
        return record


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["record", "replay"])
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--target", action="append", default=[])
    args = parser.parse_args()
    cases = json.loads((ROOT/"evaluation_data/cases.json").read_text(encoding="utf8"))
    ids = {case["case_id"] for case in cases}
    if not ids or len(ids) != len(cases) or set(args.target) - ids:
        parser.error("invalid fixture selection")
    saved = None
    if args.mode == "replay":
        saved = json.loads(args.snapshot.read_text(encoding="utf8"))
        if (not isinstance(saved, dict) or set(saved) != ids
                or any(not isinstance(row, dict) or not isinstance(row.get("tests"), dict)
                       or not row["tests"] or not isinstance(row.get("actions"), list)
                       or not row["actions"] for row in saved.values())):
            parser.error("fixture set changed")
    records, failures = {}, {}
    for case in cases:
        key = case["case_id"]
        try:
            records[key] = exercise(case, saved[key] if saved is not None else None)
        except Exception as error:
            failures[key] = type(error).__name__
    if saved is None and not failures:
        with args.snapshot.open("x", encoding="utf8") as f:
            json.dump(records, f, ensure_ascii=False, indent=2)
    targets = set(args.target)
    print(json.dumps({"mode": args.mode, "targets": len(targets), "stock": len(ids - targets),
                      "passed": len(records), "failures": failures}))
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
