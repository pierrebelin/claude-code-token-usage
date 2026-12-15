from __future__ import annotations

import unittest
from pathlib import Path

from tests.collectors import otel_sink


DEBUG = Path(__file__).parent / "fixtures" / "otel-check"
PORT = 4318


class OtelCheckVerdictTests(unittest.TestCase):
    # debug file → status the check reports
    VERDICTS = (("local-json.log", "local"),
                ("managed-logs-only.log", "overridden"),
                ("local-protobuf.log", "protobuf"),
                ("telemetry-off.log", "unseen"))

    def verdict(self, name: str):
        with (DEBUG / name).open(encoding="utf-8") as handle:
            return otel_sink.check_verdict(handle, PORT)

    def test_each_debug_file_gets_the_status_its_exporters_call_for(self):
        for name, status in self.VERDICTS:
            with self.subTest(debug=name):
                self.assertEqual(self.verdict(name).status, status)

    def test_the_metric_reader_and_the_log_exporter_are_both_reported(self):
        getters = [e.getter for e in self.verdict("local-json.log").exporters]

        self.assertEqual(getters, ["getOtlpReaders", "getOtlpLogExporters"])

    def test_an_overridden_endpoint_is_reported_as_the_debug_file_names_it(self):
        exporter, = self.verdict("managed-logs-only.log").exporters

        self.assertEqual((exporter.endpoint, exporter.protocol),
                         ("https://otel.example.invalid", "http/protobuf"))

    def test_a_local_host_on_another_port_is_not_this_receiver(self):
        self.assertFalse(otel_sink.is_local_endpoint("http://127.0.0.1:4319", PORT))


class OtelCheckEnvironmentTests(unittest.TestCase):
    SHELL = {"PATH": "/usr/bin", "OTEL_LOG_TOOL_DETAILS": "1", "OTEL_LOG_USER_PROMPTS": "1",
             "OTEL_LOG_RAW_API_BODIES": "1", "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "https://elsewhere.invalid",
             "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"}

    def setUp(self):
        self.env = otel_sink.check_environment(dict(self.SHELL), PORT)

    def test_no_content_option_reaches_the_check_run(self):
        self.assertFalse(set(otel_sink.CONTENT_VARIABLES) & set(self.env))

    def test_the_check_run_aims_every_signal_at_the_local_receiver_in_json(self):
        self.assertEqual((self.env["OTEL_EXPORTER_OTLP_ENDPOINT"], self.env["OTEL_EXPORTER_OTLP_PROTOCOL"],
                          "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT" in self.env),
                         ("http://127.0.0.1:4318", "http/json", False))


class OtlpRecordTests(unittest.TestCase):
    LOGS = {"resourceLogs": [{
        "resource": {"attributes": [{"key": "session.id", "value": {"stringValue": "s1"}}]},
        "scopeLogs": [{"logRecords": [{
            "timeUnixNano": "1797238800000000000",
            "body": {"stringValue": "claude_code.api_request"},
            "attributes": [{"key": "event.name", "value": {"stringValue": "api_request"}},
                           {"key": "input_tokens", "value": {"intValue": "1234"}},
                           {"key": "cost_usd", "value": {"doubleValue": 0.5}}]}]}]}]}

    def test_a_log_record_merges_resource_and_own_attributes_with_decoded_values(self):
        record, = otel_sink.records("/v1/logs", self.LOGS)

        self.assertEqual((record["name"], record["t"], record["attrs"]["session.id"],
                          record["attrs"]["input_tokens"], record["attrs"]["cost_usd"]),
                         ("claude_code.api_request", 1797238800.0, "s1", 1234, 0.5))


if __name__ == "__main__":
    unittest.main()
