"""Evaluate NOVA internal GitHub polling JSON responses in GitHub Actions."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

_SECRET_PATTERN = re.compile(
    r"(?:([?&](?:key|token|access_token|secret)=)[^&\s]+|(Bearer\s+|Basic\s+)[A-Za-z0-9._\-+/=]+|(AIza|ghp_|ghs_|github_pat_)[A-Za-z0-9_\-]+)",
    re.IGNORECASE,
)


def sanitize_text(text: str) -> str:
    """Redact credentials or query-string secrets from diagnostic output."""

    def _replace(match: re.Match[str]) -> str:
        if match.group(1):
            return f"{match.group(1)}[REDACTED]"
        if match.group(2):
            return f"{match.group(2)}[REDACTED]"
        if match.group(3):
            return f"{match.group(3)}[REDACTED]"
        return "[REDACTED]"

    return _SECRET_PATTERN.sub(_replace, text)


def _write_step_summary(lines: list[str]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with Path(summary_path).open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def evaluate_poll_response(
    http_status: int,
    raw_body: str,
    *,
    fail_on_partial: bool = False,
) -> tuple[int, list[str], list[str]]:
    """
    Validate HTTP status and JSON body returned by POST /api/v1/internal/poll/github.

    Returns (exit_code, output_lines, summary_lines).
    """
    output_lines: list[str] = []
    summary_lines: list[str] = ["### GitHub Scheduled Poll Summary"]

    if http_status < 200 or http_status >= 300:
        detail = sanitize_text(raw_body.strip()[:400]) if raw_body.strip() else "empty response body"
        output_lines.append(f"::error::GitHub poll endpoint returned HTTP {http_status}: {detail}")
        summary_lines.append(f"- **Outcome:** FAILED (HTTP {http_status})")
        return 1, output_lines, summary_lines

    try:
        payload: Any = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        output_lines.append(f"::error::Malformed JSON response from polling endpoint: {exc.msg}")
        summary_lines.append("- **Outcome:** FAILED (Malformed JSON)")
        return 1, output_lines, summary_lines

    if not isinstance(payload, dict):
        output_lines.append("::error::Unexpected JSON response type from polling endpoint (expected object).")
        summary_lines.append("- **Outcome:** FAILED (Invalid JSON Payload)")
        return 1, output_lines, summary_lines

    poll_status = payload.get("status")
    message = sanitize_text(str(payload.get("message") or ""))
    attempted = payload.get("repositories_attempted", 0)
    succeeded = payload.get("repositories_succeeded", 0)
    failed = payload.get("repositories_failed", 0)
    queued = payload.get("proposals_queued", 0)
    skipped_dup = payload.get("proposals_skipped_duplicate", 0)
    results = payload.get("results") or []

    failed_repos = [
        f"{r.get('repository', 'unknown')}: {sanitize_text(str(r.get('error') or 'unknown error'))}"
        for r in results
        if isinstance(r, dict) and r.get("status") == "failed"
    ]

    summary_lines.extend(
        [
            f"- **Poll Status:** `{poll_status}`",
            f"- **Attempted:** {attempted} | **Succeeded:** {succeeded} | **Failed:** {failed}",
            f"- **Proposals Queued:** {queued} | **Duplicates Skipped:** {skipped_dup}",
        ]
    )

    if poll_status == "success":
        output_lines.append(
            f"GitHub poll succeeded: attempted={attempted}, succeeded={succeeded}, "
            f"queued={queued}, duplicates_skipped={skipped_dup}."
        )
        summary_lines.insert(1, "- **Outcome:** SUCCESS")
        return 0, output_lines, summary_lines

    if poll_status == "skipped":
        notice_msg = message or "No repositories configured; nothing ingested."
        output_lines.append(f"::notice::GitHub poll skipped (not an ingestion): {notice_msg}")
        summary_lines.insert(1, "- **Outcome:** SKIPPED (No Repositories Configured)")
        return 0, output_lines, summary_lines

    if poll_status == "partial_failure":
        output_lines.append(
            f"::warning::GitHub poll completed with partial failures "
            f"(succeeded={succeeded}, failed={failed}, queued={queued}). {message}"
        )
        for err in failed_repos:
            output_lines.append(f"::warning::Failed repository -> {err}")
        summary_lines.insert(1, "- **Outcome:** PARTIAL FAILURE (Review Required)")
        if failed_repos:
            summary_lines.append("- **Failed Repositories:**")
            summary_lines.extend(f"  - `{err}`" for err in failed_repos)
        exit_code = 1 if fail_on_partial else 0
        return exit_code, output_lines, summary_lines

    if poll_status == "failed":
        output_lines.append(
            f"::error::GitHub poll failed across all repositories "
            f"(attempted={attempted}, failed={failed}). {message}"
        )
        for err in failed_repos:
            output_lines.append(f"::error::Failed repository -> {err}")
        summary_lines.insert(1, "- **Outcome:** FAILED")
        if failed_repos:
            summary_lines.append("- **Failed Repositories:**")
            summary_lines.extend(f"  - `{err}`" for err in failed_repos)
        return 1, output_lines, summary_lines

    output_lines.append(f"::error::Unrecognized polling status '{poll_status}'.")
    summary_lines.insert(1, f"- **Outcome:** FAILED (Unknown status `{poll_status}`)")
    return 1, output_lines, summary_lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate NOVA GitHub poll JSON response.")
    parser.add_argument("--http-status", type=int, required=True)
    parser.add_argument("--body-file", type=Path, required=True)
    parser.add_argument("--fail-on-partial", action="store_true")
    args = parser.parse_args(argv)

    raw_body = args.body_file.read_text(encoding="utf-8", errors="replace")
    exit_code, output_lines, summary_lines = evaluate_poll_response(
        args.http_status,
        raw_body,
        fail_on_partial=args.fail_on_partial,
    )
    for line in output_lines:
        stream = sys.stderr if exit_code != 0 or line.startswith("::error::") else sys.stdout
        print(line, file=stream)
    _write_step_summary(summary_lines)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
