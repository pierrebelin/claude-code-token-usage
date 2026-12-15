#!/usr/bin/env python3
"""Claude Code tokens and dollars of one project, per session, subagent, skill and workflow run.

Usage:
    python3 token-report.py [--project TEXT] [--days N] [--until YYYY-MM-DD] [--top N]

The transcripts are the base: every `*.jsonl` under the project folders of
`~/.claude/projects` whose name contains `--project` (by default the repository
folder name, non-alphanumerics turned into `-`), subagents and workflow agents
included. The cost is computed from the LiteLLM price grid `cc-usage.py` keeps.

The OTel journal `otel-sink.py` writes is an optional enrichment: when
`~/.claude/otel/<date>.jsonl` exists for a day of the window, each API request
is joined on its `request_id` and the report shows Claude Code's own `cost_usd`
next to the computed one, the 5 min / 1 h cache writes, the compactions and the
hooks. Without it, the report says so in one line and stands on the transcripts.

Refuses: it reads no message content — only usage, model, ids and the skill
attribution; it counts assistant lines only (an `api-request-blob` line copies
the request and would double everything); it never fills a missing OTel figure
with the computed one, nor the other way round.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path

from otel_log import OTEL_DIR, OtelJournal, journal_files, read_journal


def _load_cc_usage():
    if "cc_usage" in sys.modules:
        return sys.modules["cc_usage"]
    spec = importlib.util.spec_from_file_location("cc_usage", Path(__file__).with_name("cc-usage.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules["cc_usage"] = module
    spec.loader.exec_module(module)
    return module


cc_usage = _load_cc_usage()

PROJECTS_DIR = Path.home() / ".claude" / "projects"
DEFAULT_DAYS = 7
DEFAULT_TOP = 10
WORKFLOW_JOURNAL = "journal.jsonl"
NO_OTEL = "no OTel data in ~/.claude/otel — transcripts only"


@dataclass(frozen=True)
class Scope:
    """Who produced a transcript: the session itself, a subagent, or an agent of a workflow run."""

    session_id: str
    project: str
    kind: str                 # "main", "subagent" or "workflow"
    agent_id: str = ""
    agent_type: str = ""
    workflow_run: str = ""
    label: str = ""
    phase: str = ""


@dataclass(frozen=True)
class Message:
    message_id: str
    request_id: str
    model: str
    skill: str
    when: datetime | None
    usage: dict
    scope: Scope


@dataclass(frozen=True)
class TranscriptRead:
    messages: tuple[Message, ...]
    warnings: tuple[str, ...]


@dataclass
class Totals:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    cost: float = 0.0
    messages: int = 0
    unpriced: int = 0
    otel_cost: float = 0.0
    otel_matched: int = 0
    members: set = field(default_factory=set)

    @property
    def tokens(self) -> int:
        return self.input + self.output + self.cache_read + self.cache_write_5m + self.cache_write_1h


@dataclass(frozen=True)
class OtelSummary:
    files: tuple[str, ...]
    requests: int
    cost_usd: float
    cache_write_5m: int
    cache_write_1h: int
    unmatched_cost_usd: float
    unmatched_requests: int
    other_sessions: int
    compactions: tuple
    hooks: tuple
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class TokenReport:
    projects: tuple[str, ...]
    start: datetime
    end: datetime
    total: Totals
    sessions: dict
    subagents: dict
    skills: dict
    workflows: dict
    models: dict
    otel_by_session: dict
    otel: OtelSummary | None
    warnings: tuple[str, ...]


def default_needle(cwd: Path) -> str:
    """The repository folder name the way Claude Code spells it in `~/.claude/projects`."""
    root = cwd
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd,
                             capture_output=True, text=True, timeout=10).stdout.strip()
        if top:
            root = Path(top)
    except (OSError, subprocess.SubprocessError):
        pass
    return re.sub(r"[^A-Za-z0-9]", "-", root.name)


def project_dirs(projects_dir: Path, needle: str) -> list[Path]:
    return sorted(p for p in projects_dir.glob("*") if p.is_dir() and needle in p.name)


def window(days: int, until: date) -> tuple[datetime, datetime]:
    """[start, end) in local time: `days` whole days ending with `until`."""
    end = datetime.combine(until + timedelta(days=1), time.min).astimezone()
    return end - timedelta(days=days), end


def _read_json(path: Path) -> dict:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _workflow_labels(journal: Path) -> dict[str, tuple[str, str]]:
    """agentId → (label, phase), from the `started` lines of a workflow run journal."""
    labels = {}
    try:
        handle = journal.open(encoding="utf-8", errors="replace")
    except OSError:
        return labels
    with handle:
        for line in handle:
            # The `result` lines carry whole agent outputs: never parsed.
            if '"started"' not in line[:40]:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("type") == "started" and entry.get("agentId"):
                labels[entry["agentId"]] = (entry.get("label") or "", entry.get("phase") or "")
    return labels


def _scope(path: Path, project: Path, journals: dict) -> Scope | None:
    parts = path.relative_to(project).parts
    session = parts[0].removesuffix(".jsonl")
    if len(parts) == 1:
        return Scope(session, project.name, "main")
    if "subagents" not in parts or not path.name.startswith("agent-"):
        return None
    agent_id = path.stem.removeprefix("agent-")
    meta = _read_json(path.with_name(f"{path.stem}.meta.json"))
    agent_type = meta.get("agentType") or ""
    label = meta.get("description") or ""
    if "workflows" in parts:
        run_dir = path.parent
        if run_dir not in journals:
            journals[run_dir] = _workflow_labels(run_dir / WORKFLOW_JOURNAL)
        journal_label, phase = journals[run_dir].get(agent_id, ("", ""))
        return Scope(session, project.name, "workflow", agent_id, agent_type, run_dir.name,
                     journal_label or label, phase or meta.get("workflowPhase") or "")
    return Scope(session, project.name, "subagent", agent_id, agent_type, "", label)


def _moment(raw) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def read_transcripts(dirs, start: datetime, end: datetime) -> TranscriptRead:
    """Every billed message of the window, one per message id, with its last usage."""
    messages: list[Message] = []
    warnings: list[str] = []
    journals: dict = {}
    for project in dirs:
        for path in sorted(project.rglob("*.jsonl")):
            if path.name == WORKFLOW_JOURNAL:
                continue
            if cc_usage.stale(path, start):
                continue
            scope = _scope(path, project, journals)
            if scope is None:
                warnings.append(f"{path.relative_to(project.parent)}: not a session or agent transcript, skipped")
                continue
            kept: dict[str, Message] = {}
            with path.open(encoding="utf-8", errors="replace") as handle:
                for number, line in enumerate(handle, 1):
                    if '"assistant"' not in line or '"usage"' not in line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        warnings.append(f"{path.name}:{number}: not JSON")
                        continue
                    if entry.get("type") != "assistant":
                        continue
                    message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
                    mid = message.get("id")
                    if not mid or not isinstance(message.get("usage"), dict):
                        continue
                    # A message spans several lines while it streams: the last usage is the billed one.
                    kept[mid] = Message(mid, entry.get("requestId") or "",
                                        message.get("model") or "unknown",
                                        entry.get("attributionSkill") or "",
                                        _moment(entry.get("timestamp")), message["usage"], scope)
            messages.extend(m for m in kept.values()
                            if m.when is None or start <= m.when < end)
    return TranscriptRead(tuple(messages), tuple(warnings))


def _add(totals: Totals, message: Message, rates, otel_cost: float | None, member: str):
    inp, out, read, w5m, w1h = cc_usage.usage_parts(message.usage)
    totals.input += inp
    totals.output += out
    totals.cache_read += read
    totals.cache_write_5m += w5m
    totals.cache_write_1h += w1h
    totals.messages += 1
    totals.members.add(member)
    if rates is None:
        totals.unpriced += 1
    else:
        totals.cost += cc_usage.input_cost(message.usage, rates) + cc_usage.output_cost(message.usage, rates)
    if otel_cost is not None:
        totals.otel_cost += otel_cost
        totals.otel_matched += 1


def build_report(read: TranscriptRead, table: dict, journal: OtelJournal | None,
                 projects=(), start: datetime | None = None,
                 end: datetime | None = None) -> TokenReport:
    memo: dict = {}
    sessions_seen = {m.scope.session_id for m in read.messages}
    by_request = {}
    otel_by_session: dict[str, float] = defaultdict(float)
    otel = None
    if journal is not None and journal.files:
        mine = [r for r in journal.api_requests if r.session_id in sessions_seen]
        by_request = {r.request_id: r for r in mine if r.request_id}
        for request in mine:
            otel_by_session[request.session_id] += request.cost_usd or 0.0
    total = Totals()
    groups = {name: defaultdict(Totals) for name in ("sessions", "subagents", "skills", "workflows", "models")}
    matched: set[str] = set()
    for message in read.messages:
        rates = cc_usage.resolve_rates(message.model, table, memo)
        request = by_request.get(message.request_id) if message.request_id else None
        otel_cost = request.cost_usd if request is not None else None
        if request is not None:
            matched.add(message.request_id)
        scope = message.scope
        _add(total, message, rates, otel_cost, scope.session_id)
        _add(groups["sessions"][scope.session_id], message, rates, otel_cost, scope.project)
        _add(groups["models"][message.model], message, rates, otel_cost, scope.session_id)
        if scope.kind != "main":
            _add(groups["subagents"][scope.agent_type or "(type unknown)"], message, rates,
                 otel_cost, scope.agent_id)
        if message.skill:
            _add(groups["skills"][message.skill], message, rates, otel_cost, scope.session_id)
        if scope.kind == "workflow":
            _add(groups["workflows"][scope.workflow_run], message, rates, otel_cost, scope.agent_id)
    if journal is not None and journal.files:
        mine = [r for r in journal.api_requests if r.session_id in sessions_seen]
        unmatched = [r for r in mine if r.request_id not in matched]
        otel = OtelSummary(
            tuple(p.name for p in journal.files), len(mine),
            sum(r.cost_usd or 0.0 for r in mine),
            sum(r.cache_creation_5m_tokens or 0 for r in mine),
            sum(r.cache_creation_1h_tokens or 0 for r in mine),
            sum(r.cost_usd or 0.0 for r in unmatched), len(unmatched),
            len({r.session_id for r in journal.api_requests} - sessions_seen),
            tuple(c for c in journal.compactions if c.session_id in sessions_seen),
            tuple(h for h in journal.hook_runs if h.session_id in sessions_seen),
            journal.warnings)
    return TokenReport(tuple(projects), start, end, total,
                       *(dict(groups[name]) for name in ("sessions", "subagents", "skills", "workflows", "models")),
                       dict(otel_by_session), otel, read.warnings)


MONEY_FINE_BELOW = 10.0       # dollars: under it, two decimals hide a one-request gap


def _money(value: float) -> str:
    return f"{value:,.2f}" if abs(value) >= MONEY_FINE_BELOW else f"{value:.4f}"


def _table(headers, rows, aligns) -> list[str]:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def line(cells):
        return "  ".join(c.ljust(widths[i]) if aligns[i] == "l" else c.rjust(widths[i])
                         for i, c in enumerate(cells)).rstrip()
    return [line(headers), "  ".join("-" * w for w in widths)] + [line(r) for r in rows]


def _group_rows(groups: dict, top: int, with_otel: bool, members: str) -> tuple[list, list, list]:
    headers = ["", members, "msgs", "input", "output", "cache read", "write 5m", "write 1h", "computed $"]
    aligns = ["l"] + ["r"] * 8
    if with_otel:
        headers += ["OTel $", "joined"]
        aligns += ["r", "r"]
    rows = []
    for name, t in sorted(groups.items(), key=lambda kv: -kv[1].cost)[:top]:
        row = [name, str(len(t.members)), str(t.messages), cc_usage.human(t.input),
               cc_usage.human(t.output), cc_usage.human(t.cache_read),
               cc_usage.human(t.cache_write_5m), cc_usage.human(t.cache_write_1h),
               _money(t.cost) + ("*" if t.unpriced else "")]
        if with_otel:
            row += [_money(t.otel_cost) if t.otel_matched else "—", f"{t.otel_matched}/{t.messages}"]
        rows.append(row)
    return headers, rows, aligns


def render_report(report: TokenReport, top: int = DEFAULT_TOP) -> str:
    out = []
    span = ""
    if report.start and report.end:
        span = f"{report.start:%Y-%m-%d} → {(report.end - timedelta(days=1)):%Y-%m-%d}"
    t = report.total
    out.append(f"Claude Code tokens {span}  ·  {', '.join(report.projects) or '(no project)'}")
    out.append(f"{len(report.sessions)} sessions, {t.messages} messages, "
               f"{cc_usage.human(t.tokens)} tokens, computed ${_money(t.cost)}")
    with_otel = report.otel is not None
    if with_otel:
        o = report.otel
        out.append(f"OTel ({', '.join(o.files)}): {o.requests} requests, cost_usd ${_money(o.cost_usd)} "
                   f"— joined to transcripts: {t.otel_matched}/{t.messages} messages, ${_money(t.otel_cost)}; "
                   f"not in transcripts: {o.unmatched_requests} requests, ${_money(o.unmatched_cost_usd)}")
    else:
        out.append(NO_OTEL)
    if t.unpriced:
        out.append(f"* {t.unpriced} messages on a model without a price: left out of the computed cost")
    sections = (("Sessions", report.sessions, "project"), ("Subagents (by type)", report.subagents, "agents"),
                ("Skills", report.skills, "sessions"), ("Workflow runs", report.workflows, "agents"),
                ("Models", report.models, "sessions"))
    for title, groups, members in sections:
        out.append("")
        out.append(title)
        if not groups:
            out.append("  none in the window")
            continue
        headers, rows, aligns = _group_rows(groups, top, with_otel, members)
        aligns[1] = "l" if title == "Sessions" else "r"
        if title == "Sessions":
            for row, (name, totals) in zip(rows, sorted(groups.items(), key=lambda kv: -kv[1].cost)):
                row[0] = name[:8]
                row[1] = ", ".join(sorted(totals.members))[:40]
                if with_otel:
                    row[-2] = _money(report.otel_by_session.get(name, 0.0)) if name in report.otel_by_session else "—"
        out.extend("  " + line for line in _table(headers, rows, aligns))
        if len(groups) > top:
            out.append(f"  … {len(groups) - top} more (--top)")
    if with_otel:
        out.append("")
        out.append("Sessions: OTel $ sums every request of the session.id, side calls absent from the transcript included.")
        o = report.otel
        out.append(f"OTel cache writes: 5 min {cc_usage.human(o.cache_write_5m)}, 1 h {cc_usage.human(o.cache_write_1h)}")
        out.append("")
        out.append("Compactions")
        if not o.compactions:
            out.append("  none in the window")
        for c in o.compactions:
            when = datetime.fromtimestamp(c.t).strftime("%Y-%m-%d %H:%M") if c.t else "?"
            pre = cc_usage.human(c.pre_tokens) if c.pre_tokens is not None else "?"
            post = cc_usage.human(c.post_tokens) if c.post_tokens is not None else "?"
            out.append(f"  {when}  {c.session_id[:8]}  {c.trigger or '?'}  {pre} → {post}")
        out.append("")
        out.append("Hooks")
        if not o.hooks:
            out.append("  none in the window")
        else:
            hooks: dict[str, list] = defaultdict(lambda: [0, 0, 0, 0])
            for h in o.hooks:
                key = h.hook_event + (f" ({h.tool_name})" if h.tool_name else "")
                acc = hooks[key]
                acc[0] += 1
                acc[1] += h.total_duration_ms or 0
                acc[2] += h.additional_context_chars or 0
                acc[3] += h.num_blocking or 0
            rows = [[k, str(v[0]), f"{v[1] / 1000:.1f}", cc_usage.human(v[2]), str(v[3])]
                    for k, v in sorted(hooks.items(), key=lambda kv: -kv[1][1])]
            out.extend("  " + line for line in _table(
                ["event", "runs", "total s", "context chars", "blocking"], rows, ["l", "r", "r", "r", "r"]))
        if o.other_sessions:
            out.append(f"\n{o.other_sessions} OTel sessions belong to other projects: left out.")
    warnings = report.warnings + (report.otel.warnings if report.otel else ())
    if warnings:
        out.append("")
        out.append(f"Warnings ({len(warnings)})")
        out.extend(f"  {w}" for w in warnings[:20])
        if len(warnings) > 20:
            out.append(f"  … {len(warnings) - 20} more")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--project", help="substring of the ~/.claude/projects folder "
                                      "(default: this repository's folder name)")
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS, help=f"days in the window (default: {DEFAULT_DAYS})")
    ap.add_argument("--until", type=date.fromisoformat, default=date.today(),
                    help="last day of the window, YYYY-MM-DD (default: today)")
    ap.add_argument("--top", type=int, default=DEFAULT_TOP, help=f"rows per section (default: {DEFAULT_TOP})")
    ap.add_argument("--otel-dir", type=Path, default=OTEL_DIR, help="folder of the otel-sink journal")
    ap.add_argument("--no-fetch", action="store_true", help="do not refresh the LiteLLM prices")
    a = ap.parse_args()
    needle = a.project if a.project is not None else default_needle(Path.cwd())
    dirs = project_dirs(PROJECTS_DIR, needle)
    if not dirs:
        print(f"token-report: no folder of {PROJECTS_DIR} contains {needle!r}", file=sys.stderr)
        sys.exit(1)
    start, end = window(a.days, a.until)
    table = cc_usage.build_rate_table(cc_usage.load_prices(allow_fetch=not a.no_fetch))
    read = read_transcripts(dirs, start, end)
    files = journal_files(a.otel_dir, start.date(), a.until)
    journal = read_journal(files, start.timestamp(), end.timestamp()) if files else None
    report = build_report(read, table, journal, [d.name for d in dirs], start, end)
    print(render_report(report, a.top))


if __name__ == "__main__":
    main()
