"""
CLI bridge for Claude Code Web UI.

Replaces the `claude_agent_sdk` dependency by spawning the `claude` CLI in
stream-json mode and parsing its NDJSON output. Also rebuilds session listing
and history from the CLI's on-disk transcripts at
`~/.claude/projects/<slug>/<sessionId>.jsonl`.

Why the CLI instead of the SDK: it is model/router-agnostic (each spawn can point
at a different ANTHROPIC_BASE_URL / --model), needs no SDK version pinning, and
the stream-json event shapes are identical to what the SDK yielded — so the
WebSocket protocol the frontend already speaks is preserved unchanged.
"""

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any, AsyncIterator, Optional


# ─── CLI process ─────────────────────────────────────────────────────────────


class ClaudeProcess:
    """A single `claude` CLI invocation in stream-json mode.

    One invocation == one user turn (the SDK's "one query per message" model).
    Multi-turn continuity comes from `--session-id` (first turn) / `-r` (resume),
    not from keeping the process alive. The process is killed on cancel/close.
    """

    def __init__(self) -> None:
        self._proc: Optional[asyncio.subprocess.Process] = None

    async def run(
        self,
        prompt: str,
        *,
        cwd: str,
        session_id: Optional[str] = None,
        resume: Optional[str] = None,
        model: Optional[str] = None,
        include_partial_messages: bool = True,
    ) -> AsyncIterator[dict]:
        """Spawn `claude`, feed `prompt` on stdin, yield parsed NDJSON events.

        Non-JSON stdout lines are skipped. The child is always terminated when
        the generator finishes or is cancelled.
        """
        args = [
            "-p",
            "--verbose",
            "--output-format", "stream-json",
            "--input-format", "stream-json",
            "--dangerously-skip-permissions",
        ]
        if include_partial_messages:
            args.append("--include-partial-messages")
        if resume:
            args += ["-r", resume]
        elif session_id:
            args += ["--session-id", session_id]
        if model:
            args += ["--model", model]

        env = dict(os.environ)
        # If an explicit API key is set, drop the auth token so they don't compete
        # (mirrors codebench). Otherwise inherit whatever auth the CLI already uses.
        if env.get("ANTHROPIC_API_KEY"):
            env.pop("ANTHROPIC_AUTH_TOKEN", None)

        self._proc = await asyncio.create_subprocess_exec(
            "claude", *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
        )

        # Write the single user turn, then close stdin so the CLI runs to completion.
        msg = json.dumps({"type": "user", "message": {"role": "user", "content": prompt}})
        try:
            self._proc.stdin.write((msg + "\n").encode())
            await self._proc.stdin.drain()
            self._proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass

        try:
            assert self._proc.stdout is not None
            async for line in self._proc.stdout:
                text = line.decode("utf-8", "replace").strip()
                if not text:
                    continue
                try:
                    yield json.loads(text)
                except json.JSONDecodeError:
                    continue  # skip non-JSON lines (mirrors codebench's buffer logic)
        finally:
            self.kill()

    def kill(self) -> None:
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.kill()
            except ProcessLookupError:
                pass


# ─── On-disk session transcripts ─────────────────────────────────────────────


def project_slug(cwd: str) -> str:
    """Map a working directory to its ~/.claude/projects/<slug> folder name.

    Verified against real transcript dirs: the slug is the absolute path with
    every non-alphanumeric character replaced by '-'.
    """
    return re.sub(r"[^a-zA-Z0-9]", "-", os.path.abspath(cwd))


def project_dir(cwd: str) -> Path:
    return Path.home() / ".claude" / "projects" / project_slug(cwd)


def list_session_files(cwd: str) -> list[dict]:
    """List on-disk sessions for `cwd`, newest first.

    Each entry: {session_id, summary, created_at, mtime}. `summary` is the first
    user message (clipped); `created_at` is the file mtime ISO string.
    """
    import datetime

    d = project_dir(cwd)
    if not d.is_dir():
        return []
    out = []
    for f in d.glob("*.jsonl"):
        try:
            mtime = f.stat().st_mtime
            out.append({
                "session_id": f.stem,
                "summary": _first_user_text(f),
                "created_at": datetime.datetime.fromtimestamp(mtime).isoformat(),
                "mtime": mtime,
            })
        except OSError:
            continue
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def _first_user_text(path: Path, clip: int = 60) -> str:
    """First human user message in a transcript, for use as a session title."""
    try:
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if o.get("type") != "user":
                    continue
                content = (o.get("message") or {}).get("content")
                text = content if isinstance(content, str) else _text_from_blocks(content)
                text = (text or "").strip()
                if text:
                    return text[:clip] + ("…" if len(text) > clip else "")
    except OSError:
        pass
    return ""


def _text_from_blocks(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    return "".join(
        b.get("text", "") for b in content
        if isinstance(b, dict) and b.get("type") == "text"
    )


def read_session_messages(cwd: str, session_id: str) -> list[dict]:
    """Reconstruct a session's message history from its jsonl transcript.

    Output shape matches the frontend's `loadHistory` expectation:
      {"role": "user", "content": str}
      {"role": "assistant", "blocks": [{type:text|thinking|tool_use|tool_result, ...}]}
    Tool-result lines (which the CLI records as `user` messages) are folded into
    the preceding assistant message so the UI can attach them to the tool call.
    """
    path = project_dir(cwd) / f"{session_id}.jsonl"
    if not path.is_file():
        return []

    result: list[dict] = []
    last_assistant: Optional[dict] = None

    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except json.JSONDecodeError:
                continue
            typ = o.get("type")
            if typ not in ("user", "assistant"):
                continue
            message = o.get("message") or {}
            content = message.get("content")

            if typ == "user":
                # A user line is either a real human turn (str content) or a
                # tool_result carrier (list of tool_result blocks).
                if isinstance(content, str):
                    if content.strip():
                        result.append({"role": "user", "content": content})
                        last_assistant = None
                elif isinstance(content, list):
                    tool_results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
                    if tool_results and last_assistant is not None:
                        for b in tool_results:
                            c = b.get("content")
                            last_assistant["blocks"].append({
                                "type": "tool_result",
                                "content": c if isinstance(c, str) else json.dumps(c),
                                "is_error": bool(b.get("is_error")),
                            })
            elif typ == "assistant":
                blocks = []
                for b in (content or []):
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt == "text":
                        if b.get("text"):
                            blocks.append({"type": "text", "text": b["text"]})
                    elif bt == "thinking":
                        t = b.get("thinking", "")
                        if t:
                            blocks.append({"type": "thinking", "text": t})
                    elif bt == "tool_use":
                        blocks.append({"type": "tool_use", "name": b.get("name", ""), "input": b.get("input", {})})
                if blocks:
                    msg = {"role": "assistant", "blocks": blocks}
                    result.append(msg)
                    last_assistant = msg

    return result


def delete_session_file(cwd: str, session_id: str) -> None:
    try:
        (project_dir(cwd) / f"{session_id}.jsonl").unlink(missing_ok=True)
    except OSError:
        pass
