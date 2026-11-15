from datetime import timedelta
from pathlib import Path

import pytest

from app.core.exceptions import AppError
from app.db.models import IndexJob, now
from app.indexing.chunker import chunk_source, count_tokens
from app.indexing.lifecycle import recovery_action
from app.ingestion.github_loader import module_name, normalize_url, safe_path, selected_files
from app.parser.python_parser import parse


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/repo",
        "ssh://github.com/o/r",
        "https://127.0.0.1/o/r",
        "https://github.com@localhost/o/r",
        "https://github.com:443/o/r",
        "https://github.com/o/r?x=1",
        "https://github.com/o/..",
        "https://github.com/o/r/extra",
    ],
)
def test_reject_unsafe_urls(url):
    with pytest.raises(AppError):
        normalize_url(url)


def test_normalization_and_module_layout():
    assert (
        normalize_url("https://github.com/Pallets/Flask/")[0]
        == "https://github.com/pallets/flask.git"
    )
    assert module_name("src/pkg/client.py") == "pkg.client"
    assert module_name("pkg/__init__.py") == "pkg"


def test_file_filter_and_escape(tmp_path: Path):
    (tmp_path / ".gitignore").write_text("ignored.py\n")
    for name in ["ok.py", "ignored.py", ".env.py", "binary.py"]:
        (tmp_path / name).write_bytes(b"\0" if name == "binary.py" else b"pass\n")
    (tmp_path / "escape.py").symlink_to("/etc/passwd")
    assert [p.name for p in selected_files(tmp_path)] == ["ok.py"]
    for value in ["../escape", "/etc/passwd", "..\\escape"]:
        with pytest.raises(AppError):
            safe_path(tmp_path, value)


def test_symbols_decorators_nested_unicode():
    source = (
        "# 中文\nclass Client:\n    @staticmethod\n    def get(x: str):\n"
        '        """文档"""\n        def nested():\n            return x\n'
        "        return nested()\n"
    ).encode()
    symbols, status, error = parse(source, "src/pkg/client.py")
    assert status == "SUCCESS" and error is None
    assert [s.qualified_name for s in symbols] == [
        "pkg.client",
        "pkg.client.Client",
        "pkg.client.Client.get",
        "pkg.client.Client.get.nested",
    ]
    method = symbols[2]
    assert method.kind == "method" and method.node.start_point.row == 2
    assert source[method.node.start_byte : method.node.end_byte].startswith(b"@staticmethod")
    assert method.docstring == '"""文档"""'


def test_partial_error_preserves_symbols():
    symbols, status, error = parse(b"def valid():\n    return 1\n\ndef broken(:\n", "x.py")
    assert status == "PARTIAL_ERROR" and error
    assert any(s.name == "valid" for s in symbols)


def test_summary_spans_exclude_bodies():
    source = b"class C:\n    def a(self):\n        return 1\n\n    def b(self):\n        return 2\n"
    symbols, _, _ = parse(source, "c.py")
    chunks = chunk_source(source, "c.py", symbols)
    summary = next(c for c in chunks if c.chunk_type == "class_summary")
    assert summary.source_spans == [[1, 2], [5, 5]]
    assert "return" not in summary.content


def test_three_level_fallback_and_exact_budget():
    source = (
        "def work():\n"
        + "".join(f'    value_{i} = "hello world"\n' for i in range(120))
        + "    values = [\n"
        + "".join(f'        "item_{i}",\n' for i in range(100))
        + '    ]\n    literal = "'
        + "中文x123" * 3000
        + '"\n'
    ).encode()
    symbols, _, _ = parse(source, "src/pkg/work.py")
    chunks = chunk_source(source, "src/pkg/work.py", symbols, 160, 40, 10)
    assert {"function_part", "statement_part", "line_span_part"} <= {c.chunk_type for c in chunks}
    assert all(c.token_count == count_tokens(c.search_text) <= 160 for c in chunks)
    long = [c for c in chunks if c.chunk_type == "line_span_part"]
    assert len(long) > 4  # This is an assignment, not a literal-only line.
    for chunk in long:
        assert chunk.metadata["end_byte"] > chunk.metadata["start_byte"]
        assert chunk.content.encode().decode() == chunk.content


def test_literal_tail_truncation_and_markdown():
    source = ('"' + "abcdef 中文" * 3000 + '"\n').encode()
    chunks = chunk_source(source, "readme.md", [], 100, 30, 0)
    assert len(chunks) == 4 and chunks[-1].metadata["is_truncated_literal"]


def test_dispatch_and_queue_time_domains():
    current = now()
    job = IndexJob(
        status="QUEUED", created_at=current - timedelta(seconds=1000), dispatch_attempts=3
    )
    assert recovery_action(job, current) == "BROKER_DISPATCH_FAILED"
    job.enqueued_at = current - timedelta(seconds=500)
    job.last_dispatch_at = job.enqueued_at
    assert recovery_action(job, current) == "DISPATCH"
    job.last_dispatch_at = current
    assert recovery_action(job, current) is None
    job.enqueued_at = current - timedelta(seconds=4000)
    assert recovery_action(job, current) == "QUEUE_WAIT_TIMEOUT"
    job.status, job.heartbeat_at = "RUNNING", current - timedelta(seconds=601)
    assert recovery_action(job, current) == "WORKER_STALE_TIMEOUT"


def test_source_lines_preserve_crlf_and_unicode_separators():
    from app.ingestion.github_loader import source_lines

    source = 'def get():\r\n    return "a\u2028b"\r\n'.encode()
    lines = source_lines(source.decode())
    assert len(lines) == 2 and lines[0].endswith("\r\n")
    symbols, status, _ = parse(source, "x.py")
    assert status == "SUCCESS"
    function = next(s for s in symbols if s.kind == "function")
    assert function.node.end_point.row == 1
    chunks = chunk_source(source, "x.py", symbols)
    chunk = next(c for c in chunks if c.chunk_type == "function")
    assert chunk.source_spans == [[1, 2]] and chunk.content.encode() == source
