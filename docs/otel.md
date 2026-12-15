# Token report, with Claude Code's own telemetry when it is there

`src/token-report.py` reads the transcripts of one project and gives tokens and dollars per
session, subagent type, skill, workflow run and model. That part always works.

When Claude Code also exports its OpenTelemetry events to the local receiver `src/otel-sink.py`,
the report puts Claude Code's own `cost_usd` next to the computed cost (joined on `request_id`),
the 5 min / 1 h cache writes, the compactions and the hooks. Without those events, the report
prints `no OTel data in ~/.claude/otel — transcripts only` and stands on the transcripts.

```bash
python3 src/token-report.py                       # this repository, last 7 days
python3 src/token-report.py --project QuiVoteQuoi --days 30 --until 2026-12-15
```

## Turning the telemetry on

Claude Code exports over OTLP only, never to a file: the receiver is what writes
`~/.claude/otel/<YYYY-MM-DD>.jsonl`. It reads `http/json` only.

```bash
python3 src/otel-sink.py          # leave it running: http://127.0.0.1:4318
```

A repository's `.claude/settings.json` cannot turn the telemetry on: it takes environment
variables, or the `env` block of the user settings `~/.claude/settings.json`.

PowerShell, for the sessions started from this terminal:

```powershell
$env:CLAUDE_CODE_ENABLE_TELEMETRY = "1"
$env:OTEL_LOGS_EXPORTER = "otlp"
$env:OTEL_METRICS_EXPORTER = "otlp"
$env:OTEL_EXPORTER_OTLP_PROTOCOL = "http/json"
$env:OTEL_EXPORTER_OTLP_ENDPOINT = "http://127.0.0.1:4318"
# spans too (beta):
# $env:CLAUDE_CODE_ENHANCED_TELEMETRY_BETA = "1"; $env:OTEL_TRACES_EXPORTER = "otlp"
```

zsh / bash:

```bash
export CLAUDE_CODE_ENABLE_TELEMETRY=1 OTEL_LOGS_EXPORTER=otlp OTEL_METRICS_EXPORTER=otlp \
       OTEL_EXPORTER_OTLP_PROTOCOL=http/json OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318
```

Never set `OTEL_LOG_TOOL_DETAILS`, `OTEL_LOG_USER_PROMPTS` or `OTEL_LOG_RAW_API_BODIES` on a
machine whose telemetry an organization manages: prompts, commands and file paths would go
to its collector. The report needs none of them. Without them, prompts and answers arrive
as `<REDACTED>`, and custom agents and skills are named `custom` / `third-party`.

## Checking where the telemetry really goes

Managed settings pushed by an organization win over these variables: they can send the logs
to the organization's collector in `http/protobuf`, with no metrics at all, and the local
receiver then gets nothing. Check before relying on it:

```bash
python3 src/otel-sink.py --check
```

It runs `claude -p "Say ok." --model haiku --debug-file <tmp>` with the variables above and no
content option (it strips the three from the environment it passes on), then reads the
`[3P telemetry]` lines of the debug file:

| Verdict | Meaning | Exit |
|---|---|---|
| `local` | every exporter points at `127.0.0.1:<port>` in `http/json` | 0 |
| `overridden` | at least one exporter points elsewhere: managed settings win | 1 |
| `protobuf` | local endpoint, but a protocol the receiver cannot read | 1 |
| `unseen` | no exporter line: telemetry off, or a debug format the check does not know (file kept) | 2 |

The same lines, by hand:

```bash
claude -p "Say ok." --model haiku --debug-file /tmp/cc-debug.log
grep -F "[3P telemetry]" /tmp/cc-debug.log    # getOtlpReaders / getOtlpLogExporters ... endpoint=...
```

Then, receiver running, a short session must add lines to `~/.claude/otel/<today>.jsonl`,
among them `claude_code.api_request`.

## What the tests cover

The attribute names (`cost_usd`, `cache_read_tokens`, `cache_creation_5m_tokens`,
`cache_creation_1h_tokens`, `request_id`, `session.id`, hook counters sent as strings) and the
debug lines were read from Claude Code 2.1.347 on a machine without managed settings. The
tests replay hand-made events and debug files built from them: a renamed attribute in a later
release reads as absent, never as zero.
