#!/usr/bin/env python3
"""Local OTLP receiver for Claude Code's telemetry, written as JSONL (maintainer tool).

Usage:
    python3 otel-sink.py [--port 4318] [--out ~/.claude/otel]
    python3 otel-sink.py --check [--port 4318]

Claude Code exports its telemetry over OTLP only (or to the console, over the TUI): this is the
receiver, stdlib only, listening on 127.0.0.1. It takes `http/json` only (protobuf would need a
dependency), so the sessions measured set `OTEL_EXPORTER_OTLP_PROTOCOL=http/json`. One line per
record, appended to `<out>/<YYYY-MM-DD>.jsonl`:

    {"signal": "log",    "t": <epoch s>, "name": "claude_code.api_request", "attrs": {...}}
    {"signal": "metric", "t": ..., "name": "claude_code.token.usage", "value": 1234, "attrs": {...}}
    {"signal": "span",   "t": ..., "end": ..., "name": "claude_code.tool", "trace": "...",
                         "span": "...", "parent": "...", "attrs": {...}}

`attrs` merges the resource attributes under the record's own, values decoded (an OTLP
`intValue` is a JSON string). Nothing leaves the machine: the records carry `user.email`, and
with `OTEL_LOG_TOOL_DETAILS=1` the Bash commands and file paths — never point Claude Code at a
remote collector with these settings.

`--check` runs `claude -p "Say ok." --model haiku --debug-file <tmp>` with the telemetry aimed
at this receiver, then reads the `[3P telemetry]` lines of the debug file: it says whether the
endpoint Claude Code kept is the local one, or whether managed settings overrode it. It never
sets `OTEL_LOG_TOOL_DETAILS`, `OTEL_LOG_USER_PROMPTS` or `OTEL_LOG_RAW_API_BODIES`, and strips
them from the environment it passes on: when the endpoint is overridden, whatever the check
exports goes to the organization's collector, and it must carry no content.

Tested with hand-made OTLP/JSON payloads (curl) only: the exact attributes of Claude Code's
events are still to be confirmed on a machine whose telemetry no managed setting rewrites.
"""
from __future__ import annotations

import argparse
import datetime
import gzip
import http.server
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from urllib.parse import urlparse

LOCK = threading.Lock()
OUT = ""

CHECK_PROMPT = "Say ok."
CHECK_MODEL = "haiku"
CHECK_TIMEOUT_SECONDS = 180
TELEMETRY_MARK = "[3P telemetry]"
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
# Each of these would put prompts, tool inputs or API bodies in the exported events.
CONTENT_VARIABLES = ("OTEL_LOG_TOOL_DETAILS", "OTEL_LOG_USER_PROMPTS", "OTEL_LOG_RAW_API_BODIES")
# Claude Code 2.1.347 writes, for metrics then logs (and traces when enabled):
#   [3P telemetry] getOtlpReaders: types=["otlp"], interval=60000, protocol=http/json, endpoint=http://127.0.0.1:4318
#   [3P telemetry] getOtlpLogExporters: types=["otlp"], protocol=http/json, endpoint=http://127.0.0.1:4318
_EXPORTER_RE = re.compile(r"\b(getOtlp\w+):(.*)")
_SETTING_RE = r"\b{}\s*[=:]\s*[\"']?([^\s\"',;)]+)"
JSON_PROTOCOL = "http/json"


def value(v):
    """Decodes an OTLP AnyValue."""
    if not isinstance(v, dict):
        return v
    if "stringValue" in v:
        return v["stringValue"]
    if "intValue" in v:
        try:
            return int(v["intValue"])
        except (TypeError, ValueError):
            return v["intValue"]
    if "doubleValue" in v:
        return v["doubleValue"]
    if "boolValue" in v:
        return v["boolValue"]
    if "arrayValue" in v:
        return [value(x) for x in v["arrayValue"].get("values") or []]
    if "kvlistValue" in v:
        return attrs(v["kvlistValue"].get("values"))
    return None


def attrs(items):
    return {a.get("key"): value(a.get("value")) for a in items or [] if isinstance(a, dict)}


def seconds(nanos):
    try:
        return int(nanos) / 1e9
    except (TypeError, ValueError):
        return None


def records(path, body):
    """Flat records of one OTLP/JSON export request."""
    if path.endswith("/v1/logs"):
        for rl in body.get("resourceLogs") or []:
            res = attrs((rl.get("resource") or {}).get("attributes"))
            for sl in rl.get("scopeLogs") or []:
                for r in sl.get("logRecords") or []:
                    a = {**res, **attrs(r.get("attributes"))}
                    name = a.get("event.name") or value(r.get("body"))
                    if isinstance(name, str) and not name.startswith("claude_code."):
                        name = f"claude_code.{name}"
                    yield {"signal": "log", "t": seconds(r.get("timeUnixNano") or r.get("observedTimeUnixNano")), "name": name, "attrs": a}
    elif path.endswith("/v1/metrics"):
        for rm in body.get("resourceMetrics") or []:
            res = attrs((rm.get("resource") or {}).get("attributes"))
            for sm in rm.get("scopeMetrics") or []:
                for m in sm.get("metrics") or []:
                    data = m.get("sum") or m.get("gauge") or {}
                    for p in data.get("dataPoints") or []:
                        v = p.get("asDouble", p.get("asInt"))
                        yield {"signal": "metric", "t": seconds(p.get("timeUnixNano")), "name": m.get("name"),
                               "value": value({"intValue": v}) if "asInt" in p else v, "attrs": {**res, **attrs(p.get("attributes"))}}
    elif path.endswith("/v1/traces"):
        for rs in body.get("resourceSpans") or []:
            res = attrs((rs.get("resource") or {}).get("attributes"))
            for ss in rs.get("scopeSpans") or []:
                for s in ss.get("spans") or []:
                    yield {"signal": "span", "t": seconds(s.get("startTimeUnixNano")), "end": seconds(s.get("endTimeUnixNano")),
                           "name": s.get("name"), "trace": s.get("traceId"), "span": s.get("spanId"),
                           "parent": s.get("parentSpanId") or None, "attrs": {**res, **attrs(s.get("attributes"))}}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        try:
            body = json.loads(raw)
        except ValueError:
            # A protobuf payload: the session runs without OTEL_EXPORTER_OTLP_PROTOCOL=http/json.
            print("otel-sink: payload is not JSON — set OTEL_EXPORTER_OTLP_PROTOCOL=http/json", file=sys.stderr)
            self.send_response(415)
            self.end_headers()
            return
        lines = [json.dumps(r, ensure_ascii=False) for r in records(self.path, body)]
        if lines:
            target = os.path.join(OUT, f"{datetime.date.today():%Y-%m-%d}.jsonl")
            with LOCK, open(target, "a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


@dataclass(frozen=True)
class Exporter:
    """One exporter Claude Code built, as its debug file names it."""

    getter: str
    endpoint: str
    protocol: str


@dataclass(frozen=True)
class CheckVerdict:
    status: str                  # "local", "protobuf", "overridden" or "unseen"
    exporters: tuple[Exporter, ...]


def exporters_in_debug(lines) -> list[Exporter]:
    """The exporters named on the `[3P telemetry]` lines of a debug file, in order, once each."""
    found: list[Exporter] = []
    for line in lines:
        if TELEMETRY_MARK not in line:
            continue
        match = _EXPORTER_RE.search(line)
        if not match:
            continue
        endpoint = re.search(_SETTING_RE.format("endpoint"), match.group(2))
        protocol = re.search(_SETTING_RE.format("protocol"), match.group(2))
        if endpoint:
            exporter = Exporter(match.group(1), endpoint.group(1), protocol.group(1) if protocol else "")
            if exporter not in found:
                found.append(exporter)
    return found


def is_local_endpoint(endpoint: str, port: int) -> bool:
    try:
        url = urlparse(endpoint)
        return url.hostname in LOCAL_HOSTS and url.port == port
    except ValueError:
        return False


def check_verdict(lines, port: int) -> CheckVerdict:
    """Overridden as soon as one exporter points elsewhere; protobuf when local but unreadable here."""
    exporters = tuple(exporters_in_debug(lines))
    if not exporters:
        return CheckVerdict("unseen", exporters)
    if not all(is_local_endpoint(e.endpoint, port) for e in exporters):
        return CheckVerdict("overridden", exporters)
    if any(e.protocol and e.protocol != JSON_PROTOCOL for e in exporters):
        return CheckVerdict("protobuf", exporters)
    return CheckVerdict("local", exporters)


def check_environment(base: dict, port: int) -> dict:
    """The environment of the check run: telemetry aimed at the local receiver, no content option."""
    env = {k: v for k, v in base.items() if k not in CONTENT_VARIABLES}
    env.update({
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "OTEL_LOGS_EXPORTER": "otlp",
        "OTEL_METRICS_EXPORTER": "otlp",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{port}",
    })
    # A per-signal endpoint left in the shell would win over the one set above.
    for name in ("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
                 "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        env.pop(name, None)
    return env


VERDICT_TEXT = {
    "local": "the telemetry goes to the local receiver",
    "protobuf": ("the endpoint is local but the protocol is not http/json: this receiver "
                 "answers 415 — OTEL_EXPORTER_OTLP_PROTOCOL is fixed elsewhere"),
    "overridden": ("managed settings override the endpoint: the telemetry goes to the "
                   "organization's collector, the local receiver gets nothing — never enable "
                   + ", ".join(CONTENT_VARIABLES) + " on this machine"),
    "unseen": ("no exporter line in the debug file: telemetry off, or a debug format this "
               "check does not know (look for \"" + TELEMETRY_MARK + "\" in the file kept below)"),
}
VERDICT_EXIT = {"local": 0, "overridden": 1, "protobuf": 1, "unseen": 2}


def run_check(port: int) -> int:
    handle, debug_path = tempfile.mkstemp(prefix="otel-check-", suffix=".log")
    os.close(handle)
    command = ["claude", "-p", CHECK_PROMPT, "--model", CHECK_MODEL, "--debug-file", debug_path]
    print(f"otel-check: {' '.join(command[:5])} --debug-file {debug_path}", flush=True)
    try:
        run = subprocess.run(command, env=check_environment(dict(os.environ), port),
                             capture_output=True, text=True, timeout=CHECK_TIMEOUT_SECONDS)
    except FileNotFoundError:
        print("otel-check: `claude` is not on the PATH", file=sys.stderr)
        return 2
    except subprocess.TimeoutExpired:
        print(f"otel-check: claude did not answer within {CHECK_TIMEOUT_SECONDS} s", file=sys.stderr)
        return 2
    if run.returncode != 0:
        print(f"otel-check: claude exited with {run.returncode}: {run.stderr.strip()[:300]}",
              file=sys.stderr)
    with open(debug_path, encoding="utf-8", errors="replace") as fh:
        verdict = check_verdict(fh, port)
    for exporter in verdict.exporters:
        place = "local" if is_local_endpoint(exporter.endpoint, port) else "NOT LOCAL"
        print(f"  {exporter.getter}: {exporter.endpoint} [{exporter.protocol or '?'}]  ({place})")
    print(f"otel-check: {verdict.status} — {VERDICT_TEXT[verdict.status]}")
    if verdict.status == "unseen":
        print(f"otel-check: debug file kept at {debug_path}")
    else:
        os.remove(debug_path)
    return VERDICT_EXIT[verdict.status]


def main():
    global OUT
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=4318)
    ap.add_argument("--out", default=os.path.expanduser("~/.claude/otel"), help="folder of the daily JSONL files")
    ap.add_argument("--check", action="store_true",
                    help="run one short `claude -p` aimed at this port and say where its telemetry really goes")
    a = ap.parse_args()
    if a.check:
        sys.exit(run_check(a.port))
    OUT = a.out
    os.makedirs(OUT, exist_ok=True)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"otel-sink: http://127.0.0.1:{a.port} → {OUT.replace(os.sep, '/')}/<date>.jsonl", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
