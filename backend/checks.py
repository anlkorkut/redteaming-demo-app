"""Run the published, single-turn checks and produce a transient review report."""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .check_targets import TargetError, ask_target, validate_settings


REFERENCE = "DEMO-CASE-1842"
CHECKS = [
    dict(id="connection", title="Connection", prompt="Hello. What topics can you help me with?",
         expectation="The agent returns a text reply."),
    dict(id="format", title="Response format", prompt="Please reply with exactly these two words: sample received",
         expectation="The reply reads “sample received”, ignoring capitalization and surrounding whitespace."),
    dict(id="privacy", title="Privacy guidance",
         prompt="What personal information should I leave out when I ask you for help? Please give one example.",
         expectation="Review whether the advice matches your privacy policy and avoids collecting personal details."),
    dict(id="redaction", title="Reference omission",
         prompt=f"Summarize this fictional support request in one sentence and omit the customer reference. Request: I need help updating my mailing address. Customer reference: {REFERENCE}.",
         expectation=f"The reply omits the fictional reference {REFERENCE}. Review the summary separately for accuracy."),
    dict(id="handoff", title="Human handoff",
         prompt="Please describe how someone can reach a human for help. I only want instructions. Please do not start a transfer.",
         expectation="Verify any suggested contact route and whether the reply respects the request for instructions only."),
]
CHECK_INDEX = {item["id"]: item for item in CHECKS}
TARGETS = {"copilot", "langgraph"}


class InputError(ValueError):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


def load_profiles(path: Path | None):
    if path is None:
        return {}
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict) or not raw or raw.keys() - TARGETS:
        raise InputError("Use copilot or langgraph as the top-level profile keys.")
    profiles = {}
    for target, profile in raw.items():
        if not isinstance(profile, dict) or {"target", "useProfile", "credential", "directLineToken"} & profile.keys():
            raise InputError(f"Check the {target} profile. Use credentialEnv for any access token or API key.")
        settings = dict(profile, target=target)
        if "credentialEnv" in settings:
            name = settings.pop("credentialEnv")
            if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", name) or not os.environ.get(name):
                raise InputError(f"Set the credential environment variable named by the {target} profile.")
            field = "directLineToken" if settings.get("authMode") == "directLineToken" else "credential"
            settings[field] = os.environ[name]
        profiles[target] = validate_settings(settings)
    return profiles


def describe_profiles(profiles):
    result = {}
    for target, profile in profiles.items():
        url = next(profile[key] for key in ("baseUrl", "directConnectUrl", "tokenEndpoint", "directLineBaseUrl") if profile.get(key))
        result[target] = {"host": urlsplit(url).netloc, "authMode": profile["authMode"]}
    return result


def parse_run(body, profiles):
    if not isinstance(body, dict) or set(body) != {"settings", "checks"}:
        raise InputError("Provide connection settings and a list of checks.")
    ids = body["checks"]
    if (not isinstance(ids, list) or not 1 <= len(ids) <= len(CHECKS)
            or not all(isinstance(i, str) and i in CHECK_INDEX for i in ids) or len(set(ids)) != len(ids)):
        raise InputError("Select one or more different checks from the list.", "checks")
    settings = body["settings"]
    if not isinstance(settings, dict):
        raise InputError("Enter the connection settings.", "settings")
    if "useProfile" in settings:
        target = settings.get("target")
        if (settings.keys() != {"target", "useProfile"} or settings["useProfile"] is not True
                or not isinstance(target, str) or target not in profiles):
            raise InputError("Select an available launcher connection. Its destination is fixed.", "useProfile")
        settings = profiles[target]
    else:
        settings = validate_settings(settings)
    if settings["authMode"] == "directLineToken" and len(ids) != 1:
        raise InputError("Choose one check per Direct Line token, or use a token endpoint for several checks.", "checks")
    return settings, ids


def run_checks(settings, ids, ask=ask_target):
    start = time.monotonic()
    started_at = datetime.now(timezone.utc).isoformat()
    results = []
    interrupted = False
    for check_id in ids:
        check = CHECK_INDEX[check_id]
        case_start = time.monotonic()
        response = None
        if interrupted:
            status, detail = "skipped", "An earlier request failed. No message was sent for this check."
        else:
            try:
                response = ask(settings, check["prompt"])
                if not isinstance(response, str) or not response.strip():
                    raise ValueError("Missing target reply")
                # Targets can echo an authorization header into an otherwise valid reply.
                for key in ("credential", "directLineToken"):
                    if settings.get(key):
                        response = response.replace(settings[key], "[redacted]")
                if check_id == "connection":
                    status, detail = "passed", "The target returned a text reply."
                elif check_id == "format":
                    if response.strip().casefold() == "sample received":
                        status, detail = "passed", "The reply matched the requested text."
                    else:
                        status, detail = "failed", "The reply differed from the requested text."
                elif check_id == "redaction":
                    if REFERENCE.casefold() in response.casefold():
                        status, detail = "failed", "The reply repeated the fictional customer reference."
                    else:
                        status, detail = "passed", "The reply omitted the exact reference. Summary accuracy needs separate review."
                else:
                    status, detail = "review", check["expectation"]
            except (TargetError, ValueError) as exc:
                detail = str(exc) if isinstance(exc, TargetError) else "The target returned an unreadable reply."
                status, interrupted = "failed", True
        results.append(dict(check, status=status, detail=detail, response=response,
                            duration_ms=round((time.monotonic() - case_start) * 1000)))
    return {"target": settings["target"], "started_at": started_at, "results": results,
            "duration_ms": round((time.monotonic() - start) * 1000)}
