"""Run the locked Phase 2 benchmark against a real Compose backend."""

import argparse
import ast
import importlib.util
import json
import os
import subprocess
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from shlex import quote
from statistics import mean
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def load_runtime_helper():
    helper = Path(__file__).resolve().with_name("verify_phase0_runtime.py")
    spec = importlib.util.spec_from_file_location("phase0_runtime_helper", helper)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load runtime helper: {helper}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runtime = load_runtime_helper()
DATA = runtime.PROJECT_ROOT / "docs" / "evaluations"
BASE = os.environ.get(
    "PHASE2_API_URL", runtime.build_service_urls()[0].removesuffix("/health")
)
GROUPS = ("G0", "G1", "G2")
TOKENIZER_VERSION = "repolens_identifiers_v2"


def api(method, path, payload=None):
    req = Request(
        BASE + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(req, timeout=210) as result:
            return json.load(result)
    except HTTPError as exc:
        code = json.load(exc).get("error", {}).get("code")
        raise RuntimeError(f"{method} {path}: HTTP {exc.code} {code}") from None


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True)


def definition_lines(body, parts):
    for node in body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name != parts[0]:
                continue
            if len(parts) > 1:
                return definition_lines(node.body, parts[1:])
            return min(
                [node.lineno, *(d.lineno for d in node.decorator_list)]
            ), node.end_lineno
    raise ValueError(f"Definition not found: {'.'.join(parts)}")


def verify_annotations(dataset, source_root):
    questions = dataset["questions"]
    assert Counter(q["repository_id"] for q in questions) == {"typer": 10, "httpx": 10}
    assert len({q["id"] for q in questions}) == len(questions)
    for name, repo in dataset["repositories"].items():
        checkout = source_root / name
        if not (checkout / ".git").exists():
            directory, sha, url = map(
                quote, (str(checkout), repo["commit_sha"], repo["url"])
            )
            raise SystemExit(
                f"Locked source checkout missing: {checkout}\n"
                f"mkdir -p {quote(str(source_root))}\n"
                f"git clone --no-checkout {url} {directory}\n"
                f"git -C {directory} checkout --detach {sha}"
            )
        actual = git(checkout, "rev-parse", "HEAD").strip()
        if actual != repo["commit_sha"]:
            raise SystemExit(
                f"{checkout} is at {actual}; expected {repo['commit_sha']}. "
                f"Select the locked SHA with git -C {quote(str(checkout))} checkout --detach "
                f"{repo['commit_sha']}."
            )
        for question in (q for q in questions if q["repository_id"] == name):
            assert question["commit_sha"] == repo["commit_sha"], question["id"]
            expected = (
                question["expected_files"],
                question["expected_symbols"],
                question["expected_line_spans"],
                question["key_facts"],
            )
            if question["answerability"] == "UNANSWERABLE":
                assert not any(expected), question["id"]
                continue
            assert all(expected), question["id"]
            assert set(question["expected_files"]) == {
                span["path"] for span in question["expected_line_spans"]
            }, question["id"]
            for symbol in question["expected_symbols"]:
                # Read the committed blob, so local edits cannot change the gold intervals.
                source = git(checkout, "show", f"{repo['commit_sha']}:{symbol['path']}")
                tree = ast.parse(source)
                symbol["start"], symbol["end"] = definition_lines(
                    tree.body, symbol["name"].split(".")
                )
            for span in question["expected_line_spans"]:
                assert any(
                    span["path"] == symbol["path"]
                    and symbol["start"] <= span["start"] <= span["end"] <= symbol["end"]
                    for symbol in question["expected_symbols"]
                ), (question["id"], span, question["expected_symbols"])


def lines(hit, path):
    if hit["path"] != path:
        return set()
    return {
        line for start, end in hit["source_spans"] for line in range(start, end + 1)
    }


def covered(span, hits, *, half=False):
    gold = set(range(span["start"], span["end"] + 1))
    retrieved = set().union(*(lines(hit, span["path"]) for hit in hits))
    intersect = len(gold & retrieved)
    return intersect * 2 >= len(gold) if half else intersect > 0


def score(question, hits):
    spans = question["expected_line_spans"]
    return {
        "file_recall_at_10": mean(
            path in {hit["path"] for hit in hits} for path in question["expected_files"]
        ),
        "symbol_recall_at_10": mean(
            covered(symbol, hits) for symbol in question["expected_symbols"]
        ),
        "span_recall_at_10": mean(covered(span, hits, half=True) for span in spans),
        "mrr_at_10": next(
            (
                1 / rank
                for rank, hit in enumerate(hits, 1)
                if any(covered(span, [hit], half=True) for span in spans)
            ),
            0.0,
        ),
    }


def wait_build(task, *expected):
    deadline = time.monotonic() + 3600
    while time.monotonic() < deadline:
        job = api("GET", f"/index-jobs/{task['job_id']}")
        if job["status"] in {"SUCCESS", "FAILED", "CANCELLED"}:
            assert job["status"] == "SUCCESS" and job["build_status"] in expected, job
            return job
        time.sleep(2)
    raise TimeoutError(f"Build has not finished: {task['build_id']}")


def get_version(repo, vid):
    return next(
        v for v in api("GET", f"/repositories/{repo}/versions") if v["id"] == vid
    )


def run_benchmark(name, repo, questions):
    imported = api(
        "POST",
        "/repositories",
        {"git_url": repo["url"], "ref": repo["commit_sha"], "parse_only": True},
    )
    assert imported["commit_sha"] == repo["commit_sha"]
    rid, vid = imported["repository_id"], imported["version_id"]
    version = get_version(rid, vid)
    if version["snapshot_status"] != "READY":
        wait_build(imported, "PARSED", "READY")
        version = get_version(rid, vid)
        assert version["snapshot_status"] == "READY", version
    previous_active = version["active_build_id"]
    print(
        f"{name} stores two new evaluation builds under repository {rid}. "
        "To remove them, delete the repository only on a disposable benchmark stack "
        "where all builds for that repository can be discarded.",
        flush=True,
    )
    builds = {
        strategy: api(
            "POST",
            f"/repositories/{rid}/versions/{vid}/reindex",
            {"purpose": "EVALUATION", "chunk_strategy": strategy},
        )
        for strategy in ("fixed", "ast")
    }
    for strategy, task in builds.items():
        print(f"{name} {strategy} {task['build_id']} started", flush=True)
    for strategy, task in builds.items():
        wait_build(task, "READY")
        print(f"{name} {strategy} READY", flush=True)
    version = get_version(rid, vid)
    assert version["active_build_id"] == previous_active
    build_ids = {task["build_id"] for task in builds.values()}
    metadata = [b for b in version["builds"] if b["id"] in build_ids]
    assert len(metadata) == 2 and all(b["purpose"] == "EVALUATION" for b in metadata)
    assert len({(b["embedding_model"], b["embedding_dim"]) for b in metadata}) == 1
    assert all(
        b["sparse_config"]["tokenizer_version"] == TOKENIZER_VERSION for b in metadata
    )

    cases = []
    for question in questions:
        groups = {}
        for group, strategy, mode in zip(
            GROUPS, ("fixed", "ast", "ast"), ("dense", "dense", "hybrid"), strict=True
        ):
            response = api(
                "POST",
                "/search",
                {
                    "build_id": builds[strategy]["build_id"],
                    "query": question["question"],
                    "mode": mode,
                },
            )
            assert response["reranker_applied"] == (group == "G2"), (
                question["id"],
                group,
            )
            hits = response["results"]
            assert len(hits) <= 10
            route_counts = {
                route: len(response[route])
                for route in ("dense", "sparse", "fused", "reranked")
            }
            groups[group] = {
                "route_counts": route_counts,
                "top_hits": [
                    {
                        key: hit[key]
                        for key in ("path", "qualified_name", "source_spans", "rank")
                    }
                    for hit in hits[:3]
                ],
            }
            if question["answerability"] == "ANSWERABLE":
                groups[group]["metrics"] = score(question, hits)
        cases.append(
            {
                "id": question["id"],
                "answerability": question["answerability"],
                "groups": groups,
            }
        )
        print(f"{question['id']} G0/G1/G2 complete", flush=True)
    return {
        "name": name,
        "commit_sha": repo["commit_sha"],
        "builds": metadata,
        "active_build_id_before": previous_active,
        "active_build_id_after": version["active_build_id"],
        "cases": cases,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source-root",
        type=Path,
        default=Path.home() / "projects" / "repolens-benchmark-source",
    )
    parser.add_argument("--output", type=Path, default=DATA / "phase2_baseline.json")
    parser.add_argument("--annotations-only", action="store_true")
    args = parser.parse_args()
    dataset = json.loads((DATA / "phase2_questions.json").read_text(encoding="utf-8"))
    verify_annotations(dataset, args.source_root)
    print("Verified 20 questions against the locked source checkouts.", flush=True)
    if args.annotations_only:
        return
    with ThreadPoolExecutor(max_workers=2) as executor:
        jobs = [
            executor.submit(
                run_benchmark,
                name,
                repo,
                [q for q in dataset["questions"] if q["repository_id"] == name],
            )
            for name, repo in dataset["repositories"].items()
        ]
        results = [future.result() for future in jobs]
    cases = [
        c
        for repo in results
        for c in repo["cases"]
        if c["answerability"] == "ANSWERABLE"
    ]
    averages = {
        group: {
            metric: round(mean(c["groups"][group]["metrics"][metric] for c in cases), 6)
            for metric in cases[0]["groups"][group]["metrics"]
        }
        for group in GROUPS
    }
    config = runtime.load_dotenv_dict(runtime.PROJECT_ROOT / ".env")
    report = {
        "timestamp": datetime.now(UTC).isoformat(),
        "project_head": git(runtime.PROJECT_ROOT, "rev-parse", "HEAD").strip(),
        "reranker_model": config.get("RERANKER_MODEL", ""),
        "tokenizer_version": TOKENIZER_VERSION,
        "answerable_count": len(cases),
        "unanswerable_count": len(dataset["questions"]) - len(cases),
        "averages": averages,
        "repositories": results,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    temporary.replace(args.output)
    print(json.dumps(averages, indent=2), flush=True)


if __name__ == "__main__":
    main()
