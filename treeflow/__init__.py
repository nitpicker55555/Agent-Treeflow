"""treeflow — browse and resume any node in your local Claude Code or Codex
CLI conversation tree, including abandoned sibling branches that stock
`--resume` can't reach natively.

Quick usage:
    treeflow                       interactive list of conversations in current dir
    treeflow -L                    only branch tails (leaf nodes)
    treeflow search "browser"      keyword search across prompts
    treeflow resume <uuid-prefix>  generate resume command for a specific node
    treeflow -x                    after picking, exec the agent CLI for you
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

__version__ = "0.2.0"

try:
    import tomllib  # 3.11+ stdlib
except ImportError:  # pragma: no cover  -- 3.10 fallback
    tomllib = None  # type: ignore[assignment]

try:
    from compression import zstd  # 3.14+ stdlib
except ImportError:
    try:
        from backports import zstd  # type: ignore[no-redef]
    except ImportError:
        zstd = None  # type: ignore[assignment]

# What reading a rollout can fail with. A damaged .zst is not an OSError.
_READ_ERRORS: Tuple[type, ...] = (OSError, EOFError) + ((zstd.ZstdError,) if zstd else ())


# ---------- config ----------

_CONFIG_DEFAULTS: Dict[str, Any] = {
    "page_size": 50,
    "tool": "claude",                    # which agent CLI to target by default
    "paths": {
        "claude_projects_dir": "~/.claude/projects",
        "codex_sessions_dir": "~/.codex/sessions",
    },
    "browser": {
        "default_view": "tree",
        "tree_order": "oldest_first",
        # When true, picking a node in the interactive browser immediately
        # execs the agent CLI on the resume target instead of just printing
        # the command. Same as passing `-x` / `--exec` at the top level.
        "auto_exec": False,
    },
    "debug": {"log_keys": False},
}


def _load_config() -> Dict[str, Any]:
    """Layer config: in-code defaults → bundled treeflow.toml → user override.

    User override paths (first that exists wins, after defaults+bundled):
      $TREEFLOW_CONFIG    — explicit path, if set
      ~/.config/treeflow/treeflow.toml
      ~/.treeflow.toml

    Missing keys at any layer fall through to the previous layer, so old
    user configs keep working after we add fields."""
    candidates: List[Path] = [Path(__file__).parent / "treeflow.toml"]
    env_override = os.environ.get("TREEFLOW_CONFIG")
    if env_override:
        candidates.append(Path(env_override).expanduser())
    candidates.append(Path.home() / ".config" / "treeflow" / "treeflow.toml")
    candidates.append(Path.home() / ".treeflow.toml")

    merged: Dict[str, Any] = {k: (dict(v) if isinstance(v, dict) else v)
                              for k, v in _CONFIG_DEFAULTS.items()}
    if tomllib is None:
        return merged
    for path in candidates:
        if not path.exists():
            continue
        try:
            with path.open("rb") as f:
                data = tomllib.load(f)
        except Exception:  # noqa: BLE001  -- malformed config never crashes treeflow
            continue
        for k, v in data.items():
            if isinstance(v, dict) and isinstance(merged.get(k), dict):
                merged[k] = {**merged[k], **v}
            else:
                merged[k] = v
    return merged


_CONFIG = _load_config()


def _cfg(*keys: str, default: Any = None) -> Any:
    """Walk into _CONFIG by section + key. _cfg('browser', 'tree_order')."""
    cur: Any = _CONFIG
    for k in keys:
        if not isinstance(cur, dict) or k not in cur:
            return default
        cur = cur[k]
    return cur


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _vwidth(s: str) -> int:
    """Display cells for `s` after stripping ANSI escapes. Counts East Asian
    Wide/Fullwidth chars (CJK, fullwidth punctuation) as 2 cells."""
    plain = _ANSI_RE.sub("", s)
    n = 0
    for c in plain:
        n += 2 if unicodedata.east_asian_width(c) in ("W", "F") else 1
    return n


def _truncate_w(s: str, max_w: int, ellipsis: str = "…") -> str:
    """Truncate raw text (no ANSI inside) so visual width ≤ max_w."""
    if max_w <= 0:
        return ""
    n = 0
    out = []
    cap = max(1, max_w - _vwidth(ellipsis))
    for c in s:
        cw = 2 if unicodedata.east_asian_width(c) in ("W", "F") else 1
        if n + cw > cap:
            return "".join(out) + ellipsis
        out.append(c)
        n += cw
    return "".join(out)


def _under_env(var: str, sub: str) -> str:
    """`$var/sub` when the CLI's own "my home is elsewhere" variable is set. The
    command we print runs in this same environment, so a session found anywhere
    else is one that command could not open."""
    home = os.environ.get(var)
    return os.path.join(home, sub) if home else ""


CLAUDE_PROJECTS_DIR = Path(
    os.environ.get("CLAUDE_PROJECTS_DIR")
    or _under_env("CLAUDE_CONFIG_DIR", "projects")
    or os.path.expanduser(_cfg("paths", "claude_projects_dir",
                               default="~/.claude/projects"))
).expanduser()

# Prompts typed *while* Claude is working are folded into the running turn and never written to
# the session jsonl — so a tree built from transcripts alone silently drops them. They do survive
# in the prompt history, with a session id and a timestamp, which is enough to put them back.
CLAUDE_HISTORY_FILE = Path(
    os.environ.get("CLAUDE_HISTORY_FILE")
    or _under_env("CLAUDE_CONFIG_DIR", "history.jsonl")
    or os.path.expanduser(_cfg("paths", "claude_history_file",
                               default="~/.claude/history.jsonl"))
).expanduser()


# Sentinel returned by pickers when the user wants to back up one layer.
# `None` keeps meaning "quit the whole interactive flow".
class _BackSentinel:
    def __repr__(self) -> str: return "BACK"


BACK = _BackSentinel()


# ---------- ansi colors ----------

_USE_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(text: str, code: str) -> str:
    return f"\x1b[{code}m{text}\x1b[0m" if _USE_COLOR else text


def dim(t: str) -> str: return _c(t, "2")
def bold(t: str) -> str: return _c(t, "1")
def purple(t: str) -> str: return _c(t, "35")
def green(t: str) -> str: return _c(t, "32")
def cyan(t: str) -> str: return _c(t, "36")
def yellow(t: str) -> str: return _c(t, "33")
def red(t: str) -> str: return _c(t, "31")


# ---------- resume-command extras ----------
#
# Flags each agent CLI wants appended to the resume command. Claude Code
# needs `--dangerously-skip-permissions` so a resumed session doesn't stall
# on the tool-permission prompt for every previously-approved tool call.
# Codex doesn't have an equivalent switch; leave empty.

_CLAUDE_RESUME_FLAGS: Tuple[str, ...] = ("--dangerously-skip-permissions",)
_CODEX_RESUME_FLAGS: Tuple[str, ...] = ()


# ---------- clipboard ----------

def _copy_to_clipboard(text: str) -> bool:
    """Best-effort clipboard write. macOS uses pbcopy; Linux tries xclip then
    xsel. Returns True on success, False if no supported utility is on PATH."""
    for cmd in (["pbcopy"],
                ["xclip", "-selection", "clipboard"],
                ["xsel", "--clipboard", "--input"]):
        try:
            proc = subprocess.run(cmd, input=text.encode("utf-8"),
                                  timeout=2, check=False)
            if proc.returncode == 0:
                return True
        except (FileNotFoundError, subprocess.SubprocessError, OSError):
            continue
    return False


# ---------- path / slug ----------

# Claude cuts a longer folder name here and appends a hash of the whole path.
_CLAUDE_SLUG_MAX = 200


def slug_for(path: str) -> str:
    """The folder name Claude Code files a working directory under: every
    character that is not an ASCII letter or digit becomes one `-`. Mapping only
    `/` and `_` missed every project with a dot, a space or a non-English name
    in its path."""
    p = str(path).rstrip("/") or "/"
    # Claude counts UTF-16 units, so an emoji is two dashes, not one.
    data = p.encode("utf-16-le", "surrogatepass")
    units = [data[i] | data[i + 1] << 8 for i in range(0, len(data), 2)]
    slug = "".join(chr(u) if u < 128 and chr(u).isalnum() else "-" for u in units)
    if len(slug) <= _CLAUDE_SLUG_MAX:
        return slug
    h = 0
    for u in units:                    # Java's String.hashCode, printed in base 36
        h = (h * 31 + u) & 0xFFFFFFFF
    h = abs(h - (1 << 32) if h >= 1 << 31 else h)
    digits = ""
    while h:
        h, d = divmod(h, 36)
        digits = "0123456789abcdefghijklmnopqrstuvwxyz"[d] + digits
    return f"{slug[:_CLAUDE_SLUG_MAX]}-{digits or '0'}"


def project_dir_for(path: str) -> Path:
    d = CLAUDE_PROJECTS_DIR / slug_for(path)
    if d.is_dir():
        return d
    # Claude files by the real path; `-p /tmp/x` on a Mac names /private/tmp/x.
    real = CLAUDE_PROJECTS_DIR / slug_for(os.path.realpath(path))
    return real if real.is_dir() else d


# ---------- jsonl parsing ----------

def _user_text(content) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: List[str] = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                t = str(b.get("text") or "").strip()
                if t:
                    parts.append(t)
        return "\n".join(parts)
    return ""


def _starts_turn(msg: dict) -> bool:
    """A user record that opens a turn — typed or not. Where a synthesized
    session stops reading forward, so it ends on the target's own reply rather
    than running on through every scheduled check and notice after it."""
    if msg.get("type") != "user":
        return False
    content = (msg.get("message") or {}).get("content")
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                return False
    return bool(_user_text(content))


def _is_user_prompt(msg: dict) -> bool:
    """A turn someone typed — a node of the tree.

    Not the records Claude writes into the user role on its own: the caveat
    before a local command, image placeholders, auto-continuations (isMeta), and
    background-task / fork notices and scheduled `/loop` checks (promptSource
    "system", or on older builds only the <task-notification> wrapper). As nodes
    they made branches out of bookkeeping — a `/fork` grew two children that were
    its own notices."""
    if not _starts_turn(msg):
        return False
    if msg.get("isMeta") or msg.get("promptSource") == "system":
        return False
    content = (msg.get("message") or {}).get("content")
    return not _user_text(content).startswith("<task-notification>")


# Written as a `last-prompt` leaf right after a rewind (2.1.302), meaning "no
# pinned leaf": Claude's loader finds no such message and falls back to the
# last non-sidechain message in the file, which is where resume then lands.
_CLAUDE_UNPINNED_LEAF = "00000000-0000-0000-0000-000000000000"


def load_project(project_dir: Path) -> Tuple[Dict[str, Tuple[dict, str]], Dict[str, str]]:
    """Read every jsonl in project_dir.

    Returns (by_uuid, session_leaf):
      by_uuid[uuid] = (parsed_msg, raw_jsonl_line)
      session_leaf[sid] = latest leafUuid recorded in <sid>.jsonl's last-prompt events
    """
    by_uuid: Dict[str, Tuple[dict, str]] = {}
    session_leaf: Dict[str, str] = {}
    for jsonl_path in sorted(project_dir.glob("*.jsonl")):
        sid = jsonl_path.stem
        last_message: Optional[str] = None
        try:
            with jsonl_path.open("r", encoding="utf-8", errors="replace") as f:
                for raw in f:
                    line = raw.rstrip("\n")
                    stripped = line.strip()
                    if not stripped.startswith("{"):
                        continue
                    try:
                        d = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if d.get("type") == "last-prompt" and d.get("leafUuid"):
                        session_leaf[sid] = d["leafUuid"]
                        continue
                    u = d.get("uuid")
                    if u and not d.get("isSidechain"):
                        last_message = u
                    if u and u not in by_uuid:
                        by_uuid[u] = (d, line)
        except OSError:
            continue
        # A rewound session's pin points nowhere on purpose. Left as-is, the
        # session resolved to no node and its real landing point lost its ★.
        if session_leaf.get(sid) == _CLAUDE_UNPINNED_LEAF:
            if last_message:
                session_leaf[sid] = last_message
            else:
                del session_leaf[sid]
    return by_uuid, session_leaf


def build_nodes(
    by_uuid: Dict[str, Tuple[dict, str]],
    session_leaf: Dict[str, str],
):
    """Return (nodes_by_uuid, native_reachable_set)."""
    user_uuids = [u for u, (m, _) in by_uuid.items() if _is_user_prompt(m)]

    def find_user_parent(uid: str) -> Optional[str]:
        cur = by_uuid.get(uid)
        if not cur:
            return None
        parent = cur[0].get("parentUuid")
        seen: set = set()
        while parent and parent not in seen:
            seen.add(parent)
            p = by_uuid.get(parent)
            if not p:
                return None
            if _is_user_prompt(p[0]):
                return parent
            parent = p[0].get("parentUuid")
        return None

    nodes: Dict[str, dict] = {}
    for u in user_uuids:
        m, _ = by_uuid[u]
        nodes[u] = {
            "uuid": u,
            "parent": find_user_parent(u),
            "children": [],
            "text": _user_text((m.get("message") or {}).get("content")),
            "timestamp": m.get("timestamp") or "",
            "session_id": m.get("sessionId") or "",
            "cwd": m.get("cwd") or "",
            # session id whose stock --resume natively lands here (None if not native)
            "native_session_id": None,
            # assistant reply text whose nearest user-prompt ancestor is this node;
            # populated in the answer-aggregation pass below. Used by the browser's
            # "search prompts + replies" mode.
            "answer_text": "",
        }
    for u, n in nodes.items():
        if n["parent"] and n["parent"] in nodes:
            nodes[n["parent"]]["children"].append(u)

    # Aggregate assistant text per user node so the browser can search replies
    # too. For each non-user msg, walk up parentUuid until we hit a user prompt
    # ancestor — that node "owns" the reply. Done in one pass over by_uuid.
    answer_buf: Dict[str, List[str]] = {u: [] for u in user_uuids}
    for uid, (msg, _line) in by_uuid.items():
        if _is_user_prompt(msg):
            continue
        if msg.get("type") != "assistant":
            continue
        owner = find_user_parent(uid)
        if not owner or owner not in answer_buf:
            continue
        content = (msg.get("message") or {}).get("content")
        if isinstance(content, str) and content.strip():
            answer_buf[owner].append(content.strip())
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    t = str(block.get("text") or "").strip()
                    if t:
                        answer_buf[owner].append(t)
    for u, parts in answer_buf.items():
        if parts:
            nodes[u]["answer_text"] = "\n".join(parts)

    # native_reachable: set of user-prompt uuids that --resume <sid> physically lands on
    native_reachable: set = set()
    for sid, leaf in session_leaf.items():
        cur = leaf
        seen: set = set()
        while cur and cur not in seen:
            seen.add(cur)
            m = by_uuid.get(cur)
            if not m:
                break
            if _is_user_prompt(m[0]):
                native_reachable.add(cur)
                if cur in nodes and nodes[cur]["native_session_id"] is None:
                    nodes[cur]["native_session_id"] = sid
                break
            cur = m[0].get("parentUuid")

    return nodes, native_reachable


def load_queued_prompts(session_ids: set) -> Dict[str, List[dict]]:
    """Prompts from ~/.claude/history.jsonl for the given sessions, oldest first.

    Returns sid -> [{"text", "ms"}]. These are *all* prompts the user typed, including the ones
    that reached the transcript; the caller drops the ones it already has as nodes.
    """
    out: Dict[str, List[dict]] = {}
    if not session_ids or not CLAUDE_HISTORY_FILE.exists():
        return out
    try:
        with CLAUDE_HISTORY_FILE.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sid = d.get("sessionId")
                if sid not in session_ids:
                    continue
                text = (d.get("display") or "").strip()
                if not text:
                    continue
                try:
                    ms = float(d.get("timestamp") or 0)
                except (TypeError, ValueError):
                    ms = 0.0
                out.setdefault(sid, []).append({"text": text, "ms": ms})
    except OSError:
        return {}
    for sid in out:
        out[sid].sort(key=lambda e: e["ms"])
    return out


def _ts_ms(ts: str) -> float:
    """ISO8601 (with or without fractional seconds, trailing Z) -> epoch ms."""
    if not ts:
        return 0.0
    t = ts.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(t).timestamp() * 1000
    except ValueError:
        return 0.0


def attach_queued_prompts(nodes: Dict[str, dict]) -> int:
    """Hang each mid-turn prompt off the turn that was running when it was typed.

    They are annotations, not nodes: no uuid exists for them in any transcript, so `--resume`
    cannot land on one, and inventing a child would fabricate a branch that never happened.
    Returns how many were recovered.
    """
    sessions = {n.get("session_id") for n in nodes.values() if n.get("session_id")}
    history = load_queued_prompts(sessions)
    if not history:
        return 0

    by_session: Dict[str, List[dict]] = {}
    for n in nodes.values():
        sid = n.get("session_id")
        if sid:
            by_session.setdefault(sid, []).append(n)
    for sid in by_session:
        by_session[sid].sort(key=lambda n: _ts_ms(n.get("timestamp") or ""))

    recovered = 0
    for sid, entries in history.items():
        owned = by_session.get(sid) or []
        if not owned:
            continue
        known = {(n.get("text") or "").strip() for n in owned}
        for e in entries:
            if e["text"] in known:
                continue                       # this one did reach the transcript
            owner = None
            for n in owned:                    # the last turn that had already started
                if _ts_ms(n.get("timestamp") or "") <= e["ms"]:
                    owner = n
                else:
                    break
            if owner is None:
                continue                       # typed before this project's first recorded turn
            owner.setdefault("queued", []).append(e)
            recovered += 1
    return recovered


# ---------- resume (synthetic jsonl) ----------

def write_synthetic_session(project_dir: Path, target_uuid: str,
                            by_uuid: Dict[str, Tuple[dict, str]]) -> Tuple[str, int, Path]:
    """Walk parentUuid from target back to root + collect target's reply
    chain forward, write a fresh <new-sid>.jsonl pinning the active leaf at
    the end of that reply chain. Without the forward walk the resumed
    conversation would end at the user prompt with no assistant response
    visible — Claude's --resume only walks BACKWARD via parentUuid from
    leafUuid, so the reply events must be reachable from a descendant leaf.

    Returns (new_sid, chain_length, file_path)."""
    # Back chain: target + all ancestors via parentUuid, oldest first.
    back_chain: List[str] = []
    cur: Optional[str] = target_uuid
    seen: set = set()
    while cur and cur not in seen:
        seen.add(cur)
        entry = by_uuid.get(cur)
        if not entry:
            break
        back_chain.append(entry[1])
        cur = entry[0].get("parentUuid")
    back_chain.reverse()

    # Forward chain: every non-user-prompt descendant of target (the
    # assistant reply chain + tool_use/tool_result events that belong to
    # this turn). Stopping at user-prompt children means we don't pull in
    # the next turn or sibling branches. BFS so multi-step asst/tool/asst
    # sequences are fully captured.
    children_index: Dict[str, List[str]] = {}
    for uid, (msg, _) in by_uuid.items():
        p = msg.get("parentUuid")
        if p:
            children_index.setdefault(p, []).append(uid)

    forward_uuids: List[str] = []
    visited: set = {target_uuid}
    queue: List[str] = [target_uuid]
    while queue:
        u = queue.pop(0)
        for child in children_index.get(u, []):
            if child in visited:
                continue
            entry = by_uuid.get(child)
            if not entry or _starts_turn(entry[0]):
                continue
            visited.add(child)
            forward_uuids.append(child)
            queue.append(child)

    # Emit forward events sorted by their own timestamp so the file reads
    # chronologically (matches the original jsonl's natural order).
    forward_uuids.sort(key=lambda u: by_uuid[u][0].get("timestamp") or "")
    forward_lines = [by_uuid[u][1] for u in forward_uuids]

    # Pick the leaf for last-prompt: the latest-timestamp forward event,
    # or target itself if the prompt has no reply (interrupted before any
    # asst output).
    if forward_uuids:
        leaf_uuid = forward_uuids[-1]
    else:
        leaf_uuid = target_uuid

    new_sid = str(uuid.uuid4())
    new_path = project_dir / f"{new_sid}.jsonl"

    target_msg, _ = by_uuid[target_uuid]
    raw_content = (target_msg.get("message") or {}).get("content")
    target_text = ""
    if isinstance(raw_content, str):
        target_text = raw_content
    elif isinstance(raw_content, list):
        for b in raw_content:
            if isinstance(b, dict) and b.get("type") == "text":
                t = str(b.get("text") or "").strip()
                if t:
                    target_text = t
                    break

    last_prompt = json.dumps({
        "type": "last-prompt",
        "lastPrompt": target_text,
        "leafUuid": leaf_uuid,
        "sessionId": new_sid,
    }, ensure_ascii=False)

    chain = back_chain + forward_lines
    with new_path.open("w", encoding="utf-8") as f:
        for line in chain:
            f.write(line + "\n")
        f.write(last_prompt + "\n")

    return new_sid, len(chain), new_path


def emit_resume(project_dir: Path, node: dict, by_uuid: Dict[str, Tuple[dict, str]],
                exec_after: bool) -> None:
    # Native shortcut: when this node is the leafUuid resolution of some session
    # that already exists on disk, stock `claude --resume <that-session>` lands
    # exactly here. No need to write a synthetic file.
    def _cmd_str(sid: str) -> str:
        return " ".join(["claude", "--resume", sid, *_CLAUDE_RESUME_FLAGS])

    def _exec(sid: str) -> None:
        argv = ["claude", "--resume", sid, *_CLAUDE_RESUME_FLAGS]
        try:
            os.execvp("claude", argv)
        except FileNotFoundError:
            print(red("  ! `claude` not found — install Claude Code CLI and put it on PATH"))
            sys.exit(2)

    native_sid = node.get("native_session_id") if isinstance(node, dict) else None
    if native_sid:
        print()
        print(green(f"  ✓ native resume target — using original session, no file written"))
        print(bold(f"  $ {_cmd_str(native_sid)}"))
        print()
        if exec_after:
            print(dim("  → exec…"))
            _exec(native_sid)
        return

    new_sid, chain_len, new_path = write_synthetic_session(project_dir, node["uuid"], by_uuid)
    print()
    print(green(f"  ✓ synthesized session ({chain_len}-link chain) → {new_path.name}"))
    print(bold(f"  $ {_cmd_str(new_sid)}"))
    print()
    if exec_after:
        print(dim("  → exec…"))
        _exec(new_sid)


# ---------- codex (~/.codex/sessions/) ----------
#
# Codex files each conversation as rollouts under
# `~/.codex/sessions/YYYY/MM/DD/rollout-<ts>-<thread-id>.jsonl` (`.jsonl.zst` once
# it has gone cold), a linear event log with no parentUuid threading. How one
# rollout relates to another has changed underneath us twice:
#
# - Older forks COPIED the parent's turns into the new file and recorded only
#   `session_meta.forked_from_id` — not where the fork happened.
# - Paginated rollouts (0.147+) REFERENCE the parent instead. The fork's head
#   carries `history_base = {thread_id: <rollout id>, end_ordinal_exclusive,
#   end_byte_offset}` and the file holds only what came after the fork, so read
#   on its own it is a conversation that starts mid-air.
# - Esc Esc (0.155+, `thread/revert`) keeps the thread id and starts a new
#   rollout `rollout-<ts>-<thread-id>_<rollout-id>.jsonl` whose history_base
#   cuts the old file just before the reverted turn. The old file stays intact,
#   abandoned turns included, and the thread resumes from the newest file. Two
#   files, one thread id: keyed by thread id, the segment silently replaced the
#   original and every turn before the revert vanished from the tree.
#
# So rollouts are keyed by ROLLOUT id (the part after `_`, else the thread id —
# which keeps every pre-revert node address unchanged), a rollout's history is
# its history_base chain plus its own lines, and a turn seen through several
# rollouts (a copy, or a shared base) is one node: identity is a chain hash over
# the prompt text so far, the way FleetView's CodexTree does it. Codex has no
# native way to land a resume mid-session — for those we synthesize a
# standalone rollout pinned to a new session id.

CODEX_SESSIONS_DIR = Path(
    os.environ.get("CODEX_SESSIONS_DIR")
    or _under_env("CODEX_HOME", "sessions")
    or os.path.expanduser(_cfg("paths", "codex_sessions_dir",
                               default="~/.codex/sessions"))
).expanduser()

# Archiving moves a thread's rollouts here, and a fork's history_base can still
# point into it — Codex looks a base up in both places (list.rs,
# find_rollout_path_by_rollout_id).
CODEX_ARCHIVED_DIR = CODEX_SESSIONS_DIR.parent / "archived_sessions"

_UUID_RE = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
# Codex's own parse (rollout_file_name.rs): 19-char timestamp, then the thread
# id, then `_<rollout id>` only when the two differ.
_CODEX_ROLLOUT_NAME = re.compile(
    rf"^rollout-(\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}-\d{{2}}-\d{{2}})-({_UUID_RE})(?:_({_UUID_RE}))?\.jsonl(?:\.zst)?$")


def _codex_name_ids(path: Path) -> Optional[Tuple[str, str]]:
    """(thread id, rollout id) from a rollout's filename, or None if it is not one."""
    m = _CODEX_ROLLOUT_NAME.match(path.name)
    if not m:
        return None
    return m.group(2), m.group(3) or m.group(2)


_ZST_SKIPPED = False


def _codex_open(path: Path) -> Any:
    """A rollout opened for reading bytes, compressed or not.

    Codex compresses rollouts it has not touched for a while, in place, to
    `<name>.jsonl.zst`. Offsets recorded elsewhere (`history_base`) count the
    uncompressed bytes, which is what reading through this gives."""
    if path.suffix != ".zst":
        return path.open("rb")
    if zstd is None:
        global _ZST_SKIPPED
        if not _ZST_SKIPPED:
            _ZST_SKIPPED = True
            print(yellow("  ! skipping compressed Codex sessions (.jsonl.zst): "
                         "needs Python 3.14+ or `pip install backports.zstd`"), file=sys.stderr)
        raise OSError(f"no zstd support to read {path.name}")
    return io.BufferedReader(zstd.ZstdFile(path, "rb"))


def _codex_rollouts_under(root: Path) -> List[Path]:
    """Every rollout below `root`, one entry each. While Codex swaps a file for
    its compressed copy both exist for a moment; the plain one wins."""
    if not root.exists():
        return []
    plain = set(root.rglob("*.jsonl"))
    packed = (p for p in root.rglob("*.jsonl.zst") if p.with_suffix("") not in plain)
    return sorted([*plain, *packed])


def _codex_session_files() -> List[Path]:
    return _codex_rollouts_under(CODEX_SESSIONS_DIR)


_CODEX_ROLLOUT_INDEX: Optional[Dict[str, Path]] = None


def _codex_rollout_index() -> Dict[str, Path]:
    """rollout id → file, over sessions/ and archived_sessions/. Names only, no IO."""
    global _CODEX_ROLLOUT_INDEX
    if _CODEX_ROLLOUT_INDEX is None:
        index: Dict[str, Path] = {}
        for root in (CODEX_SESSIONS_DIR, CODEX_ARCHIVED_DIR):
            for p in _codex_rollouts_under(root):
                ids = _codex_name_ids(p)
                if ids:
                    index.setdefault(ids[1], p)
        _CODEX_ROLLOUT_INDEX = index
    return _CODEX_ROLLOUT_INDEX


def _codex_read_session_meta(jsonl_path: Path) -> Optional[dict]:
    """Read the first line of a Codex rollout — `session_meta`. Returns the
    payload dict (with `id`, `cwd`, `forked_from_id`, `history_base`, …) or None
    if the file is malformed."""
    try:
        with _codex_open(jsonl_path) as f:
            line = f.readline()
        d = json.loads(line.decode("utf-8", errors="replace"))
    except (*_READ_ERRORS, json.JSONDecodeError):
        return None
    if d.get("type") != "session_meta":
        return None
    return d.get("payload") or {}


def _codex_is_real_user_text(text: str) -> bool:
    """Codex injects `<environment_context>` and `<turn_aborted>` blocks as
    role=user messages. Filter them out — we only want messages the human typed."""
    if not text:
        return False
    t = text.strip()
    if t.startswith("<environment_context>"):
        return False
    if t.startswith("<turn_aborted>"):
        return False
    return True


def _codex_extract_text(payload: dict) -> str:
    """Concatenate text from a response_item.payload's content blocks."""
    parts: List[str] = []
    for c in (payload.get("content") or []):
        if not isinstance(c, dict):
            continue
        t = c.get("text") or c.get("input_text") or c.get("output_text") or ""
        if t:
            parts.append(t)
    return "\n".join(parts).strip()


def _codex_parse_session_prompts(jsonl_path: Path) -> List[dict]:
    """One pass over a rollout: one entry per real user prompt, with the
    assistant text that answered it folded in.

    `n` is the prompt's index within THIS file — the second half of a node's
    address, which FleetView's search index numbers identically. `byte` is
    where the prompt's line starts, which is what a history_base cuts on."""
    prompts: List[dict] = []
    answers: Dict[int, List[str]] = {}
    try:
        with _codex_open(jsonl_path) as f:
            offset = 0
            for i, raw in enumerate(f):
                start = offset
                offset += len(raw)
                # Only message items carry a role, and a rollout is mostly tool
                # traffic — rejecting on the bytes skips decoding nearly all of it.
                if i == 0 or b'"role"' not in raw:
                    continue
                try:
                    d = json.loads(raw.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                if d.get("type") != "response_item":
                    continue
                p = d.get("payload") or {}
                if p.get("type") != "message":
                    continue
                role = p.get("role")
                if role == "user":
                    text = _codex_extract_text(p)
                    if not _codex_is_real_user_text(text):
                        continue
                    prompts.append({
                        "n": len(prompts),
                        "line": i,
                        "byte": start,
                        "ordinal": d.get("ordinal"),
                        "text": text,
                        "timestamp": d.get("timestamp") or "",
                    })
                elif role == "assistant" and prompts:
                    t = _codex_extract_text(p)
                    if t:
                        answers.setdefault(len(prompts) - 1, []).append(t)
    except _READ_ERRORS:
        return []
    for idx, parts in answers.items():
        prompts[idx]["answer"] = "\n".join(parts)
    return prompts


def _codex_session_entry(path: Path, meta: dict) -> dict:
    ids = _codex_name_ids(path)
    tid = meta.get("id") or (ids[0] if ids else path.stem)
    return {
        "session_id": tid,
        # A file named for one id is both its thread and its rollout; only a
        # revert's segment differs.
        "rollout_id": ids[1] if ids else tid,
        "session_file": str(path),
        "cwd": meta.get("cwd") or "",
        "timestamp": meta.get("timestamp") or "",
        "forked_from_id": meta.get("forked_from_id"),
        "history_base": meta.get("history_base") if isinstance(meta.get("history_base"), dict) else None,
        "thread_source": meta.get("thread_source"),
        # A thread another thread spawned — a multi-agent worker. Where Codex
        # says so has moved between versions (FleetView's CodexTree.readMeta).
        "is_worker": bool(meta.get("parent_thread_id")
                          or (isinstance(meta.get("source"), dict) and "subagent" in meta["source"])
                          or meta.get("thread_source") == "subagent"),
        "originator": meta.get("originator"),
        "model_provider": meta.get("model_provider"),
        "cli_version": meta.get("cli_version"),
        "prompts": _codex_parse_session_prompts(path),
    }


def _codex_load_sessions(cwd_filter: Optional[str], all_projects: bool = False) -> Dict[str, dict]:
    """Scan all Codex rollouts; return a dict keyed by ROLLOUT id with metadata,
    prompts (with line and byte offsets), and the source file path. When
    cwd_filter is set, restrict to rollouts whose session_meta cwd matches the
    filter (descendant match) unless all_projects is True."""
    sessions: Dict[str, dict] = {}
    try:
        cwd_resolved = Path(cwd_filter).resolve() if cwd_filter else None
    except OSError:
        cwd_resolved = None
    for path in _codex_session_files():
        meta = _codex_read_session_meta(path)
        if not meta or not meta.get("id"):
            continue
        sess_cwd = meta.get("cwd") or ""
        if cwd_resolved and not all_projects:
            try:
                sp = Path(sess_cwd).resolve() if sess_cwd else None
            except OSError:
                sp = None
            if sp is None:
                continue
            if sp != cwd_resolved:
                try:
                    sp.relative_to(cwd_resolved)
                except ValueError:
                    continue
        entry = _codex_session_entry(path, meta)
        sessions[entry["rollout_id"]] = entry
    return sessions


def _codex_rollout(rid: str, sessions: Dict[str, dict], extra: Dict[str, Optional[dict]]
                   ) -> Optional[dict]:
    """A rollout by id: one already loaded, else read from disk. A base can sit
    outside the cwd scope — a fork into a new worktree records the new folder
    while its history still lives in the old one."""
    if rid in sessions:
        return sessions[rid]
    if rid not in extra:
        path = _codex_rollout_index().get(rid)
        meta = _codex_read_session_meta(path) if path else None
        extra[rid] = _codex_session_entry(path, meta) if path and meta else None
    return extra[rid]


def _codex_history(sess: dict, sessions: Dict[str, dict], extra: Dict[str, Optional[dict]],
                   end: Optional[dict] = None, _seen: Optional[set] = None
                   ) -> List[Tuple[dict, dict]]:
    """(owning rollout, prompt) for every turn in this rollout's history, oldest
    first: its history_base chain, each base cut where the reference says, then
    its own prompts — themselves cut at `end` when this rollout is a base."""
    seen = set() if _seen is None else _seen
    if sess["rollout_id"] in seen:
        return []                      # a cycle is malformed; Codex refuses one too
    seen.add(sess["rollout_id"])
    out: List[Tuple[dict, dict]] = []
    base = sess.get("history_base")
    if base and base.get("thread_id"):
        parent = _codex_rollout(base["thread_id"], sessions, extra)
        if parent is not None:
            out = _codex_history(parent, sessions, extra, end=base, _seen=seen)
    own = sess["prompts"]
    if end is not None:
        cut_byte = end.get("end_byte_offset")
        cut_ord = end.get("end_ordinal_exclusive")
        if isinstance(cut_byte, int):
            own = [p for p in own if p["byte"] < cut_byte]
        elif isinstance(cut_ord, int):
            own = [p for p in own if p.get("ordinal") is not None and p["ordinal"] < cut_ord]
    out.extend((sess, p) for p in own)
    return out


def _codex_families(sessions: Dict[str, dict]) -> Dict[str, str]:
    """rollout id → the conversation it belongs to: the rollouts of one thread,
    whatever forked from it, and whatever its history_base points at.

    Turn identity is scoped to this. Two unrelated sessions that merely open
    with the same prompt ("继续") would otherwise hash alike and be drawn as one
    tree that branched."""
    parent: Dict[str, str] = {r: r for r in sessions}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    by_thread: Dict[str, List[str]] = {}
    for rid, s in sessions.items():
        by_thread.setdefault(s["session_id"], []).append(rid)
    for rids in by_thread.values():
        for r in rids[1:]:
            union(rids[0], r)
    for rid, s in sessions.items():
        # A worker repeats its parent's prompt and then does work of its own,
        # so the same prompt text is NOT the same turn there. Merged, fourteen
        # workers collapsed onto their parent's first prompt and `resume` on it
        # would have opened one of the workers.
        if s.get("is_worker"):
            continue
        # Linked through the parent's id even when the parent is out of scope:
        # two forks of one conversation share its turns either way, and kept
        # apart they hashed one base turn twice (see `_codex_build_nodes`). A
        # thread's id is also its first rollout's, so one key serves both.
        f = s.get("forked_from_id")
        if f:
            union(rid, by_thread[f][0] if f in by_thread else f)
        base = (s.get("history_base") or {}).get("thread_id")
        if base:
            union(rid, base)
    return {r: find(r) for r in sessions}


def _codex_build_nodes(sessions: Dict[str, dict]
                       ) -> Tuple[Dict[str, dict], set, Dict[str, str]]:
    """Map Codex's rollouts onto treeflow's node graph.

    Returns (nodes, native_reachable, aliases). A node is addressed
    `<rollout id>:<n>`, n counting user prompts in that file. A turn that several
    rollouts carry — a copied fork's prefix — is one node, at the address of the
    earliest rollout holding it; `aliases` maps the copies' addresses onto it so
    an address taken from any of them (a FleetView search hit) still opens.

    native_reachable = where stock `codex resume <thread>` lands: the last turn
    in the history of the thread's NEWEST rollout. A rollout a revert left behind
    is reachable only by synthesis."""
    extra: Dict[str, Optional[dict]] = {}
    families = _codex_families(sessions)
    # Oldest first, so the ORIGINAL of a shared prefix claims each turn and a
    # copy points at it.
    order = sorted(sessions.values(), key=lambda s: (s["timestamp"], s["session_file"]))

    nodes: Dict[str, dict] = {}
    aliases: Dict[str, str] = {}
    canonical: Dict[bytes, str] = {}           # chain hash → node id
    last_turn: Dict[str, Optional[str]] = {}   # rollout id → node id its history ends on
    newest: Dict[str, dict] = {}               # thread id → its current rollout
    for s in order:
        newest[s["session_id"]] = s
        # A worker contributes only its own prompts (see `_codex_families`).
        hist = ([(s, p) for p in s["prompts"]] if s.get("is_worker")
                else _codex_history(s, sessions, extra))
        # A fork that copied nothing it can be matched on (no history_base, no
        # shared prefix) still came from its parent: hang it where the parent
        # stood, as treeflow always has. Workers always hang there.
        fallback = None
        if s.get("forked_from_id") and (s.get("is_worker") or not s.get("history_base")):
            up = newest.get(s["forked_from_id"])
            fallback = last_turn.get(up["rollout_id"]) if up else None
        chain = hashlib.blake2b(families[s["rollout_id"]].encode(), digest_size=16).digest()
        prev: Optional[str] = None
        for idx, (owner, p) in enumerate(hist):
            chain = hashlib.blake2b(chain + b"\n" + p["text"].encode("utf-8", "replace"),
                                    digest_size=16).digest()
            addr = f"{owner['rollout_id']}:{p['n']}"
            nid = canonical.get(chain)
            if nid is None and addr in nodes:
                # The same physical turn reached under another chain — only possible
                # when families disagree. Rebuilding it would drop its children.
                nid = canonical[chain] = addr
            elif nid is None:
                nid = addr
                canonical[chain] = nid
                parent_id = prev if idx else fallback
                nxt = owner["prompts"][p["n"] + 1]["byte"] if p["n"] + 1 < len(owner["prompts"]) else None
                nodes[nid] = {
                    "uuid": nid,
                    "parent": parent_id,
                    "children": [],
                    "text": p["text"],
                    "timestamp": p["timestamp"] or "",
                    "session_id": owner["session_id"],
                    "cwd": owner.get("cwd") or "",
                    "native_session_id": None,
                    "answer_text": p.get("answer", ""),
                    # Driver-specific extras so `synthesize` can find the source.
                    "_codex_session_file": owner["session_file"],
                    "_codex_rollout_id": owner["rollout_id"],
                    "_codex_prompt_line": p["line"],
                    "_codex_prompt_index": p["n"],
                    "_codex_total_prompts": len(owner["prompts"]),
                    # Where the turn after this one starts in its own file: the
                    # synthesized rollout ends just before it.
                    "_codex_next_byte": nxt,
                }
                if parent_id and parent_id in nodes:
                    nodes[parent_id]["children"].append(nid)
            elif addr != nid:
                aliases.setdefault(addr, nid)
            prev = nid
        last_turn[s["rollout_id"]] = prev

    native_reachable: set = set()
    for tid, s in newest.items():
        leaf = last_turn.get(s["rollout_id"])
        if leaf:
            native_reachable.add(leaf)
            if nodes[leaf]["native_session_id"] is None:
                nodes[leaf]["native_session_id"] = tid
    return nodes, native_reachable, aliases


_CODEX_ORDINAL_RE = re.compile(r'^(\{"timestamp":"[^"]*","ordinal":)\d+')


def _codex_history_lines(path: Path, end_byte: Optional[int], _seen: Optional[set] = None
                         ) -> List[str]:
    """The raw lines of a rollout's history up to `end_byte`, its history_base
    chain first, with no rollout's head record among them."""
    seen = set() if _seen is None else _seen
    if path in seen:
        raise RuntimeError(f"history_base cycle at {path.name}")
    seen.add(path)
    try:
        with _codex_open(path) as f:
            data = f.read()
    except _READ_ERRORS as exc:
        raise RuntimeError(f"could not read {path.name}: {exc}")
    lines: List[Tuple[int, bytes]] = []
    offset = 0
    for raw in data.splitlines(keepends=True):
        lines.append((offset, raw))
        offset += len(raw)
    if not lines:
        return []
    try:
        meta = json.loads(lines[0][1].decode("utf-8", errors="replace")).get("payload") or {}
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"could not parse session_meta of {path.name}: {exc}")
    out: List[str] = []
    base = meta.get("history_base")
    if isinstance(base, dict) and base.get("thread_id"):
        base_path = _codex_rollout_index().get(base["thread_id"])
        if base_path is None:
            raise RuntimeError(f"history base {base['thread_id']} of {path.name} is not on disk")
        out = _codex_history_lines(base_path, base.get("end_byte_offset"), seen)
    for start, raw in lines[1:]:
        if end_byte is not None and start >= end_byte:
            break
        out.append(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
    return out


def _codex_write_synthetic(target: dict) -> Tuple[str, int, Path]:
    """Write a standalone rollout whose history ends on the chosen node's turn.
    Returns (new_sid, chain_length, new_path). The synthetic file is placed in
    `~/.codex/sessions/YYYY/MM/DD/rollout-<ts>-<new-sid>.jsonl` so codex's by-id
    lookup finds it.

    The node's own file may hold only part of its history — a fork or a revert
    references what came before — so the history_base chain is materialized
    into the new file, which then needs no base of its own."""
    src = Path(target["_codex_session_file"])
    try:
        with _codex_open(src) as f:
            meta = json.loads(f.readline().decode("utf-8", errors="replace"))
    except (*_READ_ERRORS, json.JSONDecodeError) as exc:
        raise RuntimeError(f"could not parse source session_meta: {exc}")
    # Keep the target's turn and the reply to it; stop where the next prompt starts.
    body = _codex_history_lines(src, target.get("_codex_next_byte"))
    if not body:
        raise RuntimeError("synthetic rollout would be empty")
    new_sid = str(uuid.uuid4())
    payload = meta.get("payload") or {}
    payload["id"] = new_sid
    if "session_id" in payload:
        payload["session_id"] = new_sid
    # Independent from here on: no parent to follow, no base to resolve. A
    # worker's head also says whose worker it is, and Codex then refuses it
    # ("cannot resume an unloaded multi-agent v2 sub-agent through its parent"),
    # so the synthesized thread is made a plain conversation.
    for k in ("forked_from_id", "forked_from_ordinal_exclusive", "history_base",
              "parent_thread_id", "subagent_history_start_ordinal",
              "agent_nickname", "agent_role", "agent_path"):
        payload.pop(k, None)
    if isinstance(payload.get("source"), dict) and "subagent" in payload["source"]:
        payload["source"] = "cli"
    if payload.get("thread_source") == "subagent":
        payload["thread_source"] = "user"
    now = datetime.now(timezone.utc)
    payload["timestamp"] = now.isoformat().replace("+00:00", "Z")
    meta["payload"] = payload
    meta["timestamp"] = payload["timestamp"]
    if "ordinal" in meta:
        meta["ordinal"] = 0
    chain = [json.dumps(meta, ensure_ascii=False)] + body
    # Paginated rollouts number every line, continuing across a history_base. The
    # stitched file drops each segment's head, so renumber it as the one
    # contiguous file it now is. Legacy lines carry no ordinal and are untouched.
    for i in range(1, len(chain)):
        chain[i] = _CODEX_ORDINAL_RE.sub(lambda m, i=i: f"{m.group(1)}{i}", chain[i], count=1)
    out_dir = CODEX_SESSIONS_DIR / now.strftime("%Y") / now.strftime("%m") / now.strftime("%d")
    out_dir.mkdir(parents=True, exist_ok=True)
    new_path = out_dir / f"rollout-{now.strftime('%Y-%m-%dT%H-%M-%S')}-{new_sid}.jsonl"
    new_path.write_text("\n".join(chain) + "\n", encoding="utf-8")
    return new_sid, len(chain), new_path


def _codex_emit_resume(node: dict, exec_after: bool) -> None:
    def _cmd_str(sid: str) -> str:
        return " ".join(["codex", "resume", sid, *_CODEX_RESUME_FLAGS])

    def _exec(sid: str) -> None:
        argv = ["codex", "resume", sid, *_CODEX_RESUME_FLAGS]
        try:
            os.execvp("codex", argv)
        except FileNotFoundError:
            print(red("  ! `codex` not found — install OpenAI Codex CLI and put it on PATH"))
            sys.exit(2)

    native_sid = node.get("native_session_id") if isinstance(node, dict) else None
    if native_sid:
        print()
        print(green(f"  ✓ native resume target — using original session, no file written"))
        print(bold(f"  $ {_cmd_str(native_sid)}"))
        print()
        if exec_after:
            print(dim("  → exec…"))
            _exec(native_sid)
        return

    new_sid, chain_len, new_path = _codex_write_synthetic(node)
    print()
    print(green(f"  ✓ synthesized rollout ({chain_len}-line chain) → {new_path.name}"))
    print(bold(f"  $ {_cmd_str(new_sid)}"))
    print()
    if exec_after:
        print(dim("  → exec…"))
        _exec(new_sid)


# ---------- driver dispatch ----------

class ClaudeDriver:
    """Wraps the Claude-Code data model so command code can stay tool-agnostic."""
    name = "claude"
    resume_verb = "claude --resume"
    resume_extra_flags: Tuple[str, ...] = _CLAUDE_RESUME_FLAGS

    def build_resume_cmd(self, sid: str) -> str:
        parts = ["claude", "--resume", sid, *self.resume_extra_flags]
        return " ".join(parts)

    def display_project(self, cwd: str) -> Path:
        return project_dir_for(cwd)

    def gather(self, cwd: str, scope_root: Optional[str]
               ) -> Tuple[Path, Dict[str, dict], set, Any]:
        pd = project_dir_for(cwd)
        if not pd.exists():
            print(red(f"Claude Code project directory not found: {pd}"), file=sys.stderr)
            print(dim(f"  (slug = {slug_for(cwd)})"), file=sys.stderr)
            sys.exit(2)
        by_uuid, session_leaf = load_project(pd)
        nodes, native = build_nodes(by_uuid, session_leaf)
        attach_queued_prompts(nodes)
        if scope_root:
            matches = [u for u in nodes if u.startswith(scope_root)]
            if not matches:
                print(red(f"scope root uuid {scope_root!r} not found in this project"), file=sys.stderr)
                sys.exit(2)
            if len(matches) > 1:
                print(red(f"scope root prefix {scope_root!r} is ambiguous"), file=sys.stderr)
                sys.exit(2)
            keep = _subtree(matches[0], nodes)
            nodes = {u: nodes[u] for u in keep}
            native = native & keep
        # Raw bag for `emit_resume`'s synthesis step.
        return pd, nodes, native, by_uuid

    def emit_resume(self, project_dir: Path, node: dict, raw: Any, exec_after: bool) -> None:
        emit_resume(project_dir, node, raw, exec_after)

    def prepare_resume(self, project_dir: Path, node: dict, raw: Any
                       ) -> Tuple[str, Optional[Path], int]:
        """Resolve the session id we'd resume into without execing. Returns
        (sid, file_path_or_None, chain_length). Native targets return the
        original sid and write no file. Non-native targets synthesize a fresh
        session file and return the new sid + path."""
        native_sid = node.get("native_session_id")
        if native_sid:
            return native_sid, None, 0
        new_sid, chain_len, new_path = write_synthetic_session(
            project_dir, node["uuid"], raw)
        return new_sid, new_path, chain_len

    def exec_resume(self, sid: str) -> None:
        argv = ["claude", "--resume", sid, *self.resume_extra_flags]
        try:
            os.execvp("claude", argv)
        except FileNotFoundError:
            print(red("  ! `claude` not found — install Claude Code CLI and put it on PATH"))
            sys.exit(2)

    def scan_roots(self, cwd: str, all_projects: bool) -> Tuple[List[dict], str]:
        return _scan_roots(cwd, all_projects=all_projects)


class CodexDriver:
    name = "codex"
    resume_verb = "codex resume"
    resume_extra_flags: Tuple[str, ...] = _CODEX_RESUME_FLAGS

    def build_resume_cmd(self, sid: str) -> str:
        parts = ["codex", "resume", sid, *self.resume_extra_flags]
        return " ".join(parts)

    def display_project(self, cwd: str) -> Path:
        # Codex doesn't have a per-cwd directory — show the actual cwd.
        return Path(cwd)

    def gather(self, cwd: str, scope_root: Optional[str]
               ) -> Tuple[Path, Dict[str, dict], set, Any]:
        sessions = _codex_load_sessions(cwd)
        if not sessions:
            print(red(f"no Codex sessions found under cwd {cwd!r}"), file=sys.stderr)
            print(dim(f"  scanned {CODEX_SESSIONS_DIR}"), file=sys.stderr)
            sys.exit(2)
        nodes, native, aliases = _codex_build_nodes(sessions)
        if scope_root:
            matches = _match_ids(scope_root, nodes, {"aliases": aliases})
            if not matches:
                print(red(f"scope root {scope_root!r} not found"), file=sys.stderr)
                sys.exit(2)
            if len(matches) > 1:
                print(red(f"scope root prefix {scope_root!r} is ambiguous"), file=sys.stderr)
                sys.exit(2)
            keep = _subtree(matches[0], nodes)
            nodes = {u: nodes[u] for u in keep}
            native = native & keep
        return Path(cwd), nodes, native, {"sessions": sessions, "aliases": aliases}

    def emit_resume(self, project_dir: Path, node: dict, raw: Any, exec_after: bool) -> None:
        _codex_emit_resume(node, exec_after)

    def prepare_resume(self, project_dir: Path, node: dict, raw: Any
                       ) -> Tuple[str, Optional[Path], int]:
        native_sid = node.get("native_session_id")
        if native_sid:
            return native_sid, None, 0
        new_sid, chain_len, new_path = _codex_write_synthetic(node)
        return new_sid, new_path, chain_len

    def exec_resume(self, sid: str) -> None:
        argv = ["codex", "resume", sid, *self.resume_extra_flags]
        try:
            os.execvp("codex", argv)
        except FileNotFoundError:
            print(red("  ! `codex` not found — install OpenAI Codex CLI and put it on PATH"))
            sys.exit(2)

    def scan_roots(self, cwd: str, all_projects: bool) -> Tuple[List[dict], str]:
        sessions = _codex_load_sessions(cwd, all_projects=all_projects)
        nodes, native, _aliases = _codex_build_nodes(sessions)
        roots: List[dict] = []
        # A root is a node with nothing above it — taken from the graph, not
        # from the files in scope. Forks, a revert's segments and copies show
        # up inside some root's tree; and a fork whose history lives under
        # another cwd (a new worktree) still gets a root here: its base's first
        # turn, which per-file scanning never saw, so the cwd read as empty.
        for root_id, root in nodes.items():
            if root.get("parent") in nodes:
                continue
            sub = _subtree(root_id, nodes)
            # Latest activity anywhere in the conversation, not just in this
            # file: after a revert the turns that matter are in the segment.
            last_id = max(sub, key=lambda u: nodes[u]["timestamp"] or "")
            roots.append({
                "root_uuid": root_id,
                "project_dir": root["_codex_session_file"],
                "cwd": root["cwd"],
                "slug": root["session_id"],
                "title": nodes[last_id]["text"],
                "root_text": root["text"],
                "latest_uuid": last_id,
                "first_seen": root["timestamp"],
                "last_active": nodes[last_id]["timestamp"],
                "node_count": len(sub),
                "native_in_subtree": sum(1 for u in sub if u in native),
                "native_at_root": root_id in native,
            })
        roots.sort(key=lambda r: r["last_active"], reverse=True)
        scope = (f"all of {CODEX_SESSIONS_DIR} ({len(sessions)} sessions)"
                 if all_projects else cwd)
        if not roots and not all_projects:
            scope = f"no Codex session at {cwd}"
        return roots, scope


_DRIVERS = {"claude": ClaudeDriver(), "codex": CodexDriver()}


def _get_driver(name: str):
    if name not in _DRIVERS:
        raise ValueError(f"unknown tool: {name!r}; choose one of {sorted(_DRIVERS)}")
    return _DRIVERS[name]


# ---------- listing / display ----------

def _format_time(ts: str) -> str:
    if not ts:
        return "—"
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
        return dt.strftime("%m-%d %H:%M")
    except ValueError:
        return ts[:16]


def _format_relative(ts: str) -> str:
    """Claude Code-style "21 minutes ago" / "1 week ago" rendering."""
    if not ts:
        return "—"
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return ts[:16]
    now = datetime.now(timezone.utc)
    secs = int((now - dt).total_seconds())
    if secs < 0:
        secs = 0
    if secs < 60:
        n = secs
        return f"{n} second{'s' if n != 1 else ''} ago"
    mins = secs // 60
    if mins < 60:
        return f"{mins} minute{'s' if mins != 1 else ''} ago"
    hours = mins // 60
    if hours < 24:
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = hours // 24
    if days < 7:
        return f"{days} day{'s' if days != 1 else ''} ago"
    weeks = days // 7
    if weeks < 5:
        return f"{weeks} week{'s' if weeks != 1 else ''} ago"
    months = days // 30
    if months < 12:
        return f"{months} month{'s' if months != 1 else ''} ago"
    years = days // 365
    return f"{years} year{'s' if years != 1 else ''} ago"


def _highlight(text: str, query: str) -> str:
    if not query or not _USE_COLOR:
        return text
    return re.sub(re.escape(query), lambda m: yellow(m.group()), text, flags=re.IGNORECASE)


def _emit(text: str, out) -> None:
    print(text, file=out)


def render_table(items: List[dict], native_reachable: set, out, highlight: str = "") -> None:
    if not items:
        _emit(dim("(empty)"), out)
        return
    cols = shutil.get_terminal_size((100, 20)).columns
    w_idx = max(2, len(str(len(items))))
    fixed = w_idx + 2 + 11 + 2 + 8 + 2 + 1 + 2 + 1 + 2
    text_w = max(30, cols - fixed - 1)

    _emit("", out)
    head = f"{'#'.rjust(w_idx)}  {'time':<11}  {'uuid':<8}  {'L':<1}  {'★':<1}  prompt"
    _emit(dim(head), out)
    _emit(dim("─" * min(cols - 1, len(head) + text_w)), out)
    for i, n in enumerate(items, 1):
        ts = _format_time(n["timestamp"])
        uid = n["uuid"][:8]
        leaf = green("·") if not n["children"] else " "
        nat = purple("★") if n["uuid"] in native_reachable else " "
        text = re.sub(r"\s+", " ", n["text"]).strip()
        text = _truncate_w(text, text_w)  # display-width aware (handles CJK)
        text = _highlight(text, highlight)
        _emit(f"{str(i).rjust(w_idx)}  {ts:<11}  {dim(uid)}  {leaf}  {nat}  {text}", out)
    _emit("", out)


def render_tree(roots: List[str], nodes: Dict[str, dict], native_reachable: set,
                out, highlight: str = "") -> None:
    """Compact-skeleton tree. Only forks + leaves + chain endpoints are shown.
       Long linear runs are collapsed to a `⋮ (N hidden)` line.

       Iterative to avoid Python's 1000-depth recursion limit on long chains.
    """
    cols = shutil.get_terminal_size((120, 20)).columns

    def sort_key(uid: str) -> str:
        return nodes[uid]["timestamp"] or ""

    def emit_line(prefix: str, glyph: str, uid: str) -> None:
        n = nodes[uid]
        ts = _format_time(n["timestamp"])
        uid_short = dim(n["uuid"][:8])
        nat = purple("★") if uid in native_reachable else " "
        leaf = green("·") if not n["children"] else " "
        text = re.sub(r"\s+", " ", n["text"]).strip()
        nq = len(n.get("queued") or ())
        head_len = len(prefix) + len(glyph) + 1 + 11 + 1 + 8 + 1 + 1 + 1 + (3 if nq else 0)
        avail = max(20, cols - head_len - 1)
        text = _truncate_w(text, avail)  # display-width aware (handles CJK), then color
        text = _highlight(text, highlight)
        if nq:
            text = cyan(f"+{nq}") + " " + text
        _emit(f"{prefix}{glyph}{nat} {ts} {uid_short} {leaf} {text}", out)

    # Iterative DFS. Each stack entry is a node-to-process plus its visual
    # context (prefix, branch glyph, is-last-among-siblings).
    roots_sorted = sorted(roots, key=sort_key)
    for ri, root in enumerate(roots_sorted):
        if ri > 0:
            _emit("", out)
        stack: List[Tuple[str, str, str, bool]] = [(root, "", "● ", True)]
        while stack:
            uid, prefix, glyph, is_last = stack.pop()

            # Compress single-child chain starting at `uid`: walk down until a fork
            # or leaf. The "run" is [uid, ..., tail]; we only emit head + summary
            # (if long) + tail. Cap the walk so a cycle (defensive) can't loop.
            run = [uid]
            current = uid
            cap = len(nodes) + 1
            while len(nodes[current]["children"]) == 1 and cap > 0:
                cap -= 1
                child = nodes[current]["children"][0]
                if child in run:  # defensive cycle guard
                    break
                run.append(child)
                current = child
            tail = run[-1]
            run_len = len(run)

            cont_prefix = prefix + ("   " if is_last else "│  ")
            if run_len == 1:
                emit_line(prefix, glyph, uid)
            elif run_len == 2:
                emit_line(prefix, glyph, uid)
                emit_line(cont_prefix, "└─ ", tail)
            else:
                emit_line(prefix, glyph, uid)
                _emit(f"{cont_prefix}{dim(f'⋮ ({run_len - 2} hidden)')}", out)
                emit_line(cont_prefix, "└─ ", tail)

            # The tail's children continue the tree. They live one level deeper
            # than the tail (which was rendered with └─ at cont_prefix).
            tail_children = sorted(nodes[tail]["children"], key=sort_key)
            child_prefix = cont_prefix + ("   " if run_len > 1 else "")
            n_kids = len(tail_children)
            # Push reversed so first child pops first (DFS, left-to-right order).
            for i in range(n_kids - 1, -1, -1):
                child_last = (i == n_kids - 1)
                child_glyph = "└─ " if child_last else "├─ "
                stack.append((tail_children[i], child_prefix, child_glyph, child_last))


def with_pager(render_fn) -> str:
    """Render to a string buffer; pipe through less -RFX when stdout is tty and content
    is long; otherwise just print. Returns the rendered text for callers that need it."""
    buf = io.StringIO()
    render_fn(buf)
    text = buf.getvalue()
    if not sys.stdout.isatty():
        sys.stdout.write(text)
        return text
    rows = shutil.get_terminal_size((80, 24)).lines
    line_count = text.count("\n")
    if line_count < rows - 3:
        sys.stdout.write(text)
        return text
    try:
        proc = subprocess.Popen(
            ["less", "-R", "-F", "-X"],
            stdin=subprocess.PIPE,
        )
        proc.communicate(text.encode("utf-8"))
    except (FileNotFoundError, BrokenPipeError):
        sys.stdout.write(text)
    return text


_NODE_PAGE = int(_cfg("page_size", default=50))
_VIEW_CYCLE = ("tree", "list", "leaves")


def _flatten_tree(roots: List[str], nodes: Dict[str, dict],
                  reverse: bool = False,
                  expanded_runs: Optional[set] = None
                  ) -> List[Tuple[Optional[str], str, str, bool, Optional[Tuple[str, str]]]]:
    """Iterative depth-first walk that mirrors render_tree's compact collapsing.

    Yields (uuid_or_None, prefix, branch_glyph, is_last, run_key). When uuid
    is None the entry is the "⋮ N hidden" filler — selectable in the TUI as
    an expansion trigger; `run_key` is `(head_uuid, tail_uuid)` identifying
    which collapsed run it represents. For non-filler entries `run_key` is
    None. Linear single-child runs are collapsed so a 1700-node tree renders
    in a screenful of structural rows — pass the run's key in `expanded_runs`
    to inline its intermediate nodes instead of the filler.

    `reverse=False`: classic top-down view, sibling sets oldest-first.

    `reverse=True`: sibling sets are sorted by the **latest timestamp anywhere
    in their subtree**, ascending — so the subtree containing the absolute
    newest leaf is visited LAST in the DFS. Callers reverse the returned list
    afterwards to put that newest leaf at the top of the screen with the root
    at the bottom; sorting by subtree-max-ts means "newest" wins over "deepest".
    """
    expanded = expanded_runs or set()
    out: List[Tuple[Optional[str], str, str, bool, Optional[Tuple[str, str]]]] = []

    if reverse:
        # Iterative post-order so we don't hit recursion limit on deep trees.
        subtree_max: Dict[str, str] = {}
        post_stack: List[Tuple[str, bool]] = [(r, False) for r in roots]
        while post_stack:
            uid, done = post_stack.pop()
            if done:
                best = nodes[uid]["timestamp"] or ""
                for c in nodes[uid]["children"]:
                    cm = subtree_max.get(c, "")
                    if cm > best:
                        best = cm
                subtree_max[uid] = best
            else:
                post_stack.append((uid, True))
                for c in nodes[uid]["children"]:
                    post_stack.append((c, False))

        def sort_key(uid: str) -> str:
            return subtree_max.get(uid, nodes[uid]["timestamp"] or "")
    else:
        def sort_key(uid: str) -> str:
            return nodes[uid]["timestamp"] or ""

    # In reverse mode the caller flips the whole list afterwards, so a
    # node we now emit with `└─` will end up visually ABOVE its parent —
    # the corner needs to point down-right instead of up-right. Swap to
    # `┌─` here so the rendered tree reads correctly bottom-up.
    last_glyph = "┌─ " if reverse else "└─ "

    roots_sorted = sorted(roots, key=sort_key)
    for ri, root in enumerate(roots_sorted):
        if ri > 0:
            out.append((None, "", "", True, None))  # blank separator between roots
        stack: List[Tuple[str, str, str, bool]] = [(root, "", "● ", True)]
        while stack:
            uid, prefix, glyph, is_last = stack.pop()
            run = [uid]
            current = uid
            cap = len(nodes) + 1
            while len(nodes[current]["children"]) == 1 and cap > 0:
                cap -= 1
                child = nodes[current]["children"][0]
                if child in run:
                    break
                run.append(child)
                current = child
            tail = run[-1]
            run_len = len(run)
            cont_prefix = prefix + ("   " if is_last else "│  ")
            if run_len == 1:
                out.append((uid, prefix, glyph, is_last, None))
            elif run_len == 2:
                out.append((uid, prefix, glyph, is_last, None))
                out.append((tail, cont_prefix, last_glyph, True, None))
            else:
                run_key = (uid, tail)
                out.append((uid, prefix, glyph, is_last, None))
                if run_key in expanded:
                    # Inline the previously-hidden middle nodes one per row,
                    # sharing the same cont_prefix as the tail so the chain
                    # reads as a single vertical column.
                    for mid in run[1:-1]:
                        out.append((mid, cont_prefix, "· ", True, None))
                else:
                    out.append((None, cont_prefix, f"⋮ ({run_len - 2} hidden)", True, run_key))
                out.append((tail, cont_prefix, last_glyph, True, None))

            tail_children = sorted(nodes[tail]["children"], key=sort_key)
            child_prefix = cont_prefix + ("   " if run_len > 1 else "")
            n_kids = len(tail_children)
            for i in range(n_kids - 1, -1, -1):
                child_last = (i == n_kids - 1)
                child_glyph = last_glyph if child_last else "├─ "
                stack.append((tail_children[i], child_prefix, child_glyph, child_last))
    return out  # type: ignore[return-value]


def _browse_render(state: dict, items: List[dict], all_nodes: Dict[str, dict],
                   native: set, project_dir: Path, scope_summary: str) -> int:
    """Render the unified browser screen. Returns line count for menu_clear."""
    cols = shutil.get_terminal_size((140, 24)).columns
    view = state["view"]
    search = state["search"]
    selected = state["selected"]
    offset = state["offset"]

    leaf_total = sum(1 for n in all_nodes.values() if not n["children"])
    proj_str = _truncate_w(str(project_dir), cols - 14)
    lines: List[str] = [
        bold("treeflow") + dim("  ") + dim(_truncate_w(scope_summary, cols - 6)),
        dim(f"  {proj_str}"),
        (dim("  nodes ") + bold(str(len(all_nodes)))
         + dim(" · leaves ") + bold(str(leaf_total))
         + dim(" · native ") + purple(f"★ {len(native)}")
         + dim(" · treeflow-only ") + str(len(all_nodes) - len(native))),
    ]
    # search bar — always visible, cursor block at end
    cursor = green("▌")
    search_show = search if search else dim("(type to filter)")
    scope = state.get("search_scope", "prompts")
    scope_label = "in prompts" if scope == "prompts" else "in prompts + replies"
    lines.append("")
    count_part = f" ({len(items)} match · {scope_label})" if search else f" ({len(items)} total · {scope_label})"
    lines.append(f"  {bold('search:')} {search_show}{cursor}  " + dim(count_part))
    # view tabs
    tabs = []
    for v in _VIEW_CYCLE:
        if v == view:
            tabs.append(green("[") + bold(v) + green("]"))
        else:
            tabs.append(dim(f" {v} "))
    lines.append("  " + "  ".join(tabs) + dim("   (⇥ next view)"))
    extras = []
    if view == "tree":
        extras.append("^R flip")
    extras.append("^A scope")
    extras_hint = " · " + " · ".join(extras) if extras else ""
    lines.append(dim(f"  ↑↓ move · ⏎ resume{extras_hint} · ⎋ back · ^C quit"))
    lines.append("")

    if not items:
        lines.append(dim("  (no nodes match)"))
        for line in lines:
            print(line)
        return len(lines)

    # render body based on view
    rows = shutil.get_terminal_size((80, 24)).lines
    body_capacity = max(5, rows - len(lines) - 4)
    page_size = min(_NODE_PAGE, body_capacity)
    # Publish the actually-rendered page size so scroll triggers (↓/↑)
    # match the visible window rather than the configured maximum.
    state["_visible_page"] = page_size

    if view == "tree":
        # Items here is the flattened tree (list of dicts each containing
        # uuid / prefix / glyph / is_filler / node). selected = index into
        # selectable (non-filler) entries.
        page = items[offset:offset + page_size]
        for line_entry in page:
            abs_idx = items.index(line_entry)  # could be O(n) but page is small
            n = line_entry.get("node")
            if line_entry["filler"]:
                glyph_str = dim(line_entry["glyph"])
                # Hint that fillers tied to a collapsed run are expandable.
                if line_entry.get("run_key"):
                    glyph_str += dim("  ⏎ expand")
                if abs_idx == selected:
                    lines.append("▶ " + line_entry["prefix"] + glyph_str)
                else:
                    lines.append("  " + line_entry["prefix"] + glyph_str)
                continue
            ts = _format_time(n["timestamp"])
            uid_short = dim(n["uuid"][:8])
            nat = purple("★") if n["uuid"] in native else " "
            leaf = green("·") if not n["children"] else " "
            text = re.sub(r"\s+", " ", n["text"]).strip()
            nq = len(n.get("queued") or ())
            if nq:
                text = cyan(f"+{nq}") + " " + text
            text_w = max(15, cols - len(line_entry["prefix"]) - len(line_entry["glyph"]) - 30)
            text = _truncate_w(text, text_w)
            text = _highlight(text, search)
            line_str = (f"{line_entry['prefix']}{line_entry['glyph']}{nat} "
                        f"{dim(ts)} {uid_short} {leaf} {text}")
            if abs_idx == selected:
                lines.append("▶ " + line_str)
            else:
                lines.append("  " + line_str)
        if len(items) > page_size:
            lines.append(dim(f"    … showing {offset + 1}-{offset + len(page)} "
                             f"of {len(items)}"))
    else:
        # list / leaves: flat paginated table
        num_w = max(2, len(str(len(items))))
        head_w = 4 + (num_w + 1) + 1 + 11 + 2 + 8 + 2 + 1 + 2 + 1 + 2
        text_w = max(15, cols - head_w - 2)
        lines.append(dim(
            f"  {'#'.rjust(num_w + 1)}  {'time':<11}  {'uuid':<8}  L  ★  prompt"
        ))
        lines.append(dim("─" * min(cols - 1, head_w + min(text_w, 60))))
        page = items[offset:offset + page_size]
        for i, n in enumerate(page):
            abs_idx = offset + i
            num_str = f"{abs_idx + 1:>{num_w}}."
            ts = _format_time(n["timestamp"])
            uid = n["uuid"][:8]
            leaf = green("·") if not n["children"] else " "
            nat = purple("★") if n["uuid"] in native else " "
            text = re.sub(r"\s+", " ", n["text"]).strip()
            text = _truncate_w(text, text_w)
            text = _highlight(text, search)
            if abs_idx == selected:
                arrow = green("▶")
                row = (f"  {arrow} {bold(num_str)}  {dim(ts)}  {dim(uid)}  "
                       f"{leaf}  {nat}  {bold(text)}")
            else:
                row = (f"    {dim(num_str)}  {dim(ts)}  {dim(uid)}  "
                       f"{leaf}  {nat}  {text}")
            lines.append(row)
        if len(items) > page_size:
            lines.append(dim(f"    … showing {offset + 1}-{offset + len(page)} "
                             f"of {len(items)}"))

    for line in lines:
        print(line)
    return len(lines)


def _compute_browse_items(state: dict, all_nodes: Dict[str, dict]) -> List:
    """Return the items list to render given the current view + search.

    For tree view the items are flattened tree-line dicts; for list/leaves they
    are raw node dicts. Selection indexes into the returned list."""
    view = state["view"]
    search = state["search"].lower()
    scope = state.get("search_scope", "prompts")  # "prompts" | "all"

    def node_matches(n: dict) -> bool:
        if not search:
            return True
        if search in (n["text"] or "").lower():
            return True
        if any(search in (q.get("text") or "").lower() for q in (n.get("queued") or ())):
            return True
        if scope == "all" and search in (n.get("answer_text") or "").lower():
            return True
        return False

    if view == "tree":
        roots = [u for u, n in all_nodes.items()
                 if not (n["parent"] and n["parent"] in all_nodes)]
        reverse = state.get("tree_reverse", False)
        expanded_runs = state.get("expanded_runs")
        flat = _flatten_tree(roots, all_nodes, reverse=reverse,
                             expanded_runs=expanded_runs)
        if reverse:
            # Flip the whole list so the newest leaf — the last node visited
            # by the subtree-max-ts ordered DFS — lands at the top.
            flat = list(reversed(flat))
        items = []
        for uuid_, prefix, glyph, _is_last, run_key in flat:
            items.append({
                "uuid": uuid_,
                "node": all_nodes[uuid_] if uuid_ else None,
                "prefix": prefix,
                "glyph": glyph,
                "filler": uuid_ is None,
                "run_key": run_key,
            })
        if search:
            items = [it for it in items
                     if (not it["filler"]) and node_matches(it["node"])]
        return items

    if view == "leaves":
        nodes_list = [n for n in all_nodes.values() if not n["children"]]
    else:  # list
        nodes_list = list(all_nodes.values())
    nodes_list.sort(key=lambda n: n["timestamp"] or "", reverse=True)
    if search:
        nodes_list = [n for n in nodes_list if node_matches(n)]
    return nodes_list


def _render_node_detail(node: dict, driver: Any, native_set: set,
                        project_dir: Path,
                        revealed: Optional[Tuple[str, Optional[Path], int]],
                        clipboard_state: Optional[str]) -> None:
    """Print the full detail view for a node — both halves of the turn plus
    the resume command. `revealed` is None before the user has confirmed
    they want to see the concrete command; once set it's
    (sid, file_path_or_None, chain_length) and the placeholder is replaced.
    `clipboard_state` is 'ok' after a successful copy, 'fail' if we tried
    and no pbcopy/xclip/xsel was available, or None before any attempt.
    Runs inside the alternate screen buffer."""
    cols = shutil.get_terminal_size((140, 24)).columns
    rule_w = min(cols, 100)
    uid = node["uuid"]
    is_native = uid in native_set
    native_sid = node.get("native_session_id")
    reply = (node.get("answer_text") or "").rstrip()
    prompt = (node.get("text") or "").rstrip()

    print(bold("treeflow") + dim(" · node detail"))
    print(dim("─" * rule_w))
    print(f"  {bold('uuid')      :<18}  {uid}")
    print(f"  {bold('time')      :<18}  {_format_time(node['timestamp'])}"
          + dim(f"   ({node['timestamp'] or '—'})"))
    print(f"  {bold('session')   :<18}  {dim(node['session_id'] or '—')}")
    if node.get("cwd"):
        print(f"  {bold('cwd')   :<18}  {dim(node['cwd'])}")
    print(f"  {bold('native')    :<18}  "
          + (purple('★ yes') if is_native else dim('no')))
    print(f"  {bold('parent')    :<18}  {dim(node['parent'] or '(root)')}")
    print(f"  {bold('children')  :<18}  {len(node['children'])}")
    print()

    print(bold("── user prompt ") + dim("─" * max(0, rule_w - 16)))
    print(prompt if prompt else dim("(empty)"))

    # Follow-ups typed while this turn was still running. They shaped the answer below even though
    # no transcript record exists for them, so showing the turn without them misrepresents it.
    queued = node.get("queued") or []
    if queued:
        label = f"── follow-ups typed during this turn ({len(queued)}) "
        print()
        print(bold(label) + dim("─" * max(0, rule_w - len(label))))
        for q in queued:
            when = _format_time(datetime.fromtimestamp(q["ms"] / 1000).isoformat()) if q.get("ms") else ""
            print(cyan("  + ") + (dim(when + "  ") if when else "") + q["text"])
    print()

    print(bold("── assistant reply ") + dim("─" * max(0, rule_w - 20)))
    if reply:
        print(reply)
    else:
        print(dim("(no recorded assistant reply for this node)"))
    print()

    print(bold("── resume ") + dim("─" * max(0, rule_w - 11)))
    concrete_sid: Optional[str] = None
    if revealed is not None:
        concrete_sid, file_path, chain_len = revealed
        cmd = driver.build_resume_cmd(concrete_sid)
        print(f"  {bold('$')} {green(cmd)}")
        if file_path is None:
            print(dim("  native target — no synthetic file written"))
        else:
            print(dim(f"  synthesized → {Path(file_path).name}  "
                      f"({chain_len}-line chain)"))
        hint = "⏎ launch agent now · ← / ⎋ back to browser · ^C quit"
    elif native_sid:
        concrete_sid = native_sid
        cmd = driver.build_resume_cmd(native_sid)
        print(f"  {bold('$')} {green(cmd)}")
        print(dim("  native target — stock `--resume` already lands here, "
                  "no synthetic file needed"))
        hint = "⏎ launch agent now · ← / ⎋ back to browser · ^C quit"
    else:
        print(dim("  This node is on an abandoned branch. Press ⏎ to "
                  "synthesize a fresh"))
        print(dim("  session file and reveal the exact resume command:"))
        print()
        placeholder_cmd = driver.build_resume_cmd("<new-session-id>")
        print(f"  {bold('$')} {dim(placeholder_cmd)}")
        hint = "⏎ reveal command · ← / ⎋ back to browser · ^C quit"

    if concrete_sid is not None:
        if clipboard_state == "ok":
            print(dim("  ✓ copied to clipboard"))
        elif clipboard_state == "fail":
            print(dim("  (clipboard: pbcopy/xclip/xsel not on PATH — command shown above)"))
    print()
    print(dim(f"  {hint}"))


def _show_node_detail(node: dict, raw: "_RawInput", driver: Any,
                      native_set: set, project_dir: Path,
                      raw_data: Any, auto_exec: bool
                      ) -> Optional[object]:
    """Detail screen for one picked node. Two-stage Enter:

      1. Non-native node, not revealed yet: ⏎ synthesizes the fresh session
         file, updates the placeholder in the on-screen command with the
         real session id, and copies the full command (including
         `--dangerously-skip-permissions` for Claude) to the clipboard.
         Stays on screen.
      2. Already revealed (or native): ⏎ execs the agent CLI on that sid.

      When `auto_exec` is True (top-level `-x` or `[browser] auto_exec`),
      the two stages fold into one — the first ⏎ synthesizes, copies, and
      execs.

    Returns BACK to go back to the browser, or None on Ctrl+C. Successful
    launch never returns (os.execvp replaces the process)."""
    revealed: Optional[Tuple[str, Optional[Path], int]] = None
    native_sid = node.get("native_session_id")
    copied_for_sid: Optional[str] = None
    clipboard_state: Optional[str] = None

    def _copy_if_new(sid: str) -> None:
        nonlocal copied_for_sid, clipboard_state
        if copied_for_sid == sid:
            return
        ok = _copy_to_clipboard(driver.build_resume_cmd(sid))
        copied_for_sid = sid
        clipboard_state = "ok" if ok else "fail"

    # For native nodes the command is concrete from the first render — copy
    # it immediately so the user sees "✓ copied to clipboard" without an
    # extra keystroke.
    if native_sid:
        _copy_if_new(native_sid)

    sys.stdout.write("\x1b[?1049h\x1b[H\x1b[2J")
    sys.stdout.flush()
    try:
        while True:
            sys.stdout.write("\x1b[H\x1b[2J")
            sys.stdout.flush()
            _render_node_detail(node, driver, native_set, project_dir,
                                revealed, clipboard_state)
            try:
                key = raw.read_key()
            except KeyboardInterrupt:
                return None
            if key in ("left", "esc", "backspace", "q", "Q"):
                return BACK
            if key == "enter":
                if revealed is None and not native_sid:
                    # First ⏎ on an abandoned-branch node: synthesize now,
                    # copy the freshly-concrete command, and either stay on
                    # screen (default) or launch immediately (auto_exec).
                    revealed = driver.prepare_resume(project_dir, node, raw_data)
                    _copy_if_new(revealed[0])
                    if auto_exec:
                        sys.stdout.write("\x1b[?1049l")
                        sys.stdout.flush()
                        driver.exec_resume(revealed[0])
                        return None  # exec failed (e.g. FileNotFoundError)
                    continue
                # Native target, or non-native that has already been
                # revealed: this ⏎ is the launch.
                sid = revealed[0] if revealed is not None else native_sid
                sys.stdout.write("\x1b[?1049l")
                sys.stdout.flush()
                driver.exec_resume(sid)
                return None
            # Any other key: just redraw (no state change).
    finally:
        # Leave alt screen — the browser underneath is restored exactly.
        sys.stdout.write("\x1b[?1049l")
        sys.stdout.flush()


def browse_project(project_dir: Path, all_nodes: Dict[str, dict], native: set,
                   scope_summary: str = "", driver: Any = None,
                   raw_data: Any = None, auto_exec: bool = False
                   ) -> Optional[object]:
    """The unified post-project browser. Combines view-mode switching with a
    live search box. Returns either a node dict (to resume), BACK (go back to
    project picker), or None (quit)."""
    if not all_nodes or not sys.stdin.isatty() or not sys.stdout.isatty():
        return None

    state = {
        "view": _cfg("browser", "default_view", default="tree"),
        "search": "",
        "search_scope": "prompts",  # "prompts" | "all" (prompts + assistant replies)
        "selected": 0,
        "offset": 0,
        "tree_reverse": _cfg("browser", "tree_order", default="oldest_first") == "newest_first",
        # `(head_uuid, tail_uuid)` keys identifying collapsed runs the user
        # has expanded via ⏎ on a filler row. Persists for the session.
        "expanded_runs": set(),
    }

    items = _compute_browse_items(state, all_nodes)
    drawn = _browse_render(state, items, all_nodes, native, project_dir, scope_summary)

    def refresh(keep_selection: bool = False) -> None:
        nonlocal items, drawn
        items = _compute_browse_items(state, all_nodes)
        if not keep_selection or state["selected"] >= len(items):
            state["selected"] = 0
            state["offset"] = 0
        _menu_clear(drawn)
        drawn = _browse_render(state, items, all_nodes, native, project_dir, scope_summary)

    with _RawInput() as raw:
        while True:
            try:
                key = raw.read_key()
            except KeyboardInterrupt:
                _menu_clear(drawn)
                return None

            if key == "enter":
                if items:
                    entry = items[state["selected"]]
                    # Filler row tied to a collapsed run: expand it inline
                    # instead of resuming. Keep selection on the same index
                    # so the cursor naturally lands on the first revealed mid.
                    if (isinstance(entry, dict)
                            and entry.get("filler")
                            and entry.get("run_key")):
                        state["expanded_runs"].add(entry["run_key"])
                        refresh(keep_selection=True)
                        continue
                    node = entry.get("node") if isinstance(entry, dict) and "filler" in entry else entry
                    if node and driver is not None:
                        # Pop into the detail view. The detail view owns
                        # synthesis + exec from here on. If the user backs
                        # out we come straight back to the same browser
                        # screen with selection preserved; if they launch,
                        # os.execvp replaces the process and never returns.
                        decision = _show_node_detail(
                            node, raw, driver, native, project_dir,
                            raw_data, auto_exec)
                        if decision is None:
                            _menu_clear(drawn)
                            return None
                        # decision is BACK → stay in the browser.
                        continue
                    elif node:
                        # No driver provided (e.g. test) — keep legacy behavior.
                        _menu_clear(drawn)
                        return node
            elif key == "tab":
                idx = _VIEW_CYCLE.index(state["view"])
                state["view"] = _VIEW_CYCLE[(idx + 1) % len(_VIEW_CYCLE)]
                refresh()
            elif key == "shift-tab":
                idx = _VIEW_CYCLE.index(state["view"])
                state["view"] = _VIEW_CYCLE[(idx - 1) % len(_VIEW_CYCLE)]
                refresh()
            elif key == "\x12":  # Ctrl+R — flip tree order (only meaningful in tree view)
                if state["view"] == "tree":
                    state["tree_reverse"] = not state["tree_reverse"]
                    refresh()
            elif key == "\x01":  # Ctrl+A — toggle search scope (prompts ↔ prompts+replies)
                state["search_scope"] = "all" if state["search_scope"] == "prompts" else "prompts"
                refresh(keep_selection=True)
            elif key == "esc":
                if state["search"]:
                    state["search"] = ""
                    refresh()
                else:
                    _menu_clear(drawn)
                    return BACK
            elif key == "backspace":
                if state["search"]:
                    state["search"] = state["search"][:-1]
                    refresh()
                else:
                    _menu_clear(drawn)
                    return BACK
            elif key == "down":
                if items:
                    state["selected"] = min(state["selected"] + 1, len(items) - 1)
                    page = state.get("_visible_page", _NODE_PAGE)
                    if state["selected"] >= state["offset"] + page:
                        state["offset"] = state["selected"] - page + 1
                    _menu_clear(drawn)
                    drawn = _browse_render(state, items, all_nodes, native, project_dir, scope_summary)
            elif key == "up":
                if items:
                    state["selected"] = max(state["selected"] - 1, 0)
                    if state["selected"] < state["offset"]:
                        state["offset"] = state["selected"]
                    _menu_clear(drawn)
                    drawn = _browse_render(state, items, all_nodes, native, project_dir, scope_summary)
            elif len(key) == 1 and key.isprintable():
                state["search"] += key
                refresh()
            # any other key (left, right, unknown, etc.) — ignore silently


# ---------- commands ----------

def _print_summary(project_dir: Path, total: int, native: int, leaves: int) -> None:
    print(dim(f"project dir: {project_dir}"))
    print(
        dim("nodes total: ") + bold(str(total))
        + dim("   leaves: ") + bold(str(leaves))
        + dim("   native: ") + purple(f"★ {native}")
        + dim(f"   treeflow-only: ") + str(total - native)
    )


def _driver_for(args) -> Any:
    """Resolve which driver this invocation uses. Precedence:
    CLI flag (`--codex`/`--claude`/`--tool`) > config file > built-in default."""
    name = getattr(args, "tool", None) or _cfg("tool", default="claude")
    return _get_driver(name)


def _gather(args, path: str, scope_root: Optional[str] = None
            ) -> Tuple[Path, Dict[str, dict], set, Any]:
    """Driver-aware loader. The returned `raw` is whatever the driver's
    `gather` returns as its fourth element (by_uuid for Claude, sessions for
    Codex) — only `emit_resume` uses it."""
    driver = _driver_for(args)
    return driver.gather(path, scope_root)


def _show_items(args, items: List[dict], nodes: Dict[str, dict], native: set,
                project_dir: Path, highlight: str = "") -> None:
    """Print summary + body (table or tree). Tree mode shows the full subtree
    rooted at any item whose parent is missing from `items` — for default browse
    that means full project tree; for filtered modes (leaves / search) we still
    show the proper structural tree containing each match, with non-matching
    ancestors shown so the user can see context.
    """
    tree_mode = getattr(args, "tree", False)
    show_filter = getattr(args, "leaves", False) or bool(getattr(args, "query", ""))

    def render(out):
        _emit(dim(f"project dir: {project_dir}"), out)
        leaf_count = sum(1 for n in nodes.values() if not n["children"])
        _emit(
            dim("nodes total: ") + bold(str(len(nodes)))
            + dim("   leaves: ") + bold(str(leaf_count))
            + dim("   native: ") + purple(f"★ {len(native)}")
            + dim("   treeflow-only: ") + str(len(nodes) - len(native)),
            out,
        )
        if highlight:
            _emit(dim("query: ") + bold(repr(highlight)) + dim("   matches: ")
                  + bold(str(len(items))), out)

        if tree_mode:
            # In tree mode we render the WHOLE project tree (the user explicitly
            # asked for tree visualization — they want the structure). When
            # there's a filter, dim non-matching nodes via highlight on matches.
            roots = [u for u, n in nodes.items() if not (n["parent"] and n["parent"] in nodes)]
            render_tree(roots, nodes, native, out, highlight=highlight)
        else:
            render_table(items, native, out, highlight=highlight)

    with_pager(render)


def cmd_browse(args):
    """CLI dump for `treeflow list` / `treeflow leaves`. Pure print, no interactive
    picker — the picker is reached via bare `treeflow` which opens browse_project."""
    pd, nodes, native, _raw = _gather(args, args.path, getattr(args, "scope_root", None))
    items = list(nodes.values())
    if args.leaves:
        items = [n for n in items if not n["children"]]
    items.sort(key=lambda n: n["timestamp"], reverse=True)
    if args.limit:
        items = items[: args.limit]

    if getattr(args, "json", False):
        _emit_node_listing(pd, nodes, native, items)
        return None

    _show_items(args, items, nodes, native, pd)
    return None


def cmd_search(args):
    pd, nodes, native, _raw = _gather(args, args.path, getattr(args, "scope_root", None))
    q = args.query.lower()
    matches = [n for n in nodes.values() if q in n["text"].lower()]
    matches.sort(key=lambda n: n["timestamp"], reverse=True)
    if args.limit:
        matches = matches[: args.limit]

    if getattr(args, "json", False):
        _emit_node_listing(pd, nodes, native, matches, query=args.query)
        return None

    _show_items(args, matches, nodes, native, pd, highlight=args.query)
    return None


def cmd_tree(args) -> None:
    """Dedicated tree-view command. Always tree, never pick."""
    pd, nodes, native, _raw = _gather(args, args.path, getattr(args, "scope_root", None))

    if getattr(args, "json", False):
        _emit_tree_json(pd, nodes, native)
        return

    def render(out):
        _emit(dim(f"project dir: {pd}"), out)
        leaf_count = sum(1 for n in nodes.values() if not n["children"])
        _emit(
            dim("nodes total: ") + bold(str(len(nodes)))
            + dim("   leaves: ") + bold(str(leaf_count))
            + dim("   native: ") + purple(f"★ {len(native)}")
            + dim("   treeflow-only: ") + str(len(nodes) - len(native)),
            out,
        )
        _emit("", out)
        roots = [u for u, n in nodes.items() if not (n["parent"] and n["parent"] in nodes)]
        render_tree(roots, nodes, native, out, highlight=args.match or "")

    with_pager(render)


def cmd_resume(args) -> None:
    driver = _driver_for(args)
    pd, nodes, _native, raw = _gather(args, args.path, getattr(args, "scope_root", None))

    if isinstance(driver, ClaudeDriver):
        # Claude: prefix-match against the raw event bag so non-user-prompt
        # uuids still resolve (with a warning) for backwards compatibility.
        by_uuid = raw
        candidates = [u for u in by_uuid if u.startswith(args.uuid)]
    else:
        candidates = _match_ids(args.uuid, nodes, raw)

    if not candidates:
        _fail(f"no uuid starts with {args.uuid!r}", args)
    if len(candidates) > 1:
        if getattr(args, "json", False):
            _emit_json({
                "error": "ambiguous_prefix",
                "prefix": args.uuid,
                "matches": [{"uuid": m, "text": (nodes.get(m, {}).get("text") or "")[:80]}
                            for m in candidates[:20]],
            })
            sys.exit(2)
        print(red(f"prefix {args.uuid!r} is ambiguous ({len(candidates)} matches):"), file=sys.stderr)
        for m in candidates[:6]:
            text = (nodes.get(m, {}).get("text") or "")[:60]
            print(f"  {m}  {dim(text)}", file=sys.stderr)
        sys.exit(2)

    target = candidates[0]
    node = nodes.get(target)
    if node is None:
        if isinstance(driver, ClaudeDriver):
            text = _user_text((raw[target][0].get("message") or {}).get("content"))[:80]
            node = {"uuid": target, "text": text}
            if not getattr(args, "json", False):
                print(yellow(f"⚠ {target[:8]} is not a user prompt ({raw[target][0].get('type')}) — trying anyway"), file=sys.stderr)
        else:
            _fail(f"node {target!r} is not a resumable Codex prompt", args)

    if getattr(args, "json", False):
        # JSON mode mirrors the human path: native shortcut OR synthesize. We
        # call the driver's pure helpers directly so we can capture the
        # session id / file path without calling exec.
        native_sid = node.get("native_session_id") if isinstance(node, dict) else None
        if native_sid:
            cmd_str = driver.build_resume_cmd(native_sid)
            _emit_json({
                "tool": driver.name,
                "target_uuid": target,
                "target_text": node.get("text", ""),
                "session_id": native_sid,
                "file": None,
                "synthesized": False,
                "command": cmd_str,
            })
            return
        if isinstance(driver, ClaudeDriver):
            new_sid, chain_len, new_path = write_synthetic_session(pd, target, raw)
        else:
            new_sid, chain_len, new_path = _codex_write_synthetic(node)
        cmd_str = driver.build_resume_cmd(new_sid)
        _emit_json({
            "tool": driver.name,
            "target_uuid": target,
            "target_text": node.get("text", ""),
            "session_id": new_sid,
            "file": str(new_path),
            "synthesized": True,
            "chain_length": chain_len,
            "command": cmd_str,
        })
        return

    driver.emit_resume(pd, node, raw, exec_after=bool(getattr(args, "exec_", False)))


def cmd_info(args) -> None:
    pd, nodes, native, raw = _gather(args, args.path, getattr(args, "scope_root", None))
    matches = _match_ids(args.uuid, nodes, raw)
    if not matches:
        _fail(f"no uuid starts with {args.uuid!r}", args)
    if len(matches) > 1:
        _fail(f"prefix {args.uuid!r} is ambiguous", args,
              extra={"matches": matches[:20]})
    n = nodes[matches[0]]
    if getattr(args, "json", False):
        _emit_json(_node_to_dict(n, native, full_text=True))
        return
    print()
    print(bold("uuid       ") + n["uuid"])
    print(bold("session    ") + n["session_id"])
    print(bold("time       ") + _format_time(n["timestamp"]))
    print(bold("cwd        ") + (n["cwd"] or dim("—")))
    print(bold("parent     ") + (n["parent"] or dim("(root)")))
    print(bold("children   ") + str(len(n["children"])))
    print(bold("native     ") + (purple("★ yes") if n["uuid"] in native else "no"))
    print()
    print(bold("prompt"))
    print()
    for line in n["text"].splitlines():
        print(f"  {line}")
    print()


def cmd_roots(args) -> None:
    """List the root conversations under a project path. Designed for agents:
    pair with `--json` to get a machine-readable inventory; pair with
    `--all` to scan every project dir."""
    driver = _driver_for(args)
    roots, scope = driver.scan_roots(args.path or os.getcwd(),
                                     all_projects=getattr(args, "all_projects", False))
    if getattr(args, "json", False):
        _emit_json({
            "scope": scope,
            "count": len(roots),
            "roots": [
                {
                    "uuid": r["root_uuid"],
                    "uuid_short": r["root_uuid"][:8],
                    "project_dir": r["project_dir"],
                    "cwd": r["cwd"],
                    "first_seen": r["first_seen"],
                    "last_active": r["last_active"],
                    "node_count": r["node_count"],
                    "native_at_root": r["native_at_root"],
                    "native_in_subtree": r["native_in_subtree"],
                    "text": r["title"],               # latest prompt in subtree
                    "root_text": r["root_text"],      # original parentUuid:null prompt
                    "latest_uuid": r["latest_uuid"],  # uuid of the latest node
                }
                for r in roots
            ],
        })
        return
    print(dim(f"scope: {scope}"))
    print(dim("roots: ") + bold(str(len(roots))))
    print()
    for i, r in enumerate(roots, 1):
        nat = purple("★ ") if r["native_at_root"] else "  "
        ts = _format_relative(r["last_active"])
        title = re.sub(r"\s+", " ", r["title"]).strip()
        nodes_label = "node " if r["node_count"] == 1 else "nodes"
        nodes_str = f"{r['node_count']:>4} {nodes_label}"
        print(f"  {i:>3}. {nat}{dim(r['root_uuid'][:8])}  {dim(ts):<14}  "
              f"{dim(nodes_str)}  {title[:100]}")


# ---------- JSON / serialization helpers ----------

def _emit_json(obj) -> None:
    json.dump(obj, sys.stdout, ensure_ascii=False, indent=2, default=str)
    sys.stdout.write("\n")
    sys.stdout.flush()


def _fail(msg: str, args, extra: Optional[dict] = None) -> None:
    """Error exit. JSON mode emits a structured error to stdout; otherwise
    prints to stderr. Always exits 2."""
    if getattr(args, "json", False):
        payload = {"error": msg}
        if extra:
            payload.update(extra)
        _emit_json(payload)
    else:
        print(red(msg), file=sys.stderr)
    sys.exit(2)


def _node_to_dict(n: dict, native: set, full_text: bool = False) -> dict:
    text = n["text"] if full_text else re.sub(r"\s+", " ", n["text"]).strip()[:200]
    return {
        "uuid": n["uuid"],
        "uuid_short": n["uuid"][:8],
        "timestamp": n["timestamp"],
        "session_id": n["session_id"],
        "cwd": n["cwd"],
        "parent_uuid": n["parent"],
        "child_uuids": list(n["children"]),
        "is_leaf": not n["children"],
        "native_reachable": n["uuid"] in native,
        "text": text,
    }


def _emit_node_listing(pd: Path, nodes: dict, native: set,
                       items: List[dict], query: str = "") -> None:
    leaf_count = sum(1 for n in nodes.values() if not n["children"])
    payload = {
        "project_dir": str(pd),
        "stats": {
            "total": len(nodes),
            "leaves": leaf_count,
            "native": len(native),
            "treeflow_only": len(nodes) - len(native),
        },
        "count": len(items),
        "items": [_node_to_dict(n, native) for n in items],
    }
    if query:
        payload["query"] = query
    _emit_json(payload)


def _emit_tree_json(pd: Path, nodes: dict, native: set) -> None:
    def to_node(uuid_: str) -> dict:
        n = nodes[uuid_]
        return {
            "uuid": uuid_,
            "uuid_short": uuid_[:8],
            "timestamp": n["timestamp"],
            "is_leaf": not n["children"],
            "native_reachable": uuid_ in native,
            "text": re.sub(r"\s+", " ", n["text"]).strip()[:200],
            "children": [to_node(c) for c in n["children"]],
        }
    roots = [u for u, n in nodes.items() if not (n["parent"] and n["parent"] in nodes)]
    _emit_json({
        "project_dir": str(pd),
        "stats": {
            "total": len(nodes),
            "leaves": sum(1 for n in nodes.values() if not n["children"]),
            "native": len(native),
        },
        "roots": [to_node(r) for r in roots],
    })


# ---------- arg parsing ----------



def _add_common_view(p: argparse.ArgumentParser, default_limit: int = 0) -> None:
    p.add_argument("-n", "--limit", type=int, default=default_limit,
                   help="max results (default 0 = no limit, scrollable)")
    p.add_argument("-t", "--tree", action="store_true",
                   help="render as ASCII tree instead of table (overrides pick)")


def _add_json_flag(p: argparse.ArgumentParser) -> None:
    p.add_argument("--json", action="store_true",
                   help="JSON output (machine-readable; suppresses picker)")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="treeflow",
        description="treeflow — browse and resume any node in your local Claude "
                    "Code / Codex CLI conversation tree, including abandoned branches.",
    )
    # FleetView runs this to tell a working install from a broken or old one.
    ap.add_argument("--version", action="version", version=f"treeflow {__version__}")
    ap.add_argument("-p", "--path", default=None,
                    help="project path (default: pick interactively or use cwd)")
    ap.add_argument("-r", "--root", default=None, dest="scope_root",
                    help="scope to a specific root conversation (uuid prefix)")
    ap.add_argument("-a", "--all", action="store_true", dest="all_projects",
                    help="include roots from every project dir, "
                         "not just the one matching cwd")
    ap.add_argument("-x", "--exec", action="store_true", dest="exec_",
                    help="after picking a node (or resolving `resume`), "
                         "exec the agent CLI on the resume target instead of "
                         "just printing the command")
    tool_group = ap.add_mutually_exclusive_group()
    tool_group.add_argument("--tool", default=None, choices=sorted(_DRIVERS),
                            help="which agent CLI to target (default from config)")
    tool_group.add_argument("--claude", dest="tool", action="store_const",
                            const="claude", help="shortcut for --tool claude")
    tool_group.add_argument("--codex", dest="tool", action="store_const",
                            const="codex", help="shortcut for --tool codex")
    sub = ap.add_subparsers(dest="cmd")

    p_list = sub.add_parser("list", aliases=["ls"], help="dump every node in a table (newest first)")
    p_list.add_argument("-L", "--leaves", action="store_true", help="only branch tails")
    _add_common_view(p_list)
    _add_json_flag(p_list)
    p_list.set_defaults(func=cmd_browse, leaves=False, tree=False)

    p_leaves = sub.add_parser("leaves", help="dump only leaf nodes (branch tails)")
    _add_common_view(p_leaves)
    _add_json_flag(p_leaves)
    p_leaves.set_defaults(func=cmd_browse, leaves=True, tree=False)

    p_search = sub.add_parser("search", aliases=["s"], help="dump prompts matching a substring")
    p_search.add_argument("query")
    _add_common_view(p_search)
    _add_json_flag(p_search)
    p_search.set_defaults(func=cmd_search, tree=False)

    p_tree = sub.add_parser("tree", aliases=["t"], help="ASCII tree of the whole project")
    p_tree.add_argument("-m", "--match", default="",
                        help="highlight prompts matching this substring")
    _add_json_flag(p_tree)
    p_tree.set_defaults(func=cmd_tree)

    p_roots = sub.add_parser("roots", help="list root conversations in this project")
    _add_json_flag(p_roots)
    p_roots.set_defaults(func=cmd_roots)

    p_resume = sub.add_parser("resume", aliases=["r"], help="generate resume command for a uuid prefix")
    p_resume.add_argument("uuid")
    # Subparser-level `-x` keeps working for back-compat (`treeflow resume <uuid> -x`).
    # Use SUPPRESS so the top-level value persists when -x is only at the top.
    p_resume.add_argument("-x", "--exec", action="store_true", dest="exec_",
                          default=argparse.SUPPRESS)
    _add_json_flag(p_resume)
    p_resume.set_defaults(func=cmd_resume)

    p_info = sub.add_parser("info", aliases=["i"], help="show full prompt for a node")
    p_info.add_argument("uuid")
    _add_json_flag(p_info)
    p_info.set_defaults(func=cmd_info)

    return ap


# ---------- conversation-root picker ----------
#
# A "project" here matches the Flask app's meaning: one root user prompt
# (parentUuid: null) plus the subtree growing from it. A single
# ~/.claude/projects/<slug>/ directory can contain many such roots — they're
# the independent conversations the user started while cd'd into that path.

def _match_ids(query: str, nodes: Dict[str, dict], raw: Any = None) -> List[str]:
    """Node ids a user-given id resolves to.

    An exact id wins outright. A Codex address `<id>:2` is also a prefix of
    `<id>:20`…`<id>:29`, so matching on prefixes alone made every such address
    ambiguous — and FleetView always passes full addresses. The address of a
    copied Codex turn resolves to the node that owns it."""
    if query in nodes:
        return [query]
    aliases = raw.get("aliases") if isinstance(raw, dict) else None
    if isinstance(aliases, dict) and aliases.get(query) in nodes:
        return [aliases[query]]
    return [u for u in nodes if u.startswith(query)]


def _subtree(root_uuid: str, nodes: Dict[str, dict]) -> set:
    """BFS the user-prompt children of root_uuid; return the inclusive uuid set."""
    out: set = set()
    stack = [root_uuid]
    while stack:
        u = stack.pop()
        if u in out or u not in nodes:
            continue
        out.add(u)
        stack.extend(nodes[u].get("children", []))
    return out


def _dir_real_cwd(project_dir: Path) -> str:
    """Recover the original `cwd` recorded in any jsonl message — the slug is
    lossy (slashes and underscores both collapse to '-') so we can't unslug."""
    try:
        jsonls = sorted(project_dir.glob("*.jsonl"),
                        key=lambda x: x.stat().st_mtime, reverse=True)
    except OSError:
        return project_dir.name
    for j in jsonls:
        try:
            with j.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    s = line.strip()
                    if not s.startswith("{"):
                        continue
                    try:
                        data = json.loads(s)
                    except json.JSONDecodeError:
                        continue
                    if data.get("cwd"):
                        return data["cwd"]
        except OSError:
            continue
    return project_dir.name


def _scan_roots(base_path: str, all_projects: bool = False) -> Tuple[List[dict], str]:
    """Build the list of root conversations the picker will show.

    Each entry: {root_uuid, project_dir, cwd, slug, title, first_seen,
                 last_active, node_count, native_in_subtree, native_at_root}.

    Returns (roots, scope_note).
    """
    base = CLAUDE_PROJECTS_DIR
    if not base.exists():
        return [], f"{base} does not exist"

    if all_projects:
        dirs = [d for d in base.iterdir() if d.is_dir() and list(d.glob("*.jsonl"))]
        scope = f"all of ~/.claude/projects/ ({len(dirs)} jsonl dirs)"
    else:
        target_dir = project_dir_for(base_path)
        if target_dir.is_dir() and list(target_dir.glob("*.jsonl")):
            dirs = [target_dir]
            scope = f"{base_path}"
        else:
            return [], f"no Claude Code project at {base_path}"

    roots: List[dict] = []
    for d in dirs:
        by_uuid, session_leaf = load_project(d)
        if not by_uuid:
            continue
        nodes, native = build_nodes(by_uuid, session_leaf)
        real_cwd = _dir_real_cwd(d)
        for uuid_, n in nodes.items():
            if n["parent"] is not None:
                continue
            sub = _subtree(uuid_, nodes)
            # Pick the node with the latest timestamp as the "title" — it's the
            # most recently typed prompt in this conversation and is far more
            # useful to identify "where I left off" than the original root.
            latest_uuid = max(sub, key=lambda u: nodes[u]["timestamp"] or "")
            last_ts = nodes[latest_uuid]["timestamp"] or n["timestamp"] or ""
            roots.append({
                "root_uuid": uuid_,
                "project_dir": str(d),
                "cwd": real_cwd,
                "slug": d.name,
                "title": nodes[latest_uuid]["text"],
                "root_text": n["text"],
                "latest_uuid": latest_uuid,
                "first_seen": n["timestamp"] or "",
                "last_active": last_ts,
                "node_count": len(sub),
                "native_in_subtree": sum(1 for u in sub if u in native),
                "native_at_root": uuid_ in native,
            })

    roots.sort(key=lambda r: r["last_active"], reverse=True)
    return roots, scope


_PROJECT_PAGE = int(_cfg("page_size", default=50))


def _root_render(roots: List[dict], selected: int, offset: int,
                 scope_note: str = "", show_dir: bool = False
                 ) -> Tuple[int, int]:
    """Returns (printed_line_count, visible_page_size). The visible page is
    `_PROJECT_PAGE` capped by the actual terminal height so the cursor never
    moves past the last rendered row."""
    cols = shutil.get_terminal_size((140, 24)).columns
    rows = shutil.get_terminal_size((140, 24)).lines
    # 4 header lines + the trailing "showing X-Y of Z" line (when applicable)
    # + a couple of safety rows so we don't print right at the bottom edge.
    body_capacity = max(3, rows - 4 - 1 - 2)
    page_size = min(_PROJECT_PAGE, body_capacity)
    visible = roots[offset:offset + page_size]
    num_w = max(2, len(str(len(roots))))
    max_n_w = max((len(str(r["node_count"])) for r in roots), default=1)
    # Pre-compute the relative-time column width across the visible page so the
    # node-count + title columns stay aligned even as the strings vary.
    ts_strs = [(_format_relative(r["last_active"]) if r["last_active"] else "—")
               for r in visible]
    ts_w = max((_vwidth(s) for s in ts_strs), default=8)
    nodes_w = max_n_w + len(" nodes")  # always pad to plural form for alignment
    head_w = 2 + 2 + (num_w + 1) + 1 + 1 + 1 + ts_w + 2 + nodes_w + 2
    dir_w = 18 if show_dir else 0
    title_w = max(15, cols - head_w - dir_w - 2)
    scope = _truncate_w(scope_note, cols - 9)  # "  scope: " is 9 cells
    lines = [
        bold("treeflow") + dim(" · pick a conversation root"),
        dim("    ↑↓ move · ⏎ select · 1-9 jump · a scope · q quit"),
        dim(f"    scope: {scope}"),
        "",
    ]
    for i, r in enumerate(visible):
        abs_idx = offset + i
        num_str = f"{abs_idx + 1:>{num_w}}."
        nat = purple("★") if r["native_at_root"] else " "
        ts_raw = ts_strs[i]
        ts_padded = ts_raw + " " * max(0, ts_w - _vwidth(ts_raw))
        nodes_label = "node " if r["node_count"] == 1 else "nodes"
        nodes_raw = f"{r['node_count']:>{max_n_w}} {nodes_label}"
        title = _truncate_w(re.sub(r"\s+", " ", r["title"]).strip(), title_w)
        dir_str = ""
        if show_dir:
            short = r["cwd"].rsplit("/", 1)[-1] or r["slug"]
            short = _truncate_w(short, dir_w)
            dir_str = dim(short) + " " * max(0, dir_w - _vwidth(short)) + "  "
        if abs_idx == selected:
            arrow = green("▶")
            row = (f"  {arrow} {bold(num_str)} {nat} {dim(ts_padded)}  "
                   f"{dim(nodes_raw)}  {dir_str}{bold(title)}")
        else:
            row = (f"    {dim(num_str)} {nat} {dim(ts_padded)}  "
                   f"{dim(nodes_raw)}  {dir_str}{title}")
        lines.append(row)
    if len(roots) > page_size:
        lines.append(dim(f"    … showing {offset + 1}-{offset + len(visible)} of {len(roots)}"))
    for line in lines:
        print(line)
    return len(lines), page_size


def pick_project(default_path: str, all_projects: bool = False,
                 driver: Any = None) -> Optional[Tuple[str, str]]:
    """Interactive root-conversation picker.

    Returns (cwd, root_uuid) or None. `cwd` is the path to feed into the
    driver's gather() and `root_uuid` scopes subsequent commands to that
    root's subtree."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    try:
        from termios import tcgetattr  # noqa: F401
    except ImportError:
        return None

    drv = driver or _get_driver(_cfg("tool", default="claude"))

    def setup(use_all: bool):
        roots, note = drv.scan_roots(default_path, all_projects=use_all)
        return roots, note

    use_all = all_projects
    roots, scope_note = setup(use_all)
    if not roots and not use_all:
        # No project at cwd — auto-toggle to all so the picker is still useful.
        use_all = True
        roots, scope_note = setup(True)
    if not roots:
        return None

    selected = 0
    offset = 0
    show_dir = use_all  # only show project-dir column when listing across dirs

    drawn, page = _root_render(roots, selected, offset, scope_note, show_dir)
    with _RawInput() as raw:
        while True:
            try:
                key = raw.read_key()
            except KeyboardInterrupt:
                _menu_clear(drawn)
                return None

            old_selected = selected
            if key == "down":
                selected = (selected + 1) % len(roots)
            elif key == "up":
                selected = (selected - 1) % len(roots)
            elif key == "enter":
                _menu_clear(drawn)
                r = roots[selected]
                return (r["cwd"], r["root_uuid"])
            elif key in ("q", "Q", "esc"):
                _menu_clear(drawn)
                return None
            elif key in ("a", "A"):
                use_all = not use_all
                roots, scope_note = setup(use_all)
                if not roots:
                    use_all = not use_all
                    roots, scope_note = setup(use_all)
                show_dir = use_all
                selected = 0
                offset = 0
                _menu_clear(drawn)
                drawn, page = _root_render(roots, selected, offset, scope_note, show_dir)
                continue
            elif key.isdigit() and key != "0":
                idx = int(key) - 1
                if 0 <= idx < len(roots):
                    _menu_clear(drawn)
                    r = roots[idx]
                    return (r["cwd"], r["root_uuid"])

            if selected != old_selected:
                if selected < offset:
                    offset = selected
                elif selected >= offset + page:
                    offset = selected - page + 1
                _menu_clear(drawn)
                drawn, page = _root_render(roots, selected, offset, scope_note, show_dir)


# (Old action menu removed — the post-project flow is now the unified
# `browse_project` browser with a persistent search box and Tab-cycled
# view modes. Use the `treeflow <subcommand>` CLI for non-interactive workflows.)


class _RawInput:
    """Hold the terminal in cbreak mode for the entire interactive session.
    Switching modes between every keystroke (as a per-call enter/exit did)
    lets the canonical-mode tty between reads buffer bytes the menu cares
    about, sometimes losing the leading ESC of an arrow sequence."""

    def __init__(self) -> None:
        import termios
        import tty
        self.fd = sys.stdin.fileno()
        self.old = termios.tcgetattr(self.fd)
        tty.setcbreak(self.fd)
        self.log = (os.environ.get("TREEFLOW_DEBUG_KEYS") == "1"
                    or bool(_cfg("debug", "log_keys", default=False)))

    def close(self) -> None:
        import termios
        # TCSAFLUSH (vs TCSANOW) drains any pending raw-mode input that wasn't
        # consumed before reverting to canonical mode — without it, stale bytes
        # (e.g. an arrow-key sequence the user typed-ahead) get fed to the next
        # input() call and show up literally as `^[[B`.
        termios.tcsetattr(self.fd, termios.TCSAFLUSH, self.old)

    def __enter__(self) -> "_RawInput":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _getch(self) -> str:
        # Bypass Python's stdin TextIOWrapper buffering — go straight to the
        # underlying file descriptor. Without this, `sys.stdin.read(1)` can
        # block until a chunk fills even in cbreak mode, so users see "any key
        # closes the menu" because keystrokes only arrive once they hit Enter
        # (and then the buffered ESC sequence collapses into a single Enter).
        b = os.read(self.fd, 1)
        if not b:
            return ""  # EOF — caller treats as quit
        try:
            return b.decode("utf-8")
        except UnicodeDecodeError:
            return b.decode("utf-8", errors="replace")

    def _wait_more(self, timeout: float) -> bool:
        import select
        r, _, _ = select.select([self.fd], [], [], timeout)
        return bool(r)

    def read_key(self) -> str:
        seq: List[str] = []

        def trace(label: str) -> str:
            if self.log:
                raw = "".join(seq)
                hexed = " ".join(f"{ord(c):02x}" for c in raw)
                sys.stderr.write(f"[treeflow-keys] {label}  raw=[{hexed}]\n")
                sys.stderr.flush()
            return label

        c = self._getch(); seq.append(c)
        if c == "":
            return trace("esc")  # stdin closed
        if c == "\t":
            return trace("tab")
        if c in ("\r", "\n"):
            return trace("enter")
        if c == "\x03":
            raise KeyboardInterrupt
        if c == "\x7f":
            return trace("backspace")
        if c != "\x1b":
            return trace(c)

        if not self._wait_more(0.15):
            return trace("esc")
        c2 = self._getch(); seq.append(c2)
        if c2 not in ("[", "O"):
            return trace("unknown")  # Alt+key or unrecognized — don't quit
        if not self._wait_more(0.15):
            return trace("esc")
        c3 = self._getch(); seq.append(c3)
        mapped = {"A": "up", "B": "down", "C": "right", "D": "left", "Z": "shift-tab"}.get(c3)
        if mapped:
            return trace(mapped)
        # CSI sequence with parameters (e.g. ESC [ 1 ; 5 A for Ctrl+Up). Read
        # bytes until we hit a final letter or "~", then report as unknown.
        while True:
            if c3 == "~" or c3.isalpha():
                break
            if not self._wait_more(0.05):
                break
            c3 = self._getch(); seq.append(c3)
        return trace("unknown")


def _read_key_via(raw: Optional[_RawInput] = None) -> str:
    """Convenience wrapper that uses an existing _RawInput if provided,
    otherwise creates a short-lived one (only used by the legacy code paths)."""
    if raw is not None:
        return raw.read_key()
    with _RawInput() as ri:
        return ri.read_key()


def _menu_clear(n: int) -> None:
    """Move cursor up n lines and clear each one."""
    for _ in range(n):
        sys.stdout.write("\x1b[1A\x1b[2K")
    sys.stdout.flush()


def main(argv: Optional[List[str]] = None) -> None:
    ap = build_parser()
    args = ap.parse_args(argv)
    driver = _driver_for(args)

    if args.cmd:
        # Explicit subcommand — keep cwd as the default project unless -p was given.
        if args.path is None:
            args.path = os.getcwd()
        args.func(args)
        return

    # Non-tty interactive request: behave like `list` (legacy default).
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        chosen_path = args.path or os.getcwd()
        chosen_root = args.scope_root
        ns = argparse.Namespace(
            path=chosen_path, scope_root=chosen_root, cmd="list",
            tool=args.tool,
            leaves=False, limit=0, tree=False, json=False, func=cmd_browse,
        )
        ns.func(ns)
        return

    # Two-layer state machine: project picker → unified browser.
    # `BACK` from the browser pops back to the project picker; either layer's
    # `Ctrl+C` (KeyboardInterrupt) drops out of the whole interactive flow.
    layer = "project"
    chosen_path: Optional[str] = args.path
    chosen_root: Optional[str] = args.scope_root
    while True:
        if layer == "project":
            if chosen_path is not None:
                layer = "browse"
                continue
            picked = pick_project(os.getcwd(),
                                  all_projects=args.all_projects,
                                  driver=driver)
            if picked is None:
                return  # quit
            chosen_path, chosen_root = picked
            layer = "browse"
        elif layer == "browse":
            try:
                pd, nodes, native, raw = driver.gather(chosen_path, chosen_root)
            except SystemExit:
                return
            scope_summary = chosen_path
            if chosen_root:
                root_node = nodes.get(chosen_root)
                if root_node:
                    snippet = re.sub(r"\s+", " ", root_node["text"]).strip()
                    if len(snippet) > 50:
                        snippet = snippet[:49] + "…"
                    scope_summary = f"{chosen_path} · root {chosen_root[:8]} · {snippet}"
            # Auto-exec is the user opt-in to fold the detail view's two-
            # stage Enter (reveal → launch) into a single Enter. Top-level
            # `-x` and `[browser] auto_exec = true` both flip this on.
            auto_exec = bool(getattr(args, "exec_", False)) or bool(
                _cfg("browser", "auto_exec", default=False))
            result = browse_project(pd, nodes, native, scope_summary,
                                    driver=driver, raw_data=raw,
                                    auto_exec=auto_exec)
            if result is None:
                return
            if result is BACK:
                chosen_path = None
                chosen_root = None
                layer = "project"
                continue
            # Legacy path (driver=None): detail view skipped, emit resume here.
            driver.emit_resume(pd, result, raw, exec_after=auto_exec)
            return


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
        sys.exit(130)
