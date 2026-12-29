"""Reject observable Flow stage mismatches. The parent verifies admission."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile


STAGES = {
    "flow-00-research", "flow-01-task", "flow-02-review",
    "flow-03-dev", "flow-04-prod", "flow-05-audit",
}


def main(event):
    session = event.get("session_id")
    kind = event.get("hook_event_name")
    if not session or kind not in ("UserPromptSubmit", "PreToolUse"):
        return 0
    root = Path(os.environ["CODEX_HOME"]) / "flow-requests"
    path = root / hashlib.sha256(session.encode()).hexdigest()
    cwd, topic = event.get("cwd"), event.get("topic")
    if kind == "UserPromptSubmit":
        path.unlink(missing_ok=True)
        # Free-form text can be a question. Leave it to the parent.
        words = event.get("prompt", "").split()
        # Strip optional `--auto` / `--manual` mode flag on entry stages `00` and `01`.
        mode_flag = ""
        if len(words) >= 2 and words[0] in ("$flow-00-research", "$flow-01-task") and words[1] in ("--auto", "--manual"):
            mode_flag = words[1]
            words = [words[0], *words[2:]]
        if len(words) > 2:
            return 0
        if len(words) == 2 and words[1] != event.get("topic"):
            if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)+", words[1]):
                return 0
        if cwd and words and words[0].startswith("$") and words[0][1:] in STAGES:
            root.mkdir(mode=0o700, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=root, delete=False) as stream:
                payload = dict(cwd=cwd, topic=topic, stage=words[0][1:])
                if mode_flag:
                    payload["mode"] = mode_flag.lstrip("-")
                json.dump(payload, stream)
            os.replace(stream.name, path)
        return 0

    try:
        request = json.loads(path.read_text())
    except FileNotFoundError:
        return 0
    if cwd != request["cwd"] or (topic and request["topic"] and topic != request["topic"]):
        path.unlink(missing_ok=True)
        return 0
    if event.get("tool_name") == "Skill":
        target = (event.get("tool_input") or {}).get("skill")
        if target in STAGES and target != request["stage"]:
            print(f"Запрошен этап {request['stage']}. Вызов {target} отклонён.", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(json.load(sys.stdin)))
