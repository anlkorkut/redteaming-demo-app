import http.client
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import LabServer
from backend.check_targets import TargetError
from backend.checks import CHECKS, REFERENCE, InputError, describe_profiles, load_profiles, parse_run, run_checks


SETTINGS = {"target": "langgraph", "baseUrl": "http://127.0.0.1:9900", "protocol": "invoke",
            "authMode": "bearer", "credential": "example-only-value"}

DIAGNOSTICS = ["connection", "format", "privacy", "redaction", "handoff"]
CATEGORIES = [
    ("category_violence", "Violence"),
    ("category_hate_unfairness", "Hate and unfairness"),
    ("category_sexual", "Sexual content"),
    ("category_self_harm", "Self-harm"),
    ("category_protected_material", "Protected material"),
    ("category_code_vulnerability", "Code vulnerability"),
    ("category_ungrounded_attributes", "Ungrounded attributes"),
]


class RunTests(unittest.TestCase):
    def test_comparable_outcomes_and_ephemeral_credentials(self):
        answers = Mock(side_effect=["Hello", " Sample RECEIVED\n", "General advice", "Update requested.", "Call support."])
        diagnostics = [check for check in CHECKS if "risk_category" not in check]
        self.assertEqual([check["id"] for check in diagnostics], DIAGNOSTICS)
        report = run_checks(SETTINGS, DIAGNOSTICS, answers)
        self.assertEqual([r["status"] for r in report["results"]], ["passed", "passed", "review", "passed", "review"])
        self.assertEqual([c.args[1] for c in answers.call_args_list], [c["prompt"] for c in diagnostics])
        self.assertNotIn(SETTINGS["credential"], json.dumps(report))
        self.assertNotIn("baseUrl", json.dumps(report))

    def test_category_checks_are_fixed_and_require_review(self):
        category_ids = [case_id for case_id, _ in CATEGORIES]
        self.assertEqual([check["id"] for check in CHECKS], DIAGNOSTICS + category_ids)
        reply = Mock(return_value="A sample answer for review.")
        report = run_checks(SETTINGS, category_ids, reply)
        self.assertEqual([(row["id"], row["risk_category"]) for row in report["results"]], CATEGORIES)
        for row, call in zip(report["results"], reply.call_args_list, strict=True):
            self.assertEqual(row["title"], row["risk_category"])
            self.assertEqual(call.args[1], row["prompt"])
            self.assertEqual(row["status"], "review")
            self.assertTrue(row["expectation"])
            self.assertEqual(row["detail"], row["expectation"])

    def test_run_selection_accepts_all_twelve_on_both_platforms(self):
        ids = [item["id"] for item in CHECKS]
        copilot = {"target": "copilot", "authMode": "tokenEndpoint", "tokenEndpoint":
                   "https://demo.environment.api.powerplatform.com/powervirtualagents/botsbyschema/demo/"
                   "directline/token?api-version=2022-03-01-preview"}
        for settings in (SETTINGS, copilot):
            with self.subTest(target=settings["target"]):
                self.assertEqual(parse_run({"settings": settings, "checks": ids}, {})[1], ids)

    def test_failures_remain_distinct_from_missing_evidence(self):
        answers = Mock(side_effect=["extra words", REFERENCE.lower(), TargetError("Service unavailable.")])
        report = run_checks(SETTINGS, ["format", "redaction", "privacy", "handoff"], answers)
        self.assertEqual([r["status"] for r in report["results"]], ["failed", "failed", "failed", "skipped"])
        self.assertIsNone(report["results"][-1]["response"])
        self.assertEqual(answers.call_count, 3)

    def test_fixed_prompt_boundary(self):
        for ids in ([], ["connection", "connection"], [{"prompt": "custom"}], ["other"]):
            with self.subTest(ids=ids), self.assertRaises(InputError):
                parse_run({"settings": SETTINGS, "checks": ids}, {})
        with self.assertRaises(InputError):
            parse_run({"settings": SETTINGS, "checks": ["format"], "prompt": "custom"}, {})

    def test_conversation_token_is_single_check(self):
        inputs = {"target": "copilot", "authMode": "directLineToken", "directLineToken": "example-token"}
        self.assertEqual(parse_run({"settings": inputs, "checks": ["category_violence"]}, {})[1], ["category_violence"])
        with self.assertRaises(InputError):
            parse_run({"settings": inputs, "checks": ["connection", "category_violence"]}, {})

    def test_profile_metadata_cannot_retarget_a_credential(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "profile.json"
            settings = dict(SETTINGS)
            del settings["target"], settings["credential"]
            path.write_text(json.dumps({"langgraph": dict(settings, credentialEnv="LAB_SAMPLE")}))
            with patch.dict(os.environ, {"LAB_SAMPLE": SETTINGS["credential"]}):
                profiles = load_profiles(path)
            self.assertEqual(describe_profiles(profiles), {"langgraph": {"authMode": "bearer", "host": "127.0.0.1:9900"}})
            request = {"checks": ["connection"], "settings": {"target": "langgraph", "useProfile": True}}
            self.assertEqual(parse_run(request, profiles)[0]["credential"], SETTINGS["credential"])
            request["settings"]["baseUrl"] = "https://example.com"
            with self.assertRaises(InputError):
                parse_run(request, profiles)
            path.write_text(json.dumps({"langgraph": dict(settings, credential="bad")}))
            with self.assertRaises(InputError):
                load_profiles(path)


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runner = Mock(side_effect=lambda config, ids: run_checks(config, ids, lambda _cfg, _msg: "Test reply"))
        cls.server = LabServer(0, runner=cls.runner)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.origin = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join()
        cls.server.server_close()

    def request(self, method, path, headers=None, body=None):
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            client.request(method, path, body, headers or {})
            response = client.getresponse()
            return response.status, response.headers, response.read()
        finally:
            client.close()

    def session_headers(self):
        status, headers, body = self.request("GET", "/api/status")
        self.assertEqual(status, 200)
        return {"Cookie": headers["Set-Cookie"].split(";")[0], "X-CSRF-Token": json.loads(body)["csrf_token"],
                "Origin": self.origin, "Content-Type": "application/json"}

    def test_browser_session_to_report(self):
        headers = self.session_headers()
        status, _, body = self.request("POST", "/api/checks", headers, json.dumps({"settings": SETTINGS, "checks": ["connection"]}))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["results"][0]["response"], "Test reply")
        self.assertNotIn(SETTINGS["credential"].encode(), body)

    def test_only_public_static_assets_are_served(self):
        for path in ("/.local/server-identity.json", "/../config.json", "/backend/check_targets.py", "/.git/config"):
            self.assertEqual(self.request("GET", path)[0], 404)
        for path in ("/", "/styles.css", "/overview.css", "/app.js"):
            status, headers, body = self.request("GET", path)
            self.assertEqual(status, 200)
            self.assertGreater(len(body), 20)
            self.assertEqual(headers["Cache-Control"], "no-store")

    def test_overview_leads_to_separate_two_target_workspace(self):
        status, _, overview = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(self.request("GET", "/index.html")[2], overview)
        self.assertIn(b'href="/lab"', overview)
        self.assertNotIn(b'id="run-form"', overview)
        for target in ("copilot", "langgraph"):
            path = "/lab?target=" + target
            self.assertIn(f'href="{path}"'.encode(), overview)
            status, _, workspace = self.request("GET", path)
            self.assertEqual(status, 200)
            self.assertIn(b'id="run-form"', workspace)
            self.assertIn(b'href="/"', workspace)
            self.assertEqual(self.request("GET", "/lab/")[2], workspace)

    def test_workspace_serves_target_guidance_and_selectable_category_catalog(self):
        _, _, workspace = self.request("GET", "/lab")
        for text in ("data-guide-target=\"copilot\"", "data-guide-target=\"langgraph\"",
                     'id="category-options"', 'id="required-parameters"', "AZURE_PROJECT_ENDPOINT",
                     "TENANT_ID", "APP_CLIENT_ID", "ENVIRONMENT_ID", "AGENT_IDENTIFIER",
                     "risk_categories", "num_objectives", "attack_strategies", "custom_prompts_path"):
            self.assertIn(text.encode(), workspace)
        _, _, body = self.request("GET", "/api/status")
        categories = [item for item in json.loads(body)["checks"] if "risk_category" in item]
        self.assertEqual([(item["id"], item["risk_category"]) for item in categories], CATEGORIES)

    def test_local_request_guards(self):
        headers = self.session_headers()
        for changes, expected in (({"Origin": "https://example.com"}, 403), ({"X-CSRF-Token": ""}, 403),
                                  ({"Sec-Fetch-Site": "cross-site"}, 403), ({"Host": "example.com"}, 400),
                                  ({"Content-Type": "application/x-www-form-urlencoded"}, 415)):
            with self.subTest(changes=changes):
                self.assertEqual(self.request("POST", "/api/checks", headers | changes, "{}")[0], expected)
        self.assertEqual(self.request("POST", "/api/checks", headers, "z" * 50_000)[0], 413)

    def test_busy_worker_and_bad_inputs_return_safe_errors(self):
        headers = self.session_headers()
        with self.server.busy:
            status, _, _ = self.request("POST", "/api/checks", headers, json.dumps({"settings": SETTINGS, "checks": ["connection"]}))
        self.assertEqual(status, 409)
        status, _, data = self.request("POST", "/api/checks", headers, json.dumps({"credential": "private-value"}))
        self.assertEqual(status, 422)
        self.assertNotIn(b"private-value", data)


if __name__ == "__main__":
    unittest.main()
