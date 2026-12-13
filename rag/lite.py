from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import stat
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from .config import HUB_ROOT, INDEX_DIR, ProjectConfig, get_project_config, load_project_configs, validate_project_config
from .logging import log_index_complete, log_index_error, log_index_started, log_secret_scan_blocked
from .security import is_excluded, is_included, safe_resolve, scan_text_for_secrets
from .sources import build_source_plan

MAX_FILE_BYTES = 1_000_000
MAX_READ_DOC_BYTES = 250_000
INDEX_LOCK_TIMEOUT = 60.0
INDEX_SCHEMA_VERSION = 2
CHUNK_CHARS = 3200
CHUNK_OVERLAP = 300
TOKEN_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9_]+")
BM25_K1 = 1.2
BM25_B = 0.75
HEADING_BOOST = 1.5
LOW_PRIORITY_WEIGHT = 0.6
HIGH_PRIORITY_WEIGHT = 1.25
# Ordered rules: the first match decides. Low priority wins, so docs/changes/adr-fix.md stays low.
LOW_PRIORITY_SOURCE_RES = (
    re.compile(r"(^|/)tests?/"),
    re.compile(r"(^|/)[^/]*tests?\.[^/]+$", re.IGNORECASE),
    re.compile(r"(^|/)test[_-][^/]*$", re.IGNORECASE),
    re.compile(r"(^|/)[^/]*_test\.[^/]+$", re.IGNORECASE),
    re.compile(r"(^|/)changelog[^/]*$", re.IGNORECASE),
    re.compile(r"(^|/)docs/changes/"),
)
HIGH_PRIORITY_SOURCE_RES = (
    re.compile(r"(^|/)(decisions|adr)/"),
    re.compile(r"(^|/)adr[-_][^/]*$", re.IGNORECASE),
    re.compile(r"(^|/)architecture/"),
    re.compile(r"(^|/)(agents|claude|readme)\.md$", re.IGNORECASE),
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def tokenize(text: str) -> list[str]:
    return [token.lower() for token in TOKEN_RE.findall(text)]


def source_weight(source_path: str) -> float:
    """Deterministic ranking weight by document type: tests, scripts and change logs below decisions and architecture."""
    path = source_path.replace("\\", "/")
    if any(pattern.search(path) for pattern in LOW_PRIORITY_SOURCE_RES):
        return LOW_PRIORITY_WEIGHT
    if any(pattern.search(path) for pattern in HIGH_PRIORITY_SOURCE_RES):
        return HIGH_PRIORITY_WEIGHT
    return 1.0


def _read_text(path: Path, max_bytes: int = MAX_FILE_BYTES) -> tuple[str, bool]:
    raw = path.read_bytes()
    truncated = len(raw) > max_bytes
    raw = raw[:max_bytes]
    return raw.decode("utf-8", errors="replace"), truncated


def collect_project_files(config: ProjectConfig) -> list[Path]:
    issues = validate_project_config(config)
    errors = [issue for issue in issues if issue["level"] == "error"]
    if errors:
        messages = "; ".join(issue["message"] for issue in errors)
        raise ValueError(f"Invalid project config {config.project}: {messages}")
    if not config.root.exists():
        raise ValueError(
            f"Project root does not exist: {config.root}. "
            "Set root to a resolvable external project path before indexing."
        )

    root = config.root.resolve()
    source_plan = build_source_plan(config)
    files: set[Path] = set()
    for pattern in source_plan.include:
        for candidate in root.glob(pattern):
            if candidate.is_file():
                rel = candidate.resolve().relative_to(root).as_posix()
                if not is_excluded(rel, source_plan.exclude):
                    files.add(candidate.resolve())
    return sorted(files)


def check_project_secrets(
    config: ProjectConfig, *, on_blocked: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    files = collect_project_files(config)
    blocked: list[dict[str, Any]] = []
    scanned: list[str] = []
    root = config.root.resolve()
    source_plan = build_source_plan(config)

    for path in files:
        rel = path.relative_to(root).as_posix()
        if is_excluded(rel, source_plan.exclude):
            if on_blocked is not None:
                on_blocked(rel)
            blocked.append({"source_path": rel, "reason": "excluded_by_path"})
            continue
        text, truncated = _read_text(path)
        findings = scan_text_for_secrets(text)
        if findings:
            if on_blocked is not None:
                on_blocked(rel)
            blocked.append(
                {
                    "source_path": rel,
                    "reason": "secret_pattern",
                    "findings": findings,
                    "truncated": truncated,
                }
            )
        else:
            scanned.append(rel)

    return {
        "project": config.project,
        "namespace": config.namespace,
        "scanned_count": len(scanned),
        "blocked_count": len(blocked),
        "blocked": blocked,
    }


def _split_long_text(text: str) -> list[str]:
    if len(text) <= CHUNK_CHARS:
        return [text.strip()]
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + CHUNK_CHARS, len(text))
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end == len(text):
            break
        start = max(0, end - CHUNK_OVERLAP)
    return chunks


def chunk_document(source_path: str, text: str) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    current_heading = Path(source_path).name
    current_lines: list[str] = []

    def flush() -> None:
        body = "\n".join(current_lines).strip()
        if not body:
            return
        for part in _split_long_text(body):
            chunks.append(
                {
                    "heading": current_heading,
                    "section": current_heading,
                    "text": part,
                }
            )

    for line in text.splitlines():
        heading_match = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if heading_match:
            flush()
            current_heading = heading_match.group(2).strip()
            current_lines = [line]
        else:
            current_lines.append(line)
    flush()

    if not chunks and text.strip():
        for part in _split_long_text(text):
            chunks.append(
                {
                    "heading": Path(source_path).name,
                    "section": Path(source_path).name,
                    "text": part,
                }
            )
    return chunks


def _chunk_id(namespace: str, path: str, position: int, digest: str) -> str:
    return hashlib.sha1(f"{namespace}:{path}:{position}:{digest}".encode("utf-8")).hexdigest()


def _withdraw_index_with_blocked_source(config: ProjectConfig, source: str) -> None:
    path = config.index_path
    try:
        _, indexed_sources = _read_validated_index(config)
    except FileNotFoundError:
        return
    except ValueError:
        # A corrupt index cannot provide a reliable source list.
        path.unlink(missing_ok=True)
        return
    if source in indexed_sources:
        path.unlink(missing_ok=True)


@contextmanager
def _project_index_lock(config: ProjectConfig) -> Iterator[None]:
    path = config.index_path
    if path.parent != INDEX_DIR:
        raise ValueError("Invalid project index location")
    INDEX_DIR.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(".writer.lock")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Index writer lock must be a regular file with one link")
        deadline = time.monotonic() + INDEX_LOCK_TIMEOUT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Index is still being built for '{config.project}'. Retry later.") from None
                time.sleep(min(0.05, remaining))
        yield
    finally:
        os.close(fd)


def _scan_for_index(config: ProjectConfig) -> dict[str, Any]:
    # The writer lock must already be held. Withdraw each confirmed source
    # immediately, even if a later document cannot be read.
    return check_project_secrets(config, on_blocked=lambda source: _withdraw_index_with_blocked_source(config, source))


def quarantine_index_sources(
    config: ProjectConfig, exclude_paths: Callable[[list[str]], list[str]],
) -> list[str]:
    """Withdraw before saving exclusions, so failed repair cannot serve the old index."""
    with _project_index_lock(config):
        report = _scan_for_index(config)
        paths = [item["source_path"] for item in report["blocked"]]
        return exclude_paths(paths) if paths else []


def build_index(config: ProjectConfig, reindex: bool = False) -> dict[str, Any]:
    with _project_index_lock(config):
        return _build_index(config, reindex)


def _build_index(config: ProjectConfig, reindex: bool) -> dict[str, Any]:
    start_time = time.time()
    log_index_started(config.project, reindex=reindex)

    try:
        secret_report = _scan_for_index(config)
        blocked_files = [item["source_path"] for item in secret_report["blocked"]]
        blocked_file_set = set(blocked_files)

        # Preserve existing index: do not delete it before publication.
        # os.replace() atomically swaps the temp file into place, so readers
        # always see either the old or the new complete index — never partial.

        root = config.root.resolve()
        source_plan = build_source_plan(config)
        files = collect_project_files(config)
        documents: list[dict[str, Any]] = []
        chunks: list[dict[str, Any]] = []

        for path in files:
            rel = path.relative_to(root).as_posix()
            if rel in blocked_file_set:
                continue
            if not is_included(rel, source_plan.include) or is_excluded(rel, source_plan.exclude):
                continue
            text, truncated = _read_text(path)
            # Validate the exact bytes that will be indexed, not just the earlier scan.
            findings = scan_text_for_secrets(text)
            if findings:
                _withdraw_index_with_blocked_source(config, rel)
                blocked_files.append(rel)
                secret_report["blocked"].append({
                    "source_path": rel, "reason": "secret_pattern",
                    "findings": findings, "truncated": truncated,
                })
                continue
            digest = content_hash(text)
            stat = path.stat()
            doc_chunks = chunk_document(rel, text)
            chunk_ids: list[str] = []
            for idx, chunk in enumerate(doc_chunks):
                chunk_id = _chunk_id(config.namespace, rel, idx, digest)
                chunk_ids.append(chunk_id)
                chunks.append(
                    {
                        "chunk_id": chunk_id,
                        "project": config.project,
                        "namespace": config.namespace,
                        "source_path": rel,
                        "heading": chunk["heading"],
                        "section": chunk["section"],
                        "file_mtime": stat.st_mtime,
                        "updated_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                        "content_hash": digest,
                        "text": chunk["text"],
                        "chunk_checksum": _chunk_checksum(chunk),
                        "truncated_source": truncated,
                    }
                )
            documents.append(
                {
                    "source_path": rel,
                    "file_mtime": stat.st_mtime,
                    "updated_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                    "content_hash": digest,
                    "chunk_ids": chunk_ids,
                    "truncated_source": truncated,
                }
            )

        secret_report["scanned_count"] = len(documents)
        secret_report["blocked_count"] = len(blocked_files)
        if blocked_files:
            log_secret_scan_blocked(config.project, len(blocked_files), blocked_files)

        index = {
            "schema_version": INDEX_SCHEMA_VERSION,
            "backend": "lite-json-bm25",
            "project": config.project,
            "namespace": config.namespace,
            "title": config.title,
            "root": str(config.root),
            "config_path": str(config.config_path.relative_to(HUB_ROOT)),
            "docs_backend": config.docs_backend,
            "source_plan": source_plan.to_dict(),
            "indexed_at": utc_now(),
            "documents_count": len(documents),
            "chunks_count": len(chunks),
            "security": {
                "secret_scan": secret_report,
                "skipped_source_files": blocked_files,
            },
            "documents": documents,
            "chunks": chunks,
        }

        INDEX_DIR.mkdir(parents=True, exist_ok=True)

        # Atomic index publication via unique temp file on the same filesystem,
        # fsync, and os.replace(). The previous index file is left untouched
        # until the atomic swap completes, ensuring readers never see partial
        # JSON regardless of reindex=True or reindex=False.
        index_content = json.dumps(index, ensure_ascii=False, indent=2) + "\n"
        handle: int | None = None
        temp_name: str | None = None
        try:
            handle, temp_name = tempfile.mkstemp(prefix=".index_", dir=str(INDEX_DIR))
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as stream:
                    handle = None  # ownership transferred to fdopen
                    stream.write(index_content)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp_name, config.index_path)
            except BaseException:
                try:
                    Path(temp_name).unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        except BaseException:
            # If mkstemp itself fails, ensure we close the leaked fd.
            if handle is not None:
                try:
                    os.close(handle)
                except OSError:
                    pass
            raise
        finally:
            # If fdopen succeeded but outer except triggered, fd is owned
            # by fdopen which is not yet closed. The inner except handles
            # cleanup via the temp file removal. If fdopen never ran,
            # handle is still -1/unowned and fdopen handles cleanup in
            # its own __exit__ if reached.
            pass

        duration = time.time() - start_time
        log_index_complete(config.project, len(documents), len(chunks), duration)
        return index
    
    except Exception as e:
        duration = time.time() - start_time
        log_index_error(config.project, type(e).__name__, str(e))
        raise


def _chunk_checksum(chunk: dict[str, Any]) -> str:
    fields = [chunk[key] for key in ("heading", "section", "text")]
    return content_hash(json.dumps(fields, ensure_ascii=True, separators=(",", ":")))


def _read_validated_index(config: ProjectConfig) -> tuple[dict[str, Any], dict[str, str]]:
    path = config.index_path
    try:
        index = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise FileNotFoundError(
            f"Index not found for project '{config.project}'. Run: make index PROJECT={config.project}"
        ) from None
    except UnicodeDecodeError:
        raise ValueError(f"Invalid UTF-8 in project index; run: make reindex PROJECT={config.project}") from None
    except ValueError:
        raise ValueError(f"Invalid project index; run: make reindex PROJECT={config.project}") from None
    return index, _validated_index_documents(config, index)


def read_index(config: ProjectConfig) -> dict[str, Any]:
    """The common on-disk read path, without checking freshness against source files."""
    index, _ = _read_validated_index(config)
    return index


def load_index(project: str) -> dict[str, Any]:
    return read_index(get_project_config(project))


def index_integrity(index: dict[str, Any]) -> str:
    return "verified" if index["schema_version"] == INDEX_SCHEMA_VERSION else "legacy_unverified"


def _index_matches_binding(config: ProjectConfig, index: Any) -> bool:
    return isinstance(index, dict) and (
        index.get("project"), index.get("namespace"), index.get("root")
    ) == (config.project, config.namespace, str(config.root))


def _validated_index_documents(config: ProjectConfig, index: Any) -> dict[str, str]:
    if not _index_matches_binding(config, index):
        raise ValueError("Index does not match the current project binding; rebuild it")
    invalid = f"Invalid project index; run: make reindex PROJECT={config.project}"
    version = index.get("schema_version")
    if type(version) is not int or version not in (1, INDEX_SCHEMA_VERSION):
        raise ValueError(invalid)
    documents, chunks = index.get("documents"), index.get("chunks")
    if not isinstance(documents, list) or not isinstance(chunks, list):
        raise ValueError(invalid)
    for count, values in (("documents_count", documents), ("chunks_count", chunks)):
        if type(index.get(count)) is not int or index[count] != len(values):
            raise ValueError(invalid)
    security = index.get("security", {})
    if not isinstance(security, dict):
        raise ValueError(invalid)
    report = security.get("secret_scan", {})
    if not isinstance(report, dict):
        raise ValueError(invalid)
    blocks = report.get("blocked", [])
    block_count = report.get("blocked_count", 0)
    if not isinstance(blocks, list) or type(block_count) is not int or block_count != len(blocks):
        raise ValueError(invalid)
    indexed: dict[str, str] = {}
    owners: dict[str, tuple[str, str]] = {}
    for document in documents:
        if not isinstance(document, dict):
            raise ValueError(invalid)
        path, digest, ids = document.get("source_path"), document.get("content_hash"), document.get("chunk_ids")
        if not isinstance(path, str) or not path or path in indexed:
            raise ValueError(invalid)
        relative = PurePosixPath(path)
        if relative.is_absolute() or path == "." or relative.as_posix() != path or ".." in relative.parts:
            raise ValueError(invalid)
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest) or not isinstance(ids, list):
            raise ValueError(invalid)
        indexed[path] = digest
        for position, identifier in enumerate(ids):
            expected = _chunk_id(config.namespace, path, position, digest)
            if identifier != expected or expected in owners:
                raise ValueError(invalid)
            owners[expected] = (path, digest)
    for chunk in chunks:
        if not isinstance(chunk, dict):
            raise ValueError(invalid)
        identifier = chunk.get("chunk_id")
        if not isinstance(identifier, str) or identifier not in owners:
            raise ValueError(invalid)
        if owners.pop(identifier) != (chunk.get("source_path"), chunk.get("content_hash")):
            raise ValueError(invalid)
        if (chunk.get("project"), chunk.get("namespace")) != (config.project, config.namespace):
            raise ValueError(invalid)
        if not all(isinstance(chunk.get(key), str) for key in ("heading", "section", "text")):
            raise ValueError(invalid)
        if version == INDEX_SCHEMA_VERSION and chunk.get("chunk_checksum") != _chunk_checksum(chunk):
            raise ValueError(invalid)
    if owners:
        raise ValueError(invalid)
    return indexed


def search_index(project: str, query: str, limit: int = 8, path_filter: str | None = None, min_confidence: float = 0.0) -> dict[str, Any]:
    return _search_loaded_index(project, load_index(project), query, limit, path_filter, min_confidence)


def _checked_index_status(config: ProjectConfig, indexed: dict[str, str]) -> str:
    root = config.root.resolve()
    files = {path.relative_to(root).as_posix(): path for path in collect_project_files(config)}
    if indexed.keys() != files.keys():
        return "stale"
    for relative, path in files.items():
        text, truncated = _read_text(path)
        if truncated or indexed[relative] != content_hash(text):
            return "stale"
    return "fresh"


def lookup_current_docs(config: ProjectConfig, query: str, limit: int = 4) -> dict[str, Any]:
    """Only return snippets when the selected index matches all allowed source files."""
    output: dict[str, Any] = {"project": config.project, "namespace": config.namespace, "results": []}
    try:
        index, indexed = _read_validated_index(config)
    except FileNotFoundError:
        return {**output, "status": "missing"}
    except (OSError, ValueError):
        return {**output, "status": "invalid"}
    status = _checked_index_status(config, indexed)
    if status != "fresh":
        return {**output, "status": status}
    response = _search_loaded_index(config.project, index, query, limit=limit)
    output["results"] = [
        {
            "source_path": hit["source_path"],
            "heading": hit["heading"],
            "snippet": hit["snippet"][:317].rstrip() + "..." if len(hit["snippet"]) > 320 else hit["snippet"],
            "confidence": hit["confidence"],
        }
        for hit in response["results"]
    ]
    return {**output, "status": status, "indexed_at": index.get("indexed_at"), "integrity": index_integrity(index)}


def _search_loaded_index(
    project: str, index: dict[str, Any], query: str, limit: int = 8,
    path_filter: str | None = None, min_confidence: float = 0.0,
) -> dict[str, Any]:
    chunks = list(index.get("chunks") or [])
    if path_filter:
        path_filter_lower = path_filter.lower()
        chunks = [chunk for chunk in chunks if path_filter_lower in str(chunk.get("source_path", "")).lower()]

    query_terms = tokenize(query)
    if not query_terms:
        return {"project": project, "namespace": index.get("namespace"), "query": query, "results": []}

    doc_freq: dict[str, int] = {}
    chunk_terms: list[tuple[dict[str, Any], list[str]]] = []
    for chunk in chunks:
        terms = tokenize(" ".join([str(chunk.get("heading", "")), str(chunk.get("text", ""))]))
        chunk_terms.append((chunk, terms))
        unique = set(terms)
        for term in set(query_terms):
            if term in unique:
                doc_freq[term] = doc_freq.get(term, 0) + 1

    total = max(1, len(chunks))
    average_length = sum(len(terms) for _, terms in chunk_terms) / total or 1.0
    distinct_query_terms = list(dict.fromkeys(query_terms))
    scored: list[dict[str, Any]] = []
    for chunk, terms in chunk_terms:
        if not terms:
            continue
        heading_terms = set(tokenize(str(chunk.get("heading", ""))))
        term_counts: dict[str, int] = {}
        for term in terms:
            term_counts[term] = term_counts.get(term, 0) + 1
        length_norm = 1 - BM25_B + BM25_B * len(terms) / average_length
        score = 0.0
        for term in query_terms:
            tf = term_counts.get(term, 0)
            if tf == 0:
                continue
            df = doc_freq.get(term, 0)
            idf = math.log(1 + (total - df + 0.5) / (df + 0.5))
            boost = HEADING_BOOST if term in heading_terms else 1.0
            score += idf * tf * (BM25_K1 + 1) / (tf + BM25_K1 * length_norm) * boost
        weight = source_weight(str(chunk.get("source_path", "")))
        score *= weight
        if score <= 0:
            continue
        confidence = round(min(0.99, score / (score + 6.0)), 3)
        if confidence < min_confidence:
            continue
        matched_terms = [term for term in distinct_query_terms if term in term_counts]
        snippet = str(chunk.get("text", "")).strip().replace("\n", " ")
        if len(snippet) > 700:
            snippet = snippet[:697].rstrip() + "..."
        scored.append(
            {
                "score": round(score, 4),
                "confidence": confidence,
                "project": chunk.get("project"),
                "namespace": chunk.get("namespace"),
                "source_path": chunk.get("source_path"),
                "heading": chunk.get("heading"),
                "section": chunk.get("section"),
                "updated_at": chunk.get("updated_at"),
                "content_hash": chunk.get("content_hash"),
                "snippet": snippet,
                "matched_terms": matched_terms,
                "heading_match": any(term in heading_terms for term in matched_terms),
                "query_coverage": round(len(matched_terms) / len(distinct_query_terms), 3),
                "source_weight": weight,
            }
        )

    scored.sort(key=lambda item: (-item["score"], str(item["source_path"])))
    # One result per source file: the best chunk represents the file.
    best_per_file: dict[Any, dict[str, Any]] = {}
    for item in scored:
        best_per_file.setdefault(item["source_path"], item)
    scored = list(best_per_file.values())
    return {
        "project": project,
        "namespace": index.get("namespace"),
        "query": query,
        "limit": limit,
        "results": scored[: max(1, min(limit, 50))],
    }


def read_project_doc(project: str, source_path: str) -> dict[str, Any]:
    config = get_project_config(project)
    issues = validate_project_config(config)
    errors = [issue for issue in issues if issue["level"] == "error"]
    if errors:
        messages = "; ".join(issue["message"] for issue in errors)
        raise ValueError(f"Invalid project config {project}: {messages}")
    rel = source_path.strip().lstrip("/")
    source_plan = build_source_plan(config)
    if is_excluded(rel, source_plan.exclude):
        raise PermissionError(f"Refusing to read excluded path: {source_path}")
    if not is_included(rel, source_plan.include):
        raise PermissionError(f"Path is not allowed by include rules: {source_path}")
    path = safe_resolve(config.root, rel)
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(f"Document not found: {source_path}")
    text, truncated = _read_text(path, max_bytes=MAX_READ_DOC_BYTES)
    findings = scan_text_for_secrets(text)
    if findings:
        raise PermissionError(f"Refusing to return content with secret-like patterns: {source_path}")
    stat = path.stat()
    return {
        "project": config.project,
        "namespace": config.namespace,
        "source_path": rel,
        "updated_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
        "content_hash": content_hash(text),
        "truncated": truncated,
        "content": text,
        "confidence": 1.0,
    }


def list_projects() -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for config in load_project_configs().values():
        issues = validate_project_config(config)
        result.append(
            {
                "project": config.project,
                "namespace": config.namespace,
                "title": config.title,
                "root": str(config.root),
                "docs_backend": config.docs_backend,
                "config_path": str(config.config_path.relative_to(HUB_ROOT)),
                "index_exists": config.index_path.exists(),
                "issues": issues,
            }
        )
    return result


def project_profile(project: str) -> dict[str, Any]:
    config = get_project_config(project)
    source_plan = build_source_plan(config)
    from .docs_quality import documentation_readiness
    from .skill_intelligence import get_skill_intelligence_summary

    return {
        "project": config.project,
        "namespace": config.namespace,
        "title": config.title,
        "root": str(config.root),
        "docs_backend": config.docs_backend,
        "mkdocs_config": config.mkdocs_config,
        "sources": config.sources,
        "include": config.include,
        "exclude": config.exclude,
        "effective_sources": source_plan.sources,
        "effective_include": source_plan.include,
        "effective_exclude": source_plan.exclude,
        "mkdocs": source_plan.mkdocs.to_dict(),
        "documentation": documentation_readiness(config),
        "skill_intelligence": get_skill_intelligence_summary(config),
        "agent_rules": config.agent_rules,
        "config_path": str(config.config_path.relative_to(HUB_ROOT)),
        "index_path": str(config.index_path.relative_to(HUB_ROOT)),
        "index_exists": config.index_path.exists(),
        "issues": validate_project_config(config),
    }


def search_decisions(project: str, query: str, limit: int = 8, min_confidence: float = 0.0) -> dict[str, Any]:
    result = search_index(project, query, limit=limit * 2, min_confidence=min_confidence)
    filtered = [
        item
        for item in result["results"]
        if any(part in str(item.get("source_path", "")).lower() for part in ["decision", "decisions", "adr"])
    ]
    result["results"] = filtered[:limit]
    result["limit"] = limit
    return result


def search_modules(project: str, module_name: str, limit: int = 8, min_confidence: float = 0.0) -> dict[str, Any]:
    query = module_name
    result = search_index(project, query, limit=limit * 2, min_confidence=min_confidence)
    module_lower = module_name.lower()
    filtered = [
        item
        for item in result["results"]
        if "module" in str(item.get("source_path", "")).lower()
        or module_lower in str(item.get("source_path", "")).lower()
        or module_lower in str(item.get("heading", "")).lower()
    ]
    if not filtered:
        filtered = result["results"]
    result["results"] = filtered[:limit]
    result["limit"] = limit
    return result
