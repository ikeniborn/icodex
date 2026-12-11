"""Lightweight pure-stdlib TOML reader for Python 3.10+ (no tomllib dependency).

Supports the subset of TOML used by icodex's config.toml and router.toml:
- [section.subtable] and [section."quoted.key"] headers
- key = value pairs with basic/literal strings, booleans, ints, floats,
  string/scalar arrays, and single-line inline tables { a = 1, b = "x" }
- # comments outside quoted strings
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_INT_RE = re.compile(r"^[+-]?[0-9](?:_?[0-9])*$")
_FLOAT_RE = re.compile(r"^[+-]?[0-9](?:_?[0-9])*(?:\.[0-9](?:_?[0-9])*)?(?:[eE][+-]?[0-9]+)?$")


def _strip_comment(line: str) -> str:
    in_double = False
    in_single = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "#":
            return line[:idx]
    return line


def _split_top_level(text: str, sep: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    in_double = False
    in_single = False
    escaped = False
    bracket_depth = 0
    brace_depth = 0
    for ch in text:
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if in_double:
            cur.append(ch)
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            cur.append(ch)
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
            cur.append(ch)
        elif ch == "'":
            in_single = True
            cur.append(ch)
        elif ch == "[":
            bracket_depth += 1
            cur.append(ch)
        elif ch == "]":
            bracket_depth = max(0, bracket_depth - 1)
            cur.append(ch)
        elif ch == "{":
            brace_depth += 1
            cur.append(ch)
        elif ch == "}":
            brace_depth = max(0, brace_depth - 1)
            cur.append(ch)
        elif ch == sep and bracket_depth == 0 and brace_depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts


def _parse_key_segment(seg: str) -> str:
    s = seg.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return _unescape_basic_string(s[1:-1])
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1]
    return s


def _parse_key_path(raw: str) -> list[str]:
    segments = _split_top_level(raw.strip(), ".")
    return [_parse_key_segment(seg) for seg in segments if seg.strip()]


def _unescape_basic_string(raw: str) -> str:
    out: list[str] = []
    i = 0
    n = len(raw)
    escapes = {
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "b": "\b",
        "f": "\f",
        '"': '"',
        "\\": "\\",
    }
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in escapes:
                out.append(escapes[nxt])
                i += 2
                continue
            if nxt == "u" and i + 6 <= n:
                try:
                    out.append(chr(int(raw[i + 2 : i + 6], 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
            if nxt == "U" and i + 10 <= n:
                try:
                    out.append(chr(int(raw[i + 2 : i + 10], 16)))
                    i += 10
                    continue
                except ValueError:
                    pass
        out.append(ch)
        i += 1
    return "".join(out)


def _parse_value(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        return _unescape_basic_string(val[1:-1])
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1]
    if val == "true":
        return True
    if val == "false":
        return False
    if _INT_RE.match(val):
        return int(val.replace("_", ""))
    if _FLOAT_RE.match(val) and ("." in val or "e" in val or "E" in val):
        return float(val.replace("_", ""))
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        items = _split_top_level(inner, ",")
        return [_parse_value(item) for item in items if item.strip()]
    if val.startswith("{") and val.endswith("}"):
        inner = val[1:-1].strip()
        if not inner:
            return {}
        table: dict[str, Any] = {}
        for item in _split_top_level(inner, ","):
            item = item.strip()
            if not item:
                continue
            kv = _split_top_level(item, "=")
            if len(kv) < 2:
                continue
            kpath = _parse_key_path(kv[0])
            v = _parse_value("=".join(kv[1:]))
            _assign_nested(table, kpath, v)
        return table
    return val


def _ensure_table(root: dict[str, Any], path: list[str]) -> dict[str, Any]:
    cur = root
    for seg in path:
        nxt = cur.get(seg)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[seg] = nxt
        cur = nxt
    return cur


def _assign_nested(root: dict[str, Any], path: list[str], value: Any) -> None:
    if not path:
        return
    target = _ensure_table(root, path[:-1])
    target[path[-1]] = value


def _validate_balanced(text: str) -> None:
    in_double = False
    in_single = False
    escaped = False
    bracket_depth = 0
    brace_depth = 0
    for ch in text:
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "[":
            bracket_depth += 1
        elif ch == "]":
            bracket_depth -= 1
            if bracket_depth < 0:
                raise ValueError("Unbalanced ']' in TOML value")
        elif ch == "{":
            brace_depth += 1
        elif ch == "}":
            brace_depth -= 1
            if brace_depth < 0:
                raise ValueError("Unbalanced '}' in TOML value")
    if in_double or in_single or escaped:
        raise ValueError("Unterminated string in TOML value")
    if bracket_depth != 0 or brace_depth != 0:
        raise ValueError("Unbalanced brackets or braces in TOML value")


def loads(text: str, *, strict: bool = False) -> dict[str, Any]:
    """Parse a TOML document string into nested dictionaries."""
    root: dict[str, Any] = {}
    current_table: dict[str, Any] = root
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        raw_line = _strip_comment(lines[idx]).strip()
        idx += 1
        if not raw_line:
            continue
        if raw_line.startswith("[[") and raw_line.endswith("]]"):
            if strict:
                _validate_balanced(raw_line)
            path = _parse_key_path(raw_line[2:-2])
            if not path:
                if strict:
                    raise ValueError(f"Invalid TOML array table header: {raw_line}")
                continue
            parent = _ensure_table(root, path[:-1])
            arr = parent.setdefault(path[-1], [])
            if not isinstance(arr, list):
                arr = []
                parent[path[-1]] = arr
            entry: dict[str, Any] = {}
            arr.append(entry)
            current_table = entry
            continue
        if raw_line.startswith("[") and raw_line.endswith("]"):
            if strict:
                _validate_balanced(raw_line)
            path = _parse_key_path(raw_line[1:-1])
            if path:
                current_table = _ensure_table(root, path)
            elif strict:
                raise ValueError(f"Invalid TOML table header: {raw_line}")
            continue
        kv = _split_top_level(raw_line, "=")
        if len(kv) < 2:
            if strict:
                raise ValueError(f"Malformed TOML line: {raw_line}")
            continue
        key_path = _parse_key_path(kv[0])
        if not key_path:
            if strict:
                raise ValueError(f"Malformed TOML key in line: {raw_line}")
            continue
        val_str = "=".join(kv[1:]).strip()
        # Handle simple multi-line arrays
        while (
            val_str.startswith("[")
            and not val_str.endswith("]")
            and idx < len(lines)
        ):
            nxt_line = _strip_comment(lines[idx]).strip()
            idx += 1
            if nxt_line:
                val_str = f"{val_str} {nxt_line}"
        if strict:
            _validate_balanced(val_str)
        _assign_nested(current_table, key_path, _parse_value(val_str))
    return root


def load_file(path: Path, *, strict: bool = False) -> dict[str, Any]:
    """Read and parse a TOML file."""
    return loads(path.read_text(encoding="utf-8"), strict=strict)


def format_toml_value(value: Any) -> str:
    """Serialize a scalar/array/inline-table value to TOML syntax."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        escaped = (
            value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t")
        )
        return f'"{escaped}"'
    if isinstance(value, list):
        return "[" + ", ".join(format_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        entries = []
        for k, v in value.items():
            key = k if re.match(r"^[A-Za-z0-9_-]+$", k) else format_toml_value(k)
            entries.append(f"{key} = {format_toml_value(v)}")
        return "{ " + ", ".join(entries) + " }"
    raise TypeError(f"Unsupported TOML value type: {type(value).__name__}")
