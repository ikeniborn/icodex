#!/usr/bin/env python3
"""Resolve LoEn inside this worktree and dispatch its native hooks."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
STORE = Path(__file__).resolve().parents[1]
CACHE = STORE / "plugins/cache/ikeniborn/loen"
# The vendor script retains exactly one version. Never guess between installations.
MANIFESTS = list(CACHE.glob("*/.codex-plugin/plugin.json"))
PLUGIN = MANIFESTS[0].parents[1] if len(MANIFESTS) == 1 else None
HOME = Path(os.environ.get("CODEX_HOME", STORE))
if PLUGIN:
    HOOKS = PLUGIN / "hooks"
    sys.path.insert(0, str(HOOKS))
EVENTS = {"PreToolUse": 4, "PostToolUse": 1, "Stop": 1}


def require_plugin():
    if not PLUGIN:
        raise ValueError(f"expected one vendored LoEn version in {CACHE}")
    manifest = json.loads(MANIFESTS[0].read_text())
    if manifest["name"] != "loen" or manifest["version"] != PLUGIN.name:
        raise ValueError(f"mismatched LoEn manifest in {PLUGIN}")


def validate_topic(topic):
    if not isinstance(topic, str) or topic == "current" or not re.fullmatch(
            r"[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,78}[a-z0-9]?", topic):
        raise ValueError(f"invalid loop topic {topic!r}")
    return topic


def read_policy(path):
    require_plugin()
    import loen_common
    text = path.read_text(encoding="utf-8")
    policy, errors = loen_common.parse_loop_yaml_checked(text)
    if errors:
        raise ValueError(f"invalid policy {path}")
    return validate_topic(policy["topic"]), policy["status"]


def status(root, topic):
    base = root / validate_topic(topic)
    path = base / "loop.yaml"
    name, state = read_policy(path)
    if name != topic or base.is_symlink() or path.is_symlink():
        raise ValueError(f"mismatched loop topic in {path}")
    if state not in ("active", "done", "complete", "completed", "handoff", "paused", "blocked"):
        raise ValueError(f"invalid status in {path}")
    return state


def resolve_state(root):
    """Return one verified active selection without modifying the workspace."""
    try:
        if not root.exists():
            return "inactive", None
        current = root / "current"
        if current.exists() or current.is_symlink():
            topic, selected = read_policy(current / "loop.yaml")
            if current.is_symlink() and current.resolve() != root / topic:
                raise ValueError("mismatched pointer")
            if selected != status(root, topic):
                raise ValueError("inconsistent current policy")
            if selected == "active":
                return "active", topic
        active = [p.name for p in root.iterdir()
                  if p.name != "current" and (p / "loop.yaml").exists()
                  and status(root, p.name) == "active"]
        if not active:
            return "inactive", None
        if len(active) == 1:
            return "active", active[0]
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ImportError, RuntimeError):
        pass
    return "ambiguous", None


def bootstrap(root, topic, args):
    import loen_artifacts
    templates = PLUGIN / "assets/templates"
    for name in (*loen_artifacts.STAGE_FILES, "handoff.md", "audit.html", "loop.yaml"):
        (templates / name).read_text(encoding="utf-8")
    procedure = PLUGIN / "skills/loop-start/SKILL.md"
    procedure.read_text(encoding="utf-8")
    base = root / topic
    if base.exists() or base.is_symlink():
        if status(root, topic) != "active":
            raise ValueError(f"preserve existing workspace {base}")
        print(f"Resume {base} at its existing checkpoint using {procedure}")
        return
    current = root / "current"
    if current.exists() and not current.is_symlink():
        raise ValueError(f"resolve existing directory {current} before starting")
    if not all((args.objective, args.mutable_scope, args.verifier_command,
                args.quality_gate_command, args.created_date)):
        raise ValueError("missing loop-start setup values")
    for value in (args.objective, *args.mutable_scope, *args.protected_scope,
                  args.verifier_command, args.quality_gate_command, args.created_date):
        if not value.strip() or len(value.splitlines()) != 1:
            raise ValueError("use nonempty single-line setup values")
    loen_artifacts.scaffold_topic(
        artifact_root=root, template_dir=templates, topic=topic,
        objective=args.objective, mutable_scope=args.mutable_scope,
        protected_scope=args.protected_scope, verifier_command=args.verifier_command,
        quality_gate_command=args.quality_gate_command, created_date=args.created_date)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        link = Path(tmp) / "current"
        link.symlink_to(topic)
        link.replace(current)
    print(f"{base}: confirm the goal and context using {procedure}")


def handlers():
    """Check all event registrations before allowing the first mutation."""
    require_plugin()
    native = json.loads((HOOKS / "hooks.json").read_text())["hooks"]
    settings = json.loads((HOME / "hooks.json").read_text())
    registered = settings["hooks"]
    result = {}
    for event, count in EVENTS.items():
        group, = native[event]
        matcher = group.get("matcher")
        installed = [g.get("matcher") for g in registered.get(event, [])
                     for h in g["hooks"] if "loen-dispatch.py" in h.get("command", "")]
        if installed != [matcher] or len(group["hooks"]) != count:
            raise ValueError(f"missing or duplicate LoEn {event} registration")
        files = []
        for hook in group["hooks"]:
            name, = re.findall(r"/hooks/([a-z-]+[.]py)", hook["command"])
            script = HOOKS / name
            if not script.is_file():
                raise ValueError(f"missing handler {script}")
            files.append(script)
        result[event] = matcher, files
    return result


def remember(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        json.dump(record, f)
    Path(f.name).replace(path)


def dispatch(work, root, args, event, origin=None):
    state, topic = resolve_state(root)
    if state == "ambiguous":
        raise ValueError(f"resolve ambiguous loop selection in {root}")
    key = hashlib.sha256(str(work).encode()).hexdigest()
    pending = HOME / "loen-pending" / key
    session = event.get("session_id") or event.get("thread_id")
    record = None
    if pending.exists():
        record = json.loads(pending.read_text())
        if record["worktree"] != str(work) or record["root"] != str(root):
            raise ValueError("pending workspace mismatch")
        if topic and topic != record["topic"]:
            raise ValueError("pending topic mismatch")
        topic = record["topic"]
        if state == "inactive" and status(root, topic) == "active":
            raise ValueError("active topic lost its selector")
    if not topic and args.start is None:
        return
    mode = os.environ.get("ICODEX_LOEN_MODE", "advisory").strip().lower()
    if mode not in ("advisory", "enforce", "strict"):
        raise ValueError(f"ICODEX_LOEN_MODE={mode} conflicts with loop protection")
    routes = handlers()
    if args.probe:
        if record and record["session"]:
            remember(pending, dict(record, session=None))
        return
    if args.start is not None:
        if topic and topic != args.start:
            raise ValueError(f"resolve loop {topic} before starting {args.start}")
        bootstrap(root, validate_topic(args.start), args)
        return
    name = event["hook_event_name"]
    matcher, scripts = routes[name]
    tool = event.get("tool_name", "")
    if name != "Stop" and not tool:
        raise ValueError("missing tool_name")
    if name != "Stop" and not re.fullmatch(matcher, tool):
        return
    if not isinstance(session, str) or not session:
        raise ValueError("missing hook session_id")
    if record:
        if record["session"] not in (None, session):
            raise ValueError("pending loop belongs to another session")
        if record["session"] is None:
            remember(pending, dict(record, session=session))
    mutation = name == "PreToolUse" and tool not in ("Read", "Grep", "Glob")
    if state == "inactive" and mutation:
        raise ValueError(f"pending Stop evidence for {topic}")
    env = dict(os.environ, LOEN_MODE=mode, LOEN_TOPIC=topic, LOEN_ARTIFACT_ROOT=str(root))
    refused = False
    for script in scripts:
        result = subprocess.run([sys.executable, "-B", str(script)], input=json.dumps(event),
                                text=True, cwd=work, env=env)
        refused |= result.returncode != 0
    if refused:
        raise ValueError(f"native {name} refused for {topic}")
    if mutation:
        remember(pending, dict(worktree=str(work), root=str(root), topic=topic,
                               session=session, origin=str(origin or work)))
    elif name == "Stop" and record:
        pending.unlink()


def check_start(command):
    """Only recognize a standalone bootstrap. Never execute the supplied command."""
    if not re.search(r"""loen-dispatch[.]py["']?\s+["']?--start\b""", command):
        return
    message = "run LoEn --start as a standalone command"
    if any(token in command.strip() for token in ("\n", "\r", "`", "$(")):
        raise ValueError(message)
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    args = list(lexer)
    if (len(args) < 4 or args[0] != "python3" or args[2] != "--start"
            or any(re.fullmatch(r"[();<>|&]+", token) for token in args)):
        raise ValueError(message)
    path = args[1].replace("$CODEX_HOME/", str(HOME) + "/")
    if Path(path).resolve() not in (Path(__file__).resolve(),
                                    (HOME / "hooks/loen-dispatch.py").resolve()):
        raise ValueError(message)


def worktree(path, fallback):
    return next((p for p in (path, *path.parents) if (p / ".git").exists()), fallback)


def event_worktrees(event, origin, cwd, probe=False):
    """Resolve the actual edit or command target before testing loop activity."""
    if probe or event.get("hook_event_name") == "Stop":
        yield origin
        # A client can keep its original cwd after editing a sibling worktree.
        session = event.get("session_id") or event.get("thread_id")
        for path in (HOME / "loen-pending").glob("?" * 64):
            record = json.loads(path.read_text())
            target = Path(record["worktree"])
            if (target != origin and record.get("origin") == str(origin)
                    and (probe or record["session"] in (None, session))):
                if path.name != hashlib.sha256(str(target).encode()).hexdigest():
                    raise ValueError("pending workspace mismatch")
                yield target
        return
    tool = event.get("tool_name")
    params = event.get("tool_input", {})
    if isinstance(params, str):
        params = event["tool_input"] = {"input": params}
    directory = (cwd / (params.get("workdir") or ".")).resolve()
    work = worktree(directory, directory if params.get("workdir") else origin)
    if tool == "Bash":
        command = params.get("command") or params.get("cmd") or params.get("input") or ""
        if isinstance(command, list):
            command = command[-1] if "-c" in command or "-lc" in command else shlex.join(command)
        if event.get("hook_event_name") == "PreToolUse":
            check_start(command)
        params["command"] = command
    targets = set()

    def absolute(value):
        path = (directory / value).resolve()
        targets.add(worktree(path.parent, work))
        return str(path)

    if tool in ("Write", "Edit", "MultiEdit"):
        name = params.get("file_path") or params.get("path")
        if name:
            params["file_path"] = absolute(name)
    if tool == "apply_patch":
        patch = next((params[k] for k in ("patch", "input", "content", "text")
                      if isinstance(params.get(k), str)), event.get("patch", ""))
        params["patch"] = re.sub(
            r"^(\*\*\* (?:(?:Add|Update|Delete) File|Move to): )(.+)$",
            lambda m: m[1] + absolute(m[2].strip()), patch, flags=re.M)
    yield from targets or {work}


def main():
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--probe", action="store_true")
    action.add_argument("--plugin-root", action="store_true")
    action.add_argument("--start", metavar="TOPIC")
    parser.add_argument("--objective")
    parser.add_argument("--mutable-scope", action="append")
    parser.add_argument("--protected-scope", action="append", default=[])
    parser.add_argument("--verifier-command")
    parser.add_argument("--quality-gate-command")
    parser.add_argument("--created-date")
    args = parser.parse_args()
    work = Path.cwd()
    try:
        if args.plugin_root:
            require_plugin()
            (PLUGIN / "skills/loop-start/SKILL.md").read_text()
            print(PLUGIN)
            return 0
        event = {} if args.probe or args.start is not None else json.load(sys.stdin)
        cwd = Path(event.get("cwd") or work).resolve()
        origin = worktree(cwd, cwd)
        for work in event_worktrees(event, origin, cwd, args.probe):
            root = (work / os.environ.get("LOEN_ARTIFACT_ROOT", "docs/loen")).resolve()
            dispatch(work, root, args, event, origin)
        return 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ImportError, RuntimeError) as error:
        print(f"LoEn {work}: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
