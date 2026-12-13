"""Verify a patch on a copy and replay the frozen test outcomes before approval."""
import hashlib
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from .models import TestResult
from .process_scope import check_cancelled
from .security import WorkspacePolicy
from .tools import SafePatchApplier


def source_digest(policy):
    value = hashlib.sha256()
    for source in sorted(policy.java_source_files()):
        check_cancelled()
        relative = source.relative_to(policy.root).as_posix()
        value.update(relative.encode() + b"\0" + policy.source_sha256(relative).encode())
    return value.hexdigest()


class TrialGate:
    def __init__(self, policy, runner_factory, targets):
        self.policy = policy
        self.runner_factory = runner_factory
        self.targets = tuple(dict.fromkeys(targets))
        if len(self.targets) > 12 or not all(
                re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_.$]*", t) for t in self.targets):
            raise ValueError("回归测试类最多 12 个，必须使用有效类名")

    def _tests(self, proposal):
        return list(dict.fromkeys([proposal.test_target, *self.targets]))

    def replay(self, proposal, snapshot):
        if (not isinstance(snapshot, dict) or snapshot.get("patch") != proposal.proposal_digest
                or snapshot.get("source") != source_digest(self.policy)
                or snapshot.get("targets") != self._tests(proposal)):
            raise ValueError("源码、补丁或测试范围变化，请重新诊断")
        results = snapshot.get("results")
        if not isinstance(results, dict) or set(results) != set(snapshot["targets"]):
            raise ValueError("回归快照不完整")
        for name in snapshot["targets"]:
            result = TestResult.model_validate(results[name])
            if not result.passed or result.return_code != 0:
                raise ValueError(f"测试失败：{name}，已阻止审批")

    def verify(self, proposal):
        targets = self._tests(proposal)
        with TemporaryDirectory(prefix="java-regression-") as temp:
            root = Path(temp)
            for source in self.policy.java_source_files():
                check_cancelled()
                dest = root / source.relative_to(self.policy.root)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(source.read_bytes())
            policy = WorkspacePolicy(root)
            snapshot = {"source":source_digest(policy), "patch":proposal.proposal_digest,
                        "targets":targets, "results":{}}
            runner = self.runner_factory(root)
            applier = SafePatchApplier(policy, runner)
            try:
                fixed, _ = applier.apply_and_test(proposal)
                if not fixed.passed:
                    raise ValueError("目标用例失败，已阻止审批")
                for name in targets:
                    check_cancelled()
                    result = fixed if name == proposal.test_target else runner.run(name)
                    snapshot["results"][name] = result.model_dump()
            finally:
                applier.close()
        self.replay(proposal, snapshot)
        return snapshot
