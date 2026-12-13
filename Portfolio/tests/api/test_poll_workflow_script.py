"""
Tests for the GitHub Actions poll response evaluator (.github/scripts/evaluate_poll_response.py)
and .github/workflows/scheduled-polls.yml integration.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_EVALUATOR_PATH = _REPO_ROOT / ".github" / "scripts" / "evaluate_poll_response.py"
_WORKFLOW_PATH = _REPO_ROOT / ".github" / "workflows" / "scheduled-polls.yml"


def _load_evaluator():
    spec = importlib.util.spec_from_file_location("evaluate_poll_response", _EVALUATOR_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_workflow_invokes_json_evaluator_and_handles_curl_failure() -> None:
    workflow_text = _WORKFLOW_PATH.read_text(encoding="utf-8")
    assert ".github/scripts/evaluate_poll_response.py" in workflow_text
    assert 'curl_rc=$?' in workflow_text
    assert "X-Internal-Secret: $INTERNAL_POLL_SECRET" in workflow_text
    assert "echo \"$INTERNAL_POLL_SECRET\"" not in workflow_text


def test_evaluator_fails_on_status_failed() -> None:
    mod = _load_evaluator()
    body = json.dumps(
        {
            "status": "failed",
            "message": "GitHub poll failed for all 2 repository(ies).",
            "repositories_attempted": 2,
            "repositories_succeeded": 0,
            "repositories_failed": 2,
            "proposals_queued": 0,
            "proposals_skipped_duplicate": 0,
            "results": [
                {"repository": "octocat/a", "status": "failed", "error": "RuntimeError: HTTP 500"},
                {"repository": "octocat/b", "status": "failed", "error": "RuntimeError: HTTP 404"},
            ],
        }
    )
    code, output_lines, summary_lines = mod.evaluate_poll_response(200, body)
    assert code == 1
    assert any(line.startswith("::error::") for line in output_lines)
    assert any("FAILED" in line for line in summary_lines)


def test_evaluator_makes_partial_failure_visible_without_false_full_success() -> None:
    mod = _load_evaluator()
    body = json.dumps(
        {
            "status": "partial_failure",
            "message": "GitHub poll completed with 1 failure(s) out of 2 repository(ies).",
            "repositories_attempted": 2,
            "repositories_succeeded": 1,
            "repositories_failed": 1,
            "proposals_queued": 1,
            "proposals_skipped_duplicate": 0,
            "results": [
                {"repository": "octocat/good", "status": "queued", "proposal_id": "1"},
                {"repository": "octocat/bad", "status": "failed", "error": "RuntimeError: GitHub API error: 404"},
            ],
        }
    )
    code, output_lines, summary_lines = mod.evaluate_poll_response(200, body)
    assert code == 0
    assert any(line.startswith("::warning::") for line in output_lines)
    assert any("PARTIAL FAILURE" in line for line in summary_lines)
    assert not any("Outcome:** SUCCESS" in line for line in summary_lines)


def test_evaluator_handles_skipped_without_marking_successful_ingestion() -> None:
    mod = _load_evaluator()
    body = json.dumps(
        {
            "status": "skipped",
            "message": "No GitHub repositories configured for polling.",
            "repositories_attempted": 0,
            "repositories_succeeded": 0,
            "repositories_failed": 0,
            "proposals_queued": 0,
            "proposals_skipped_duplicate": 0,
            "results": [],
        }
    )
    code, output_lines, summary_lines = mod.evaluate_poll_response(200, body)
    assert code == 0
    assert any("not an ingestion" in line for line in output_lines)
    assert any("SKIPPED" in line for line in summary_lines)
    assert not any("Outcome:** SUCCESS" in line for line in summary_lines)


@pytest.mark.parametrize(
    "http_status,raw_body",
    [
        (200, "{not-valid-json"),
        (200, "[]"),
        (200, json.dumps({"message": "missing status"})),
        (503, json.dumps({"detail": "Database unavailable"})),
    ],
)
def test_evaluator_fails_on_malformed_json_or_http_error(http_status: int, raw_body: str) -> None:
    mod = _load_evaluator()
    code, output_lines, _ = mod.evaluate_poll_response(http_status, raw_body)
    assert code == 1
    assert any(line.startswith("::error::") for line in output_lines)


def test_evaluator_redacts_secrets_in_error_output() -> None:
    mod = _load_evaluator()
    body = json.dumps(
        {
            "status": "failed",
            "message": "Failed calling https://api.example.com?key=AIzaFakeSecretKey999",
            "repositories_attempted": 1,
            "repositories_succeeded": 0,
            "repositories_failed": 1,
            "proposals_queued": 0,
            "results": [
                {
                    "repository": "octocat/a",
                    "status": "failed",
                    "error": "Bearer ghp_SecretTokenValue123",
                }
            ],
        }
    )
    code, output_lines, summary_lines = mod.evaluate_poll_response(200, body)
    assert code == 1
    combined = "\n".join(output_lines + summary_lines)
    assert "AIzaFakeSecretKey999" not in combined
    assert "ghp_SecretTokenValue123" not in combined
    assert "[REDACTED]" in combined
