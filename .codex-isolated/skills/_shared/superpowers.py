"""Read one selected procedure from the launcher's pinned generation."""
from pathlib import Path
import re
import sys

SELECTED = (
    "systematic-debugging", "test-driven-development", "verification-before-completion",
    "requesting-code-review", "receiving-code-review", "brainstorming", "writing-plans",
    "executing-plans", "subagent-driven-development", "dispatching-parallel-agents",
)


def pinned_cache():
    home = Path(__file__).resolve().parents[2]
    pin = (home.parent / "vendor/superpowers/pin").read_text().strip()
    if not re.fullmatch(r"[\w.-]+/superpowers/[\w.-]+", pin) or set(pin.split("/")) & {".", ".."}:
        raise SystemExit("Invalid Superpowers pin")
    return home / "plugins/cache" / pin


def procedure(cache, name):
    if name not in SELECTED:
        raise SystemExit(f"Unselected procedure: {name}")
    path = cache / "skills" / name / "SKILL.md"
    text = path.read_text()
    if not text.strip():
        raise SystemExit(f"Empty procedure: {path}")
    # Keep Git operations and the execution choice under harness control.
    if name == "executing-plans":
        text = re.sub(r"^\*\*Note:\*\* Tell your human partner.*$", "Keep the approved execution choice.", text, flags=re.M)
        text = re.sub(r"After all tasks complete and verified:.*?\n## When to Stop",
                      "Run the plan result check before git-workflow completion.\n\n## When to Stop", text, flags=re.S)
    return (text.replace("superpowers:", "")
            .replace("using-git-worktrees", "git-workflow")
            .replace("finishing-a-development-branch", "git-workflow")
            .replace("skills/brainstorming/visual-companion.md", "visual-companion.md"))


if __name__ == "__main__":
    try:
        cache = pinned_cache()
        name = sys.argv[1]
        body = procedure(cache, name)
        print(f"Resolve relative resources under {cache / 'skills' / name}.")
        print(body, end="")
    except OSError as error:
        raise SystemExit(f"Unavailable Superpowers resource: {error}")
