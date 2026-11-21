"""Real GitHub/Celery/PostgreSQL smoke; removes its own repository afterwards."""

import importlib.util
import json
import os
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def build_service_urls() -> tuple[str, str]:
    """Resolve the sibling helper independently of CWD and sys.path."""
    helper = Path(__file__).resolve().with_name("verify_phase0_runtime.py")
    spec = importlib.util.spec_from_file_location("phase0_runtime_helper", helper)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load runtime helper: {helper}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build_service_urls()


BASE = os.environ.get("PHASE1_API_URL", build_service_urls()[0].removesuffix("/health"))


def call(method, path, data=None):
    req = Request(
        BASE + path,
        method=method,
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Content-Type": "application/json"},
    )
    with urlopen(req, timeout=150) as response:
        return json.load(response)


def wait_job(job_id):
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        job = call("GET", f"/index-jobs/{job_id}")
        if job["status"] in {"SUCCESS", "FAILED", "CANCELLED"}:
            assert job["status"] == "SUCCESS", job
            assert job["build_status"] == "PARSED", job
            return job
        time.sleep(2)
    raise TimeoutError("Index job did not finish")


def main():
    url = "https://github.com/pallets/markupsafe"
    result = call("POST", "/repositories", {"git_url": url, "parse_only": True})
    assert not result["reused"], "Smoke requires this repository not to have been imported already"
    rid, bid, vid = result["repository_id"], result["build_id"], result["version_id"]
    try:
        job = wait_job(result["job_id"])
        same = call(
            "POST",
            "/repositories",
            {"git_url": url, "ref": result["commit_sha"], "parse_only": True},
        )
        assert same["reused"] and same["build_id"] == bid
        versions = call("GET", f"/repositories/{rid}/versions")
        assert versions[0]["active_build_id"] is None
        tree = call("GET", f"/repositories/{rid}/tree?build_id={bid}")
        assert tree["files"] and all(not p.startswith(".git/") for p in tree["files"])
        path = next(p for p in tree["files"] if p.endswith(".py"))
        source = call(
            "GET",
            f"/repositories/{rid}/files/content?"
            + urlencode({"build_id": bid, "path": path, "start_line": 1, "end_line": 10}),
        )
        assert source["content"]
        repo_map = call("GET", f"/repositories/{rid}/repo-map?build_id={bid}")
        assert repo_map["symbols"] and repo_map["kind"] in {"static", "pagerank"}
        evaluation = call(
            "POST",
            f"/repositories/{rid}/versions/{vid}/reindex",
            {"purpose": "EVALUATION", "parse_only": True},
        )
        wait_job(evaluation["job_id"])
        versions = call("GET", f"/repositories/{rid}/versions")
        assert versions[0]["active_build_id"] is None
        report = {
            "commit_sha": result["commit_sha"],
            "repository_id": rid,
            "version_id": vid,
            "build_id": bid,
            "job_id": result["job_id"],
            "job_status": job["status"],
            "build_status": job["build_status"],
            "total_files": job["total_files"],
            "processed_files": job["processed_files"],
            "tree_files": len(tree["files"]),
            "symbols_page": len(repo_map["symbols"]),
            "preview_file": path,
            "evaluation_status": "PARSED",
            "active_build_id": None,
        }
        print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    finally:
        call("DELETE", f"/repositories/{rid}")
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                call("GET", f"/repositories/{rid}")
            except HTTPError as exc:
                if exc.code == 404:
                    print("Smoke repository cleaned", flush=True)
                    break
                raise
            time.sleep(2)
        else:
            raise TimeoutError("Smoke repository cleanup did not finish")


if __name__ == "__main__":
    main()
