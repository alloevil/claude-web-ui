# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

A local web interface for Claude Code. The browser connects to a Python backend via WebSocket, which spawns the `claude` CLI in stream-json mode and streams its output back. No SDK dependency. No build step — the frontend is vanilla HTML/CSS/JS served as static files.

## Commands

```bash
# Install dependencies
pip install -r requirements.txt

# Run the server (auto-reload enabled)
uvicorn server:app --reload --port 8080

# Or use the convenience script (installs deps + starts server)
bash start.sh
```

There is no test suite or linter configured.

## Architecture

**Backend** (`server.py`) — A FastAPI file that:
- Serves the static frontend from `static/` (mounted at `/`)
- Exposes REST endpoints under `/api/` for session CRUD, config, file browsing, and runtime status
- Hosts a WebSocket endpoint at `/ws/{session_id}` that bridges the browser to the `claude` CLI via `cli_bridge.py`
- Stores session metadata (user-given names) in-memory (`sessions_meta` dict); session content/history lives on disk in the CLI's transcripts
- Tracks active query tasks (`active_tasks`) and CLI processes (`active_procs`) to support interrupt/cancel

**CLI bridge** (`cli_bridge.py`):
- `ClaudeProcess.run()` — spawns `claude -p --output-format stream-json --input-format stream-json [--session-id|-r] [--model] --dangerously-skip-permissions`, writes the user turn to stdin, yields parsed NDJSON event dicts, kills the child on finish/cancel
- `list_session_files()` / `read_session_messages()` / `delete_session_file()` — rebuild session list and history from `~/.claude/projects/<slug>/<sessionId>.jsonl`, where `slug = re.sub(r'[^a-zA-Z0-9]', '-', abspath(cwd))`

**Frontend** (`static/`) — Three files with no build pipeline and no external libraries:
- `index.html` — Layout with sidebar (session list), main chat area, and CWD dialog
- `app.js` — All frontend logic: WebSocket handling, a self-contained markdown renderer + JSON arg highlighting, autocomplete (slash commands and @file mentions), session management, input history (localStorage)
- `style.css` — Dark theme using CSS custom properties

## Data Flow

```
User types message → app.js → WebSocket JSON → server.py
  → cli_bridge.ClaudeProcess.run(prompt) → spawn `claude` (stream-json) → NDJSON events
  → _forward_event() → WebSocket JSON → app.js → DOM rendering (self-contained markdown renderer + JSON arg highlighting)
```

## WebSocket Message Types

Server-to-client messages that `app.js` handles:
- `text_delta` / `text` — Incremental text content
- `thinking` — Extended thinking content (rendered in collapsible block)
- `tool_use` / `tool_use_start` — Tool invocation with name and input
- `tool_result` — Tool output (rendered in collapsible block)
- `result` — Final message with cost, turns, subtype
- `usage` — Token count updates
- `system` — Init data (model, tools, cwd, slash_commands from the CLI `init` event)
- `session_ready` — CLI session ID assignment
- `error` — Error messages

## Session ID Mapping

Sessions use a two-layer ID system: `sessions_meta` keys are UUIDs created by the REST API. On the first turn that UUID is passed to the CLI as `--session-id`, so the CLI session ID equals the UI UUID; the mapping is recorded in `sessions_meta[sid]["sdk_session_id"]` and later turns resume via `-r`. History loading and deletion locate the transcript `~/.claude/projects/<slug>/<session_id>.jsonl`.

## Key Implementation Details

- `cli_bridge.py` replaces the former `claude-agent-sdk`: `ClaudeProcess.run()` for streaming chat, and jsonl readers for `list_session_files()` / `read_session_messages()` / `delete_session_file()`
- Permissions: the CLI is spawned with `--dangerously-skip-permissions` (equivalent to the old `bypassPermissions`)
- The default working directory (`config_cwd`) starts as `$HOME` and can be changed via the CWD dialog or `/api/config/cwd`; it also selects which `~/.claude/projects/<slug>` folder sessions are listed from
- Slash commands are initially hardcoded in `app.js` but get replaced by the CLI-reported commands on `system.init`
- Tool call rendering uses `summarizeToolInput()` in `app.js` to produce a one-line argument summary; tool inputs are pretty-printed with regex JSON highlighting
- Markdown rendering: a self-contained `renderMarkdown()` in `app.js` (no external libraries); copy buttons added dynamically after rendering
