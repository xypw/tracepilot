"""Conservative, source-only Java call graph. Unknown/ambiguous edges stay unresolved."""
from collections import defaultdict
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess

from patch_assistant.process_scope import check_cancelled
from patch_assistant.security import WorkspacePolicy

FRAME = re.compile(r"([\w$]{1,256})\.([\w$]{1,256})\(([\w$]{1,256}\.java):(\d{1,8})\)")
TOKEN = re.compile(
    r'//[^\n]*|/\*.*?\*/|""".*?"""|"(?:\\.|[^"\\])*"|'
    r"'(?:\\.|[^'\\])*'|[A-Za-z_$][\w$]*|[{}();.,=@]", re.S
)
SKIP = {"if", "switch", "for", "catch", "while", "synchronized", "try", "new", "return"}


@dataclass(frozen=True)
class Method:
    path: str
    name: str
    line: int

    def label(self):
        return f"{self.path}:{self.line}#{self.name}"


def methods(path, source):
    tokens = []
    previous = 0
    line = 1
    for match in TOKEN.finditer(source):
        line += source.count("\n", previous, match.start())
        previous = match.start()
        if match[0][0] not in "/\"'":
            tokens.append((match[0], line))
    closing, stack = {}, []
    for i, (token, _) in enumerate(tokens):
        if token in ("(", "{"):
            stack.append(i)
        elif token in (")", "}") and stack:
            start = stack.pop()
            closing[start] = i
    for i, (name, line) in enumerate(tokens[:-1]):
        if name in SKIP or not name.isidentifier() or tokens[i+1][0] != "(":
            continue
        if i and tokens[i-1][0] in (".", "new", "@"):
            continue
        start = closing.get(i+1, len(tokens)) + 1
        if start < len(tokens) and tokens[start][0] == "throws":
            while start < len(tokens) and tokens[start][0] not in ("{", ";"):
                start += 1
        if start not in closing or tokens[start][0] != "{":
            continue
        calls = set()
        for j in range(start+1, closing[start]-1):
            word = tokens[j][0]
            if word.isidentifier() and word not in SKIP and tokens[j+1][0] == "(":
                receiver = tokens[j-2][0] if tokens[j-1][0] == "." else "this"
                calls.add((receiver, word))
        yield Method(path, name, line), calls


def history(root, method):
    """Only return commit IDs. Source and log messages stay out of the model input."""
    if not (root / ".git").exists() or not re.fullmatch(r"[A-Za-z_]\w*", method.name):
        return []
    env = {k: v for k,v in os.environ.items() if k.upper() in
           {"PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "LANG"}}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    try:
        result = subprocess.run(
            ["git", "--no-pager", "--literal-pathspecs", "-c", "core.fsmonitor=false",
             "log", "--no-ext-diff", "--no-textconv", "--format=%H", "-n", "3",
             "-G", r"(^|[^[:alnum:]_])" + method.name + r"[[:space:]]*\(",
             "--", method.path],
            cwd=root, env=env, capture_output=True, timeout=3, check=True)
        return re.findall(r"(?m)^[0-9a-f]{40,64}$", result.stdout.decode("ascii", "ignore"))
    except (OSError, subprocess.SubprocessError):
        return []


def investigate(policy: WorkspacePolicy, failure: str):
    frames = FRAME.findall(failure)
    if not frames:
        return []
    index, by_name = {}, defaultdict(list)
    for path in policy.java_source_files():
        check_cancelled()
        rel = path.relative_to(policy.root).as_posix()
        for method, calls in methods(rel, policy.read_text(rel)):
            index[method] = calls
            by_name[method.name].append(method)
    outgoing, incoming = defaultdict(set), defaultdict(set)
    for owner, calls in index.items():
        for receiver, name in calls:
            candidates = by_name.get(name, [])
            if receiver == "this":
                candidates = [m for m in candidates if m.path == owner.path]
            elif receiver[0].isupper():
                candidates = [m for m in candidates if Path(m.path).stem == receiver]
            if len(candidates) == 1:
                target = candidates[0]
                outgoing[owner].add(target)
                incoming[target].add(owner)
    def expand(origin, edges):
        seen = {origin}
        frontier = [origin]
        levels = []
        for _ in range(3):
            next_level = {child for node in frontier for child in edges[node]} - seen
            if not next_level:
                break
            frontier = sorted(next_level, key=lambda m: m.label())[:8]
            levels.append([m.label() for m in frontier])
            seen.update(next_level)
        return levels

    evidence = []
    for _, name, filename, line in frames[:4]:
        check_cancelled()
        matches = [m for m in by_name[name] if Path(m.path).name == filename and m.line <= int(line)]
        if not matches or len({m.path for m in matches}) != 1:
            continue
        focus = max(matches, key=lambda m: m.line)
        upstream, downstream = expand(focus, incoming), expand(focus, outgoing)
        evidence.append({"method": focus.label(), "commits": history(policy.root, focus),
                         "upstream": upstream[1:], "downstream": downstream[1:],
                         "callers": sorted(m.label() for m in incoming[focus])[:8],
                         "callees": sorted(m.label() for m in outgoing[focus])[:8]})
    return evidence
