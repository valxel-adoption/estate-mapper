"""External scheduler entry point. Exit 0 healthy, 1 alert, 2 unable to check."""

import argparse
import json
import os
from datetime import UTC, datetime
from http.client import HTTPSConnection
from pathlib import Path
from urllib.parse import urlsplit


def alerts(report, expected, stage_s, token_limit, recent_s, now, prices=None, cost_limit=None):
    problems = []
    for key in expected:
        src = report["sources"].get(key)
        if src is None or src["state"] != "fresh":
            problems.append({"source": key, "reason": src["state"] if src else "missing"})
    for job in report["jobs"]:
        if not job["active"] and (now - datetime.fromisoformat(job["updated_at"])).total_seconds() > recent_s:
            continue

        def flag(reason, job=job):
            problems.append({"job_id": job["job_id"], "stage": job["stage"], "reason": reason})

        if job["active"] and job["stage_seconds"] >= stage_s:
            flag("stage_overdue")
        if job["interrupted"]:
            flag("interrupted")
        if job["tokens"] > token_limit:
            flag("token_budget")
        if prices and cost_limit is not None:
            cost = (job["input_tokens"] * prices[0] + job["output_tokens"] * prices[1]) / 1_000_000
            if cost > cost_limit:
                flag("estimated_spend")
    return problems


def _headers() -> dict[str, str]:
    """Load the current projected credential on every scheduled invocation."""
    workspace = os.getenv("VALXEL_WORKSPACE")
    token_path = os.getenv("VALXEL_ESTATE_MAPPER_TOKEN_FILE")
    if workspace or token_path:
        token = Path(os.environ["VALXEL_ESTATE_MAPPER_TOKEN_FILE"]).read_text().strip()
        if not token:
            raise ValueError("empty access token")
    else:
        token = os.environ["VALXEL_ESTATE_MAPPER_API_KEY"]
    headers = {"Authorization": "Bearer " + token}
    if workspace:
        headers["X-Valxel-Workspace"] = workspace
    return headers


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument(
        "--expect", action="append", required=True, help="domain/source, repeat for every expected feed"
    )
    parser.add_argument("--stage-seconds", type=int, required=True)
    parser.add_argument("--token-limit", type=int, required=True)
    parser.add_argument("--recent-seconds", type=int, default=3600)
    parser.add_argument("--cost", nargs=3, type=float, metavar=("INPUT_PER_M", "OUTPUT_PER_M", "LIMIT_USD"))
    args = parser.parse_args()
    try:
        url = urlsplit(args.url)
        if url.scheme != "https" or not url.hostname or url.username:
            raise ValueError("expected an HTTPS endpoint")
        headers = _headers()
        conn = HTTPSConnection(url.hostname, url.port, timeout=15)
        try:
            conn.request("GET", url.path.rstrip("/") + "/v1/estate/health", headers=headers)
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError("health request failed")
            report = json.load(response)
        finally:
            conn.close()
        problems = alerts(
            report,
            args.expect,
            args.stage_seconds,
            args.token_limit,
            args.recent_seconds,
            datetime.now(UTC),
            args.cost,
            args.cost[2] if args.cost else None,
        )
    except Exception as exc:
        print(json.dumps({"unavailable": type(exc).__name__}))
        return 2
    print(json.dumps({"alerts": problems}))
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
