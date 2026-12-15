"""Reads the daily JSONL files ``otel-sink.py`` writes under ``~/.claude/otel``.

Retains, per record, only the figures and identifiers the report joins on: an
``api_request`` (cost, tokens, cache split, request and session ids), a
``compaction`` (tokens before and after, trigger) and a
``hook_execution_complete`` (event, duration, context injected, blocks). Every
other event, and every other attribute, is dropped on the spot.

Refuses: it never reads prompt, response, tool input or API body attributes,
even when a session ran with a content option; it never contacts a collector;
it never estimates a figure the event did not carry — a missing one stays
``None``. A malformed line, a record of unknown shape or a request id seen twice
becomes a warning naming its file and line.

Attribute names checked against the events of Claude Code 2.1.347; a field
renamed in a later release reads as absent, not as zero.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

OTEL_DIR = Path.home() / ".claude" / "otel"
API_REQUEST = "claude_code.api_request"
COMPACTION = "claude_code.compaction"
HOOK_RUN = "claude_code.hook_execution_complete"


@dataclass(frozen=True)
class ApiRequest:
    request_id: str | None
    session_id: str
    t: float | None
    model: str
    cost_usd: float | None
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    cache_creation_tokens: int | None
    cache_creation_5m_tokens: int | None
    cache_creation_1h_tokens: int | None
    query_source: str
    agent_name: str
    skill_name: str
    workflow_run_id: str
    workflow_name: str


@dataclass(frozen=True)
class Compaction:
    session_id: str
    t: float | None
    trigger: str
    pre_tokens: int | None
    post_tokens: int | None


@dataclass(frozen=True)
class HookRun:
    session_id: str
    t: float | None
    hook_event: str
    tool_name: str
    total_duration_ms: int | None
    additional_context_chars: int | None
    num_blocking: int | None


@dataclass(frozen=True)
class OtelJournal:
    files: tuple[Path, ...]
    api_requests: tuple[ApiRequest, ...]
    compactions: tuple[Compaction, ...]
    hook_runs: tuple[HookRun, ...]
    warnings: tuple[str, ...]


def journal_files(folder: Path, first_day: date, last_day: date) -> list[Path]:
    """The daily files present for the days of the window, oldest first."""
    found = []
    day = first_day
    while day <= last_day:
        candidate = folder / f"{day:%Y-%m-%d}.jsonl"
        if candidate.is_file():
            found.append(candidate)
        day += timedelta(days=1)
    return found


def _integer(raw) -> int | None:
    # OTel log attributes arrive as strings as often as numbers ("num_blocking": "0").
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return None


def _decimal(raw) -> float | None:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _text(raw) -> str:
    return raw if isinstance(raw, str) else ""


def read_journal(files, start: float | None = None, end: float | None = None) -> OtelJournal:
    """One pass over each file; records outside [start, end) (epoch seconds) are skipped."""
    requests: list[ApiRequest] = []
    compactions: list[Compaction] = []
    hooks: list[HookRun] = []
    warnings: list[str] = []
    seen_requests: set[str] = set()
    for path in files:
        try:
            handle = path.open(encoding="utf-8", errors="replace")
        except OSError as exc:
            warnings.append(f"{path.name}: unreadable ({exc.strerror})")
            continue
        with handle:
            for number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    warnings.append(f"{path.name}:{number}: not JSON")
                    continue
                if not isinstance(record, dict) or not isinstance(record.get("attrs"), dict):
                    warnings.append(f"{path.name}:{number}: record without attrs")
                    continue
                name = record.get("name")
                if record.get("signal") != "log" or name not in (API_REQUEST, COMPACTION, HOOK_RUN):
                    continue
                t = _decimal(record.get("t"))
                if t is not None and ((start is not None and t < start)
                                      or (end is not None and t >= end)):
                    continue
                a = record["attrs"]
                session = _text(a.get("session.id"))
                if name == API_REQUEST:
                    request_id = _text(a.get("request_id")) or None
                    if request_id:
                        if request_id in seen_requests:
                            warnings.append(f"{path.name}:{number}: request {request_id} seen twice, kept once")
                            continue
                        seen_requests.add(request_id)
                    requests.append(ApiRequest(
                        request_id, session, t, _text(a.get("model")),
                        _decimal(a.get("cost_usd")),
                        _integer(a.get("input_tokens")), _integer(a.get("output_tokens")),
                        _integer(a.get("cache_read_tokens")),
                        _integer(a.get("cache_creation_tokens")),
                        _integer(a.get("cache_creation_5m_tokens")),
                        _integer(a.get("cache_creation_1h_tokens")),
                        _text(a.get("query_source")), _text(a.get("agent.name")),
                        _text(a.get("skill.name")), _text(a.get("workflow.run_id")),
                        _text(a.get("workflow.name"))))
                elif name == COMPACTION:
                    compactions.append(Compaction(
                        session, t, _text(a.get("trigger")),
                        _integer(a.get("pre_tokens")), _integer(a.get("post_tokens"))))
                else:
                    hooks.append(HookRun(
                        session, t, _text(a.get("hook_event")),
                        _text(a.get("tool_name")),
                        _integer(a.get("total_duration_ms")),
                        _integer(a.get("additional_context_chars")),
                        _integer(a.get("num_blocking"))))
    return OtelJournal(tuple(files), tuple(requests), tuple(compactions), tuple(hooks),
                       tuple(warnings))
