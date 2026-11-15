"""Restricted GitHub ingestion. No repository code is ever executed."""

import asyncio
import os
import re
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import pathspec

from app.core.config import get_settings
from app.core.exceptions import AppError


def normalize_url(value: str) -> tuple[str, str, str]:
    u = urlsplit(value)
    if (
        u.scheme != "https"
        or u.netloc != "github.com"
        or u.query
        or u.fragment
        or not re.fullmatch(r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/?", u.path)
    ):
        raise AppError(
            "INVALID_GITHUB_URL", "Only public github.com HTTPS repository URLs are allowed."
        )
    owner, name = u.path.strip("/").split("/")
    name = name.removesuffix(".git")
    if not name or owner in {".", ".."} or name in {".", ".."}:
        raise AppError("INVALID_GITHUB_URL", "Invalid repository name.")
    return f"https://github.com/{owner.lower()}/{name.lower()}.git", owner.lower(), name.lower()


async def git(*args: str, cwd: Path | None = None) -> str:
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_LFS_SKIP_SMUDGE": "1",
    }
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "protocol.file.allow=never",
        "-c",
        "http.followRedirects=false",
        *args,
        cwd=cwd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), get_settings().git_clone_timeout)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        raise
    if proc.returncode:
        raise AppError(
            "GIT_FAILED", "Git operation failed; check public repository access and ref.", 422
        )
    return out.decode("utf-8", errors="replace")


async def resolve_ref(url: str, ref: str | None) -> tuple[str, str, str]:
    if ref and (ref.startswith("-") or len(ref) > 255 or not re.fullmatch(r"[\w./-]+", ref)):
        raise AppError("INVALID_REF", "Invalid Git ref.")
    head = await git("ls-remote", "--symref", url, "HEAD")
    default = next(
        (
            line.split()[1].removeprefix("refs/heads/")
            for line in head.splitlines()
            if line.startswith("ref:")
        ),
        "HEAD",
    )
    if ref and re.fullmatch(r"[0-9a-fA-F]{40}", ref):
        return ref.lower(), ref, default
    wanted = ref or default
    refs = await git(
        "ls-remote",
        url,
        f"refs/heads/{wanted}",
        f"refs/tags/{wanted}",
        f"refs/tags/{wanted}^{{}}",
        wanted,
    )
    pairs = [line.split() for line in refs.splitlines() if len(line.split()) == 2]
    if not pairs:
        raise AppError("REF_NOT_FOUND", "Branch or tag not found.", 422)
    sha = next((a for a, b in pairs if b.endswith("^{}")), pairs[0][0])
    return sha, wanted, default


def safe_path(root: Path, relative: str) -> Path:
    if Path(relative).is_absolute() or "\\" in relative:
        raise AppError("UNSAFE_PATH", "Expected a repository-relative path.", 400)
    target = (root / relative).resolve()
    if not target.is_relative_to(root.resolve()):
        raise AppError("UNSAFE_PATH", "Path escapes snapshot root.", 400)
    return target


def selected_files(root: Path) -> list[Path]:
    settings = get_settings()
    files: list[Path] = []
    specs: list[tuple[Path, pathspec.PathSpec]] = []
    for ignore in sorted(root.rglob(".gitignore")):
        if not ignore.is_symlink():
            specs.append(
                (
                    ignore.parent,
                    pathspec.PathSpec.from_lines(
                        "gitignore", ignore.read_text(errors="replace").splitlines()
                    ),
                )
            )
    size = 0
    for f in sorted(root.rglob("*")):
        if f.is_symlink():
            continue
        if not f.is_file() or ".git" in f.relative_to(root).parts:
            continue
        size += f.stat().st_size
        if size > settings.max_repo_size_mb * 1024 * 1024:
            raise AppError("REPO_TOO_LARGE", "Repository exceeds size limit.", 422)
        excluded = any(
            spec.match_file(f.relative_to(base).as_posix())
            for base, spec in specs
            if f.is_relative_to(base)
        )
        sensitive = any(
            part.startswith(".env")
            or part
            in {".ssh", "secrets", "credentials", "node_modules", ".venv", "venv", "__pycache__"}
            for part in f.relative_to(root).parts
        )
        if (
            excluded
            or sensitive
            or f.suffix.lower() not in {".py", ".md"}
            or f.stat().st_size > settings.max_file_size_bytes
        ):
            continue
        if b"\0" in f.read_bytes():
            continue
        files.append(f)
        if len(files) > settings.max_files_per_repo:
            raise AppError("TOO_MANY_FILES", "Repository exceeds file count limit.", 422)
    return files


def filter_snapshot(root: Path) -> None:
    keep = set(selected_files(root))
    for f in sorted(root.rglob("*"), reverse=True):
        if f.is_symlink() or (f.is_file() and f not in keep):
            f.unlink()
        elif f.is_dir() and not any(f.iterdir()):
            f.rmdir()


async def checkout(
    url: str,
    sha: str,
    repo_id: UUID,
    job_id: UUID,
    publish: Callable[[Path, Path], Awaitable[None]] | None = None,
) -> Path:
    settings = get_settings()
    parent = settings.repo_storage_dir / str(repo_id)
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / sha
    if target.is_dir():
        return target
    temp = parent / f".tmp_{job_id}"
    try:
        temp.mkdir()
        await git("init", str(temp))
        await git("fetch", "--depth=1", "--no-tags", url, sha, cwd=temp)
        # Check the compressed object store before expanding the checkout.
        if sum(f.stat().st_size for f in temp.rglob("*") if f.is_file()) > (
            settings.max_repo_size_mb * 1024 * 1024
        ):
            raise AppError("REPO_TOO_LARGE", "Git object store exceeds size limit.", 422)
        await git("-c", "filter.lfs.required=false", "checkout", "--detach", "FETCH_HEAD", cwd=temp)
        if (await git("rev-parse", "HEAD", cwd=temp)).strip() != sha:
            raise AppError("COMMIT_MISMATCH", "Checkout does not match requested commit.", 422)
        shutil.rmtree(temp / ".git")
        await asyncio.to_thread(filter_snapshot, temp)
        try:
            if publish:
                await publish(temp, target)
            else:
                temp.rename(target)
        except OSError:
            if not target.is_dir():
                raise
        return target
    finally:
        if temp.exists():
            shutil.rmtree(temp)


def module_name(path: str) -> str:
    parts = list(Path(path).with_suffix("").parts)
    if parts and parts[0] == "src":
        parts.pop(0)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts) or "__root__"


def source_lines(text: str) -> list[str]:
    """Split only LF, matching Tree-sitter byte points; preserve CRLF and Unicode separators."""
    pieces = text.split("\n")
    return [part + "\n" for part in pieces[:-1]] + ([pieces[-1]] if pieces[-1] else [])
