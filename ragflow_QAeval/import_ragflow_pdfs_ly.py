#!/usr/bin/env python3
"""
Batch import local PDFs into RAGFlow and measure ingestion time.

Typical usage:

  python /home/mnt/zhangkejun/import_ragflow_pdfs.py \
    --api-key 'ragflow-xxxxx'

The script:
  1. scans the PDF directory,
  2. creates a fresh dataset by default,
  3. uploads all PDFs with configurable upload concurrency,
  4. triggers parsing for all uploaded documents,
  5. polls until all documents are DONE or FAIL,
  6. writes a JSON report with upload/parse/embedding/database/total elapsed time.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

try:
    import requests
except ImportError as exc:
    raise SystemExit(
        "Missing dependency: requests. Install it with `pip install requests` "
        "or run this script in an environment that already has requests."
    ) from exc
    


DEFAULT_DATA_DIR = (
    "/home/mnt/liyang15/Project/eval_set_engage/repliqa/repliqa_pdfs"
)
DEFAULT_BASE_URL = "http://127.0.0.1:9380"
SUPPORTED_SUFFIXES = {
    ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx",
    ".txt", ".md", ".html", ".htm", ".csv", ".json", ".xml",
    ".jpg", ".jpeg", ".png", ".bmp", ".tiff", ".gif",
    ".wav", ".mp3", ".aac", ".flac",
    ".mp4", ".avi", ".mov", ".mkv",
    ".eml", ".msg", ".epub",
}
DEFAULT_EMBEDDING_MODEL = "Qwen/Qwen3-Embedding-0.6B@SILICONFLOW"
CONFIGURED_CHAT_MODEL = "deepseek-ai/DeepSeek-V3.2@SILICONFLOW"
CONFIGURED_RERANK_MODEL = "BAAI/bge-reranker-v2-m3@SILICONFLOW"
DEFAULT_COMPOSE_DIR = "/home/mnt/zhangkejun/ragflow/docker"
DEFAULT_COMPOSE_PROJECT = "ragflow_local"
DEFAULT_COMPOSE_SERVICE = "ragflow-cpu"
DEFAULT_MINERU_API_URL = "http://127.0.0.1:8886"
DONE_VALUES = {"3", "DONE", "done"}
FAIL_VALUES = {"4", "FAIL", "fail"}
RUNNING_VALUES = {"1", "RUNNING", "running"}
UNSTART_VALUES = {"0", "UNSTART", "unstart", "", None}

LOG_LINE_RE = re.compile(
    r"^[^|]+\|\s+"
    r"(?P<timestamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})\s+"
    r"(?P<level>[A-Z]+)\s+(?P<pid>\d+)\s+(?P<message>.*)$"
)
HEARTBEAT_RE = re.compile(
    r"(?P<worker>task_executor_[^\s]+) reported heartbeat: .*?\"pid\":\s*(?P<pid>\d+)"
)
TASK_BEGIN_RE = re.compile(r"handle_task begin for task (?P<task>\{.*\})$")
TASK_DONE_RE = re.compile(r"handle_task done for task (?P<task>\{.*\})$")
PROGRESS_RE = re.compile(
    r"set_progress\((?P<task_id>[^)]+)\).*?progress_msg: (?P<progress_msg>.*)$"
)
STAGE_RE = re.compile(
    r"(?P<clock>\d{2}:\d{2}:\d{2})\s+"
    r"(?:(?P<pages>Page\([^)]+\)):\s+)?"
    r"(?P<stage>.*?)(?:\s+\((?P<seconds>\d+(?:\.\d+)?)s\))?$"
)
TIMING_CATEGORIES = ("parse", "embedding", "database")

# API-based stage detection via document progress_msg
_STAGE_EMBEDDING_KEYWORDS = ("tokenizer", "embedding", "embed")


def now_local() -> dt.datetime:
    return dt.datetime.now().astimezone()


def ts() -> str:
    return now_local().strftime("%Y%m%d-%H%M%S")


def fmt_duration(seconds: float) -> str:
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def human_size(n: int) -> str:
    size = float(n)
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024 or unit == "TB":
            return f"{size:.2f}{unit}"
        size /= 1024
    return f"{n}B"


def normalize_base_url(base_url: str) -> str:
    base_url = base_url.rstrip("/")
    if not base_url.endswith("/api/v1"):
        base_url += "/api/v1"
    return base_url


class RagFlowClient:
    def __init__(self, base_url: str, api_key: str, timeout: int):
        self.base_url = normalize_base_url(base_url)
        self.timeout = timeout
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update({"Authorization": f"Bearer {api_key}"})

    def _url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def _request_json(
        self,
        method: str,
        path: str,
        action: str,
        retries: int = 5,
        retry_delay: float = 5.0,
        **kwargs: Any,
    ) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(1, retries + 1):
            try:
                resp = self.session.request(method, self._url(path), **kwargs)
                return self._check_json(resp, action)
            except requests.RequestException as exc:
                last_exc = exc
                if attempt >= retries:
                    break
                print(
                    f"WARNING: {action} connection failed "
                    f"(attempt {attempt}/{retries}): {exc}; retrying in {retry_delay:.0f}s",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(retry_delay)
        raise RuntimeError(f"{action} failed after {retries} attempts: {last_exc}") from last_exc

    @staticmethod
    def _check_json(resp: requests.Response, action: str) -> dict[str, Any]:
        try:
            payload = resp.json()
        except Exception as exc:
            raise RuntimeError(
                f"{action} failed: HTTP {resp.status_code}, non-JSON response: {resp.text[:500]}"
            ) from exc
        if resp.status_code >= 400:
            raise RuntimeError(f"{action} failed: HTTP {resp.status_code}, response={payload}")
        if payload.get("code") not in (0, None):
            raise RuntimeError(f"{action} failed: response={payload}")
        return payload

    def create_dataset(
        self,
        name: str,
        embedding_model: str | None,
        chunk_method: str,
        parser_config: dict[str, Any],
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "name": name,
            "permission": "me",
            "chunk_method": chunk_method,
            "parser_config": parser_config,
        }
        if embedding_model:
            body["embedding_model"] = embedding_model
        payload = self._request_json("POST", "/datasets", "create dataset", json=body, timeout=self.timeout)
        return payload["data"]

    def list_datasets(self, page_size: int = 100) -> list[dict[str, Any]]:
        resp = self.session.get(
            self._url("/datasets"),
            params={"page": 1, "page_size": page_size},
            timeout=self.timeout,
        )
        payload = self._check_json(resp, "list datasets")
        data = payload.get("data") or {}
        if isinstance(data, list):
            return data
        return data.get("datasets") or data.get("kbs") or []

    def find_dataset_by_name(self, name: str) -> dict[str, Any] | None:
        for ds in self.list_datasets():
            if ds.get("name") == name:
                return ds
        return None

    def upload_pdf(self, dataset_id: str, pdf_path: Path) -> list[dict[str, Any]]:
        with pdf_path.open("rb") as fh:
            files = [("file", (pdf_path.name, fh, "application/pdf"))]
            resp = self.session.post(
                self._url(f"/datasets/{dataset_id}/documents"),
                files=files,
                timeout=None,
            )
        payload = self._check_json(resp, f"upload {pdf_path.name}")
        data = payload.get("data")
        if not isinstance(data, list):
            raise RuntimeError(f"upload {pdf_path.name} returned unexpected data: {payload}")
        return data

    def list_documents(self, dataset_id: str, page_size: int = 256) -> list[dict[str, Any]]:
        docs: list[dict[str, Any]] = []
        page = 1
        while True:
            resp = self.session.get(
                self._url(f"/datasets/{dataset_id}/documents"),
                params={"page": page, "page_size": page_size, "orderby": "create_time", "desc": "false"},
                timeout=self.timeout,
            )
            payload = self._check_json(resp, "list documents")
            data = payload.get("data") or {}
            page_docs = data.get("docs") or data.get("documents") or []
            docs.extend(page_docs)
            if len(page_docs) < page_size:
                break
            page += 1
        return docs

    def parse_documents(self, dataset_id: str, document_ids: list[str]) -> None:
        resp = self.session.post(
            self._url(f"/datasets/{dataset_id}/chunks"),
            json={"document_ids": document_ids},
            timeout=self.timeout,
        )
        self._check_json(resp, "start parsing")


def scan_files(data_dir: Path, suffixes: set[str] | None = None) -> list[Path]:
    if not data_dir.exists():
        raise FileNotFoundError(f"Data directory does not exist: {data_dir}")
    if suffixes is None:
        suffixes = SUPPORTED_SUFFIXES
    files = sorted(
        p for p in data_dir.iterdir()
        if p.is_file() and p.suffix.lower() in suffixes
    )
    if not files:
        suffix_list = ",".join(sorted(suffixes))
        raise FileNotFoundError(f"No supported files (suffixes: {suffix_list}) found in: {data_dir}")
    return files


def filter_files(files: list[Path], exclude_patterns: list[str]) -> tuple[list[Path], list[Path]]:
    if not exclude_patterns:
        return files, []
    included: list[Path] = []
    excluded: list[Path] = []
    for f in files:
        if any(fnmatch.fnmatch(f.name, pattern) for pattern in exclude_patterns):
            excluded.append(f)
        else:
            included.append(f)
    if not included:
        raise FileNotFoundError(f"All files were excluded by patterns: {exclude_patterns}")
    return included, excluded


def check_mineru_api(api_url: str, timeout: int = 10) -> tuple[bool, str]:
    """Verify the MinerU API endpoint is reachable and healthy."""
    try:
        resp = requests.get(
            f"{api_url.rstrip('/')}/openapi.json",
            timeout=timeout,
        )
        resp.raise_for_status()
        return True, f"MinerU API reachable at {api_url}"
    except requests.ConnectionError:
        return False, f"MinerU API not reachable at {api_url}: connection refused"
    except requests.Timeout:
        return False, f"MinerU API not reachable at {api_url}: timeout after {timeout}s"
    except Exception as exc:
        return False, f"MinerU API not reachable at {api_url}: {exc}"


def build_mineru_parser_ext(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "mineru_parse_method": args.mineru_parse_method,
        "mineru_formula_enable": args.mineru_formula_enable,
        "mineru_table_enable": args.mineru_table_enable,
        "mineru_lang": args.mineru_lang,
    }


def default_parser_config(pdf_parser: str, task_page_size: int, mineru_ext: dict[str, Any] | None = None) -> dict[str, Any]:
    # RAGFlow's built-in dataset parser recognizes `layout_recognize`.
    # DeepDOC is the default. MinerU requires a configured MinerU model/API service in RAGFlow.
    layout = "MinerU" if pdf_parser.lower() == "mineru" else "DeepDOC"
    config = {
        "chunk_token_num": 512,
        "delimiter": "\n",
        "layout_recognize": layout,
        "task_page_size": task_page_size,
        "html4excel": False,
        "raptor": {"use_raptor": False},
        "graphrag": {"use_graphrag": False},
    }
    if pdf_parser.lower() == "mineru":
        config["ext"] = mineru_ext or {}
    return config


def status_summary(docs: list[dict[str, Any]]) -> dict[str, int]:
    summary = {"DONE": 0, "FAIL": 0, "RUNNING": 0, "UNSTART": 0, "OTHER": 0}
    for doc in docs:
        run = doc.get("run")
        progress = float(doc.get("progress") or 0)
        if run in DONE_VALUES or progress >= 1.0:
            summary["DONE"] += 1
        elif run in FAIL_VALUES:
            summary["FAIL"] += 1
        elif run in RUNNING_VALUES:
            summary["RUNNING"] += 1
        elif run in UNSTART_VALUES:
            summary["UNSTART"] += 1
        else:
            summary["OTHER"] += 1
    return summary


def is_terminal(doc: dict[str, Any]) -> bool:
    run = doc.get("run")
    return run in DONE_VALUES or run in FAIL_VALUES


def detect_doc_stage(doc: dict[str, Any]) -> str:
    """Detect current pipeline stage from a document's progress_msg and progress.

    Returns one of: 'queued', 'parse', 'embedding', 'ingestion', 'done', 'fail'.
    """
    run = doc.get("run")
    progress = float(doc.get("progress") or 0)
    msg = (doc.get("progress_msg") or "").lower()

    if run in DONE_VALUES or progress >= 1.0:
        if run in DONE_VALUES:
            return "done"
        return "ingestion"
    if run in FAIL_VALUES:
        return "fail"
    if run not in RUNNING_VALUES and progress == 0:
        return "queued"

    for kw in _STAGE_EMBEDDING_KEYWORDS:
        if kw in msg:
            return "embedding"

    if progress > 0:
        return "parse"
    return "queued"


def is_retryable_failure(doc: dict[str, Any]) -> bool:
    msg = (doc.get("progress_msg") or "").lower()
    retry_keywords = (
        "generate embedding error",
        "embedding error",
        "read timed out",
        "timed out",
        "timeout",
        "connection reset",
        "temporarily unavailable",
        "service unavailable",
        "mineru not found",
    )
    return any(keyword in msg for keyword in retry_keywords)


def summarize_docs(docs: list[dict[str, Any]]) -> str:
    summary = status_summary(docs)
    return (
        f"DONE={summary['DONE']} FAIL={summary['FAIL']} "
        f"RUNNING={summary['RUNNING']} UNSTART={summary['UNSTART']}"
    )


def chunked(items: list[str], size: int) -> list[list[str]]:
    if size <= 0:
        return [items]
    return [items[i:i + size] for i in range(0, len(items), size)]


def wait_for_documents(
    client: RagFlowClient,
    dataset_id: str,
    document_ids: list[str],
    poll_interval: int,
    timeout_hours: float,
    label: str,
) -> tuple[list[dict[str, Any]], bool]:
    deadline = time.monotonic() + timeout_hours * 3600
    last_summary: dict[str, int] | None = None
    while True:
        docs = client.list_documents(dataset_id)
        by_id = {d.get("id"): d for d in docs}
        final_docs = [by_id.get(doc_id, {}) for doc_id in document_ids]
        summary = status_summary(final_docs)
        if summary != last_summary:
            print(
                f"[{label} {now_local().strftime('%Y-%m-%d %H:%M:%S')}] "
                f"{summarize_docs(final_docs)}",
                flush=True,
            )
            last_summary = summary
        if all(is_terminal(doc) for doc in final_docs):
            return final_docs, False
        if time.monotonic() > deadline:
            print(f"WARNING: {label} timeout reached before terminal status.", file=sys.stderr, flush=True)
            return final_docs, True
        time.sleep(max(1, poll_interval))


def summarize_api_stage_timing(stage_events: list[dict[str, Any]]) -> dict[str, Any]:
    """Convert raw stage transition events into timing summary per category."""
    categories = {"parse": [], "embedding": [], "ingestion": []}
    for evt in stage_events:
        cat = evt.get("category")
        if cat in categories:
            categories[cat].append(evt)
    result = {}
    for cat, evts in categories.items():
        durations = [e.get("duration_seconds", 0) for e in evts if e.get("duration_seconds")]
        if durations:
            result[cat] = {
                "event_count": len(evts),
                "total_seconds": round(sum(durations), 3),
                "average_seconds": round(sum(durations) / len(durations), 3),
                "total_elapsed": fmt_duration(sum(durations)),
                "average_elapsed": fmt_duration(sum(durations) / len(durations)),
            }
        else:
            result[cat] = {"event_count": len(evts), "total_seconds": 0, "total_elapsed": "00:00:00"}
    return result


def upload_many(
    client: RagFlowClient,
    dataset_id: str,
    file_paths: list[Path],
    parallel_upload: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    uploaded_docs: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    details: list[dict[str, Any]] = []

    def worker(path: Path) -> tuple[Path, list[dict[str, Any]] | None, str | None, float]:
        started = time.monotonic()
        try:
            return path, client.upload_pdf(dataset_id, path), None, time.monotonic() - started
        except Exception as exc:
            return path, None, str(exc), time.monotonic() - started

    total = len(file_paths)
    with concurrent.futures.ThreadPoolExecutor(max_workers=parallel_upload) as pool:
        futures = [pool.submit(worker, p) for p in file_paths]
        for i, fut in enumerate(concurrent.futures.as_completed(futures), start=1):
            path, docs, err, elapsed = fut.result()
            detail = {
                "file": str(path),
                "name": path.name,
                "size_bytes": path.stat().st_size,
                "elapsed_seconds": round(elapsed, 3),
                "elapsed": fmt_duration(elapsed),
                "status": "FAIL" if err else "OK",
            }
            if err:
                print(f"[UPLOAD {i}/{total}] FAIL {path.name}: {err}", flush=True)
                failures.append({"file": str(path), "error": err})
                detail["error"] = err
            else:
                print(f"[UPLOAD {i}/{total}] OK   {path.name}", flush=True)
                uploaded_docs.extend(docs or [])
                detail["document_ids"] = [doc.get("id") for doc in docs or [] if doc.get("id")]
            details.append(detail)

    details.sort(key=lambda item: item["name"])
    return uploaded_docs, failures, details


def parse_ragflow_logs(log_text: str) -> dict[str, Any]:
    pid_to_worker: dict[str, str] = {}
    task_by_id: dict[str, dict[str, Any]] = {}
    worker_events: list[dict[str, Any]] = []
    worker_summary: dict[str, dict[str, dict[str, Any]]] = {}
    task_totals: list[dict[str, Any]] = []

    def ensure_summary(worker: str, stage: str) -> dict[str, Any]:
        worker_bucket = worker_summary.setdefault(worker, {})
        return worker_bucket.setdefault(stage, {"event_count": 0, "duration_seconds": 0.0})

    def load_task(raw: str) -> dict[str, Any] | None:
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None

    for line in log_text.splitlines():
        match = LOG_LINE_RE.match(line)
        if not match:
            continue

        timestamp = match.group("timestamp").replace(",", ".")
        pid = match.group("pid")
        message = match.group("message")

        heartbeat = HEARTBEAT_RE.search(message)
        if heartbeat:
            pid_to_worker[heartbeat.group("pid")] = heartbeat.group("worker")

        begin = TASK_BEGIN_RE.search(message)
        if begin:
            task = load_task(begin.group("task"))
            if task and task.get("id"):
                task_by_id[task["id"]] = {
                    "task_id": task.get("id"),
                    "doc_id": task.get("doc_id"),
                    "document_name": task.get("name"),
                    "from_page": task.get("from_page"),
                    "to_page": task.get("to_page"),
                    "pid": pid,
                    "worker": pid_to_worker.get(pid, f"pid-{pid}"),
                    "started_at": timestamp,
                }
            continue

        done = TASK_DONE_RE.search(message)
        if done:
            task = load_task(done.group("task"))
            task_id = task.get("id") if task else None
            meta = task_by_id.get(task_id or "", {})
            if task_id:
                task_totals.append(
                    {
                        "task_id": task_id,
                        "doc_id": (task or {}).get("doc_id") or meta.get("doc_id"),
                        "document_name": (task or {}).get("name") or meta.get("document_name"),
                        "from_page": (task or {}).get("from_page") or meta.get("from_page"),
                        "to_page": (task or {}).get("to_page") or meta.get("to_page"),
                        "pid": pid,
                        "worker": pid_to_worker.get(pid, meta.get("worker", f"pid-{pid}")),
                        "started_at": meta.get("started_at"),
                        "finished_at": timestamp,
                    }
                )
            continue

        progress = PROGRESS_RE.search(message)
        if not progress:
            continue

        task_id = progress.group("task_id")
        progress_msg = progress.group("progress_msg").strip()
        stage_match = STAGE_RE.search(progress_msg)
        if not stage_match:
            continue

        meta = task_by_id.get(task_id, {})
        worker = pid_to_worker.get(pid, meta.get("worker", f"pid-{pid}"))
        stage = stage_match.group("stage").strip()
        seconds_raw = stage_match.group("seconds")
        seconds = float(seconds_raw) if seconds_raw else None
        event = {
            "timestamp": timestamp,
            "pid": pid,
            "worker": worker,
            "task_id": task_id,
            "doc_id": meta.get("doc_id"),
            "document_name": meta.get("document_name"),
            "from_page": meta.get("from_page"),
            "to_page": meta.get("to_page"),
            "pages": stage_match.group("pages"),
            "stage": stage,
            "duration_seconds": seconds,
            "progress_msg": progress_msg,
        }
        worker_events.append(event)
        bucket = ensure_summary(worker, stage)
        bucket["event_count"] += 1
        if seconds is not None:
            bucket["duration_seconds"] = round(bucket["duration_seconds"] + seconds, 3)

    return {
        "pid_to_worker": pid_to_worker,
        "task_count_seen": len(task_by_id),
        "task_totals": task_totals,
        "worker_stage_events": worker_events,
        "worker_stage_summary": worker_summary,
    }


def collect_worker_timing_from_docker_logs(
    compose_dir: Path,
    compose_project: str,
    service_name: str,
    since: dt.datetime,
    until: dt.datetime,
) -> dict[str, Any]:
    cmd = [
        "docker",
        "compose",
        "-p",
        compose_project,
        "-f",
        "docker-compose.yml",
        "logs",
        "--no-color",
        "--since",
        since.isoformat(),
        "--until",
        until.isoformat(),
        service_name,
    ]
    completed = subprocess.run(
        cmd,
        cwd=compose_dir,
        text=True,
        capture_output=True,
        timeout=600,
        check=False,
    )
    result: dict[str, Any] = {
        "command": cmd,
        "compose_dir": str(compose_dir),
        "returncode": completed.returncode,
        "stderr": completed.stderr[-4000:],
        "log_bytes": len(completed.stdout.encode("utf-8")),
    }
    if completed.returncode != 0:
        result["error"] = "docker compose logs failed"
        return result
    result.update(parse_ragflow_logs(completed.stdout))
    return result


def timing_bucket() -> dict[str, Any]:
    return {
        "event_count": 0,
        "duration_event_count": 0,
        "total_seconds": 0.0,
        "average_seconds": None,
        "total_elapsed": None,
        "average_elapsed": None,
    }


def classify_stage(stage: str) -> str | None:
    text = stage.lower()
    if "embedding" in text:
        return "embedding"
    if "indexing" in text or "index" in text or "database" in text:
        return "database"
    if (
        "ocr" in text
        or "layout" in text
        or "table" in text
        or "text merged" in text
        or "finish parsing" in text
        or "start to parse" in text
        or "processing" in text
    ):
        return "parse"
    return None


def finalize_timing_bucket(bucket: dict[str, Any]) -> None:
    bucket["total_seconds"] = round(bucket["total_seconds"], 3)
    if bucket["duration_event_count"]:
        bucket["average_seconds"] = round(bucket["total_seconds"] / bucket["duration_event_count"], 3)
        bucket["average_elapsed"] = fmt_duration(bucket["average_seconds"])
    bucket["total_elapsed"] = fmt_duration(bucket["total_seconds"])


def summarize_worker_timing(worker_timing: dict[str, Any] | None) -> dict[str, Any] | None:
    if not worker_timing:
        return None
    if worker_timing.get("error"):
        return {
            "error": worker_timing.get("error"),
            "returncode": worker_timing.get("returncode"),
            "stderr": worker_timing.get("stderr"),
        }

    overall = {category: timing_bucket() for category in TIMING_CATEGORIES}
    per_worker: dict[str, dict[str, dict[str, Any]]] = {}
    events = worker_timing.get("worker_stage_events") or []

    for event in events:
        category = classify_stage(str(event.get("stage") or ""))
        if not category:
            continue

        worker = str(event.get("worker") or "unknown")
        worker_categories = per_worker.setdefault(
            worker,
            {name: timing_bucket() for name in TIMING_CATEGORIES},
        )

        for bucket in (overall[category], worker_categories[category]):
            bucket["event_count"] += 1
            seconds = event.get("duration_seconds")
            if seconds is not None:
                bucket["duration_event_count"] += 1
                bucket["total_seconds"] += float(seconds)

    for bucket in overall.values():
        finalize_timing_bucket(bucket)
    for worker_categories in per_worker.values():
        for bucket in worker_categories.values():
            finalize_timing_bucket(bucket)

    return {
        "task_count_seen": worker_timing.get("task_count_seen", 0),
        "worker_count_seen": len(worker_timing.get("pid_to_worker") or {}),
        "overall": overall,
        "per_worker": per_worker,
    }


def summarize_upload_timing(
    upload_details: list[dict[str, Any]],
    started_at: dt.datetime,
    finished_at: dt.datetime,
    elapsed_seconds: float,
) -> dict[str, Any]:
    ok = [item for item in upload_details if item.get("status") == "OK"]
    failed = [item for item in upload_details if item.get("status") != "OK"]
    total_file_seconds = sum(float(item.get("elapsed_seconds") or 0) for item in upload_details)
    total_bytes = sum(int(item.get("size_bytes") or 0) for item in upload_details)
    largest_files = sorted(upload_details, key=lambda item: int(item.get("size_bytes") or 0), reverse=True)[:10]
    slowest_files = sorted(upload_details, key=lambda item: float(item.get("elapsed_seconds") or 0), reverse=True)[:10]
    return {
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "wall_seconds": round(elapsed_seconds, 3),
        "wall_elapsed": fmt_duration(elapsed_seconds),
        "sum_file_seconds": round(total_file_seconds, 3),
        "sum_file_elapsed": fmt_duration(total_file_seconds),
        "file_count": len(upload_details),
        "ok_count": len(ok),
        "fail_count": len(failed),
        "total_size_bytes": total_bytes,
        "average_wall_seconds_per_file": round(elapsed_seconds / len(upload_details), 3) if upload_details else None,
        "average_file_seconds": round(total_file_seconds / len(upload_details), 3) if upload_details else None,
        "throughput_bytes_per_second": round(total_bytes / elapsed_seconds, 3) if elapsed_seconds > 0 else None,
        "slowest_files": slowest_files,
        "largest_files": largest_files,
    }


def build_phase_timing_analysis(
    upload_summary: dict[str, Any],
    worker_summary: dict[str, Any] | None,
    api_stage_summary: dict[str, Any] | None,
    parse_started_at: dt.datetime | None,
    parse_finished_at: dt.datetime | None,
    parse_elapsed: float | None,
    file_count: int,
) -> dict[str, Any]:
    # Build per-phase wall timing from API stage detection
    api_parse_sec = api_stage_summary.get("parse", {}).get("total_seconds", 0) if api_stage_summary else 0
    api_embed_sec = api_stage_summary.get("embedding", {}).get("total_seconds", 0) if api_stage_summary else 0
    api_ingest_sec = api_stage_summary.get("ingestion", {}).get("total_seconds", 0) if api_stage_summary else 0

    phases: dict[str, Any] = {
        "upload": upload_summary,
        "parse": {
            "started_at": parse_started_at.isoformat() if parse_started_at else None,
            "finished_at": parse_finished_at.isoformat() if parse_finished_at else None,
            "wall_seconds": round(parse_elapsed, 3) if parse_elapsed is not None else None,
            "wall_elapsed": fmt_duration(parse_elapsed) if parse_elapsed is not None else None,
            "average_wall_seconds_per_file": round(parse_elapsed / file_count, 3) if parse_elapsed is not None and file_count else None,
            "api_timing": api_stage_summary.get("parse") if api_stage_summary else None,
        },
        "embedding": {
            "api_timing": api_stage_summary.get("embedding") if api_stage_summary else None,
            "wall_seconds": round(api_embed_sec, 3) if api_embed_sec else None,
            "wall_elapsed": fmt_duration(api_embed_sec) if api_embed_sec else None,
        },
        "database": {
            "api_timing": api_stage_summary.get("ingestion") if api_stage_summary else None,
            "wall_seconds": round(api_ingest_sec, 3) if api_ingest_sec else None,
            "wall_elapsed": fmt_duration(api_ingest_sec) if api_ingest_sec else None,
        },
    }

    # Docker worker timing (optional, for comparison)
    if worker_summary and not worker_summary.get("error"):
        phases["worker_timing"] = {
            "task_count_seen": worker_summary.get("task_count_seen", 0),
            "worker_count_seen": worker_summary.get("worker_count_seen", 0),
            "overall": worker_summary.get("overall", {}),
        }
    elif worker_summary:
        phases["worker_timing_error"] = worker_summary

    return phases


def main() -> int:
    parser = argparse.ArgumentParser(description="Import local PDFs into RAGFlow and time parsing.")
    parser.add_argument("--api-key", default=os.getenv("RAGFLOW_API_KEY"), help="RAGFlow API key. Can also use env RAGFLOW_API_KEY.")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="RAGFlow API base URL. Default: %(default)s")
    parser.add_argument("--data-dir", default=DEFAULT_DATA_DIR, help="Directory containing PDF files.")
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="Exclude PDF filename pattern. Can be repeated, for example --exclude '13003-*.pdf'.",
    )
    parser.add_argument("--dataset-id", help="Use an existing dataset ID instead of creating a new dataset.")
    parser.add_argument("--dataset-name", help="Dataset name when creating/reusing by name. Default: timestamped benchmark name.")
    parser.add_argument("--reuse-dataset", action="store_true", help="If dataset-name exists, reuse it instead of creating a new one.")
    parser.add_argument(
        "--embedding-model",
        default=DEFAULT_EMBEDDING_MODEL,
        help='Embedding model for a newly created dataset. Default: "%(default)s".',
    )
    parser.add_argument("--pdf-parser", choices=["deepdoc", "mineru"], default="deepdoc", help="PDF parser setting for new dataset.")
    parser.add_argument(
        "--mineru-api-url",
        default=DEFAULT_MINERU_API_URL,
        help="MinerU API server URL for connectivity check. Default: %(default)s",
    )
    parser.add_argument(
        "--skip-mineru-check",
        action="store_true",
        help="Skip MinerU API connectivity check.",
    )
    parser.add_argument(
        "--mineru-parse-method",
        choices=["auto", "txt", "ocr"],
        default="auto",
        help="MinerU PDF parsing mode. Only used when --pdf-parser=mineru.",
    )
    parser.add_argument(
        "--mineru-lang",
        default="English",
        help="MinerU OCR language. Only used when --pdf-parser=mineru.",
    )
    parser.add_argument(
        "--mineru-formula-enable",
        dest="mineru_formula_enable",
        action="store_true",
        help="Enable MinerU formula recognition. Only used when --pdf-parser=mineru.",
    )
    parser.add_argument(
        "--mineru-no-formula",
        dest="mineru_formula_enable",
        action="store_false",
        help="Disable MinerU formula recognition. Only used when --pdf-parser=mineru.",
    )
    parser.add_argument(
        "--mineru-table-enable",
        dest="mineru_table_enable",
        action="store_true",
        help="Enable MinerU table recognition. Only used when --pdf-parser=mineru.",
    )
    parser.add_argument(
        "--mineru-no-table",
        dest="mineru_table_enable",
        action="store_false",
        help="Disable MinerU table recognition. Only used when --pdf-parser=mineru.",
    )
    parser.add_argument("--chunk-method", default="naive", help="RAGFlow chunk method for new dataset.")
    parser.add_argument("--task-page-size", type=int, default=12, help="RAGFlow parser task_page_size for PDFs.")
    parser.add_argument("--parallel-upload", type=int, default=4, help="Concurrent PDF uploads.")
    parser.add_argument(
        "--parse-batch-size",
        type=int,
        default=0,
        help="Trigger parsing in batches of this many documents. 0 means parse all documents at once.",
    )
    parser.add_argument(
        "--parse-batch-delay",
        type=float,
        default=0.0,
        help="Seconds to wait between parse batches.",
    )
    parser.add_argument("--poll-interval", type=int, default=5, help="Polling interval in seconds (min 1). Default: %(default)s")
    parser.add_argument("--timeout-hours", type=float, default=48, help="Maximum wait time for parsing.")
    parser.add_argument(
        "--retry-failed-doc-rounds",
        type=int,
        default=0,
        help="Retry failed documents this many times before giving up.",
    )
    parser.add_argument(
        "--retry-failed-doc-delay",
        type=float,
        default=10.0,
        help="Seconds to wait before each failed-document retry round.",
    )
    parser.add_argument(
        "--retry-failed-doc-timeout-hours",
        type=float,
        default=6.0,
        help="Timeout for each failed-document retry round.",
    )
    parser.add_argument(
        "--ignore-failed-documents",
        action="store_true",
        help="Do not fail the script if some documents still fail or remain unfinished.",
    )
    parser.add_argument("--no-parse", action="store_true", help="Upload only; do not start parsing.")
    parser.add_argument("--docker-log-timing", action="store_true", help="Collect supplementary worker/stage timing from Docker logs (requires docker access).")
    parser.add_argument(
        "--suffix",
        action="append",
        default=[],
        help="File suffix to include (e.g., '.pdf', '.txt'). Can be repeated. Default: all supported types.",
    )
    parser.add_argument("--compose-dir", default=DEFAULT_COMPOSE_DIR, help="RAGFlow docker compose directory.")
    parser.add_argument("--compose-project", default=DEFAULT_COMPOSE_PROJECT, help="Docker Compose project name.")
    parser.add_argument("--compose-service", default=DEFAULT_COMPOSE_SERVICE, help="RAGFlow compose service name.")
    parser.add_argument("--verbose-report", action="store_true", help="Include raw document objects and raw worker timing events in the JSON report.")
    parser.add_argument("--report", help="Report JSON path. Default: /home/mnt/zhangkejun/ragflow_import_report_<timestamp>.json")
    parser.set_defaults(mineru_formula_enable=True, mineru_table_enable=True)
    args = parser.parse_args()

    if not args.api_key:
        print("ERROR: --api-key is required, or set env RAGFLOW_API_KEY.", file=sys.stderr)
        return 2

    data_dir = Path(args.data_dir)
    target_suffixes = set(args.suffix) if args.suffix else SUPPORTED_SUFFIXES
    all_files = scan_files(data_dir, suffixes=target_suffixes)
    files, excluded_files = filter_files(all_files, args.exclude)
    total_bytes = sum(p.stat().st_size for p in files)
    print(f"Data directory: {data_dir}")
    print(f"File count: {len(files)}")
    if excluded_files:
        print(f"Excluded file count: {len(excluded_files)}")
        for p in excluded_files:
            print(f"  x {p.name} ({human_size(p.stat().st_size)})")
    print(f"Total size: {human_size(total_bytes)}")
    print(f"Dataset embedding model: {args.embedding_model}")
    if args.pdf_parser == "mineru":
        print(
            "MinerU parser options: "
            f"method={args.mineru_parse_method}, "
            f"lang={args.mineru_lang}, "
            f"formula_enable={args.mineru_formula_enable}, "
            f"table_enable={args.mineru_table_enable}"
        )
        if not args.skip_mineru_check:
            ok, msg = check_mineru_api(args.mineru_api_url)
            print(f"MinerU API check: {msg}")
            if not ok:
                print("ERROR: MinerU API is not available. Ensure the mineru-adapter service is running.", file=sys.stderr)
                print("  docker compose -f /home/mnt/zhangkejun/ragflow/docker/docker-compose.yml --profile mineru up -d mineru-adapter", file=sys.stderr)
                print("  Or use --skip-mineru-check to bypass this check.", file=sys.stderr)
                return 4
    print(f"Configured chat model in RAGFlow UI: {CONFIGURED_CHAT_MODEL}")
    print(f"Configured rerank model in RAGFlow UI: {CONFIGURED_RERANK_MODEL}")
    for p in files:
        print(f"  - {p.name} ({human_size(p.stat().st_size)})")

    client = RagFlowClient(args.base_url, args.api_key, timeout=120)
    dataset_name = args.dataset_name or f"城-benchmark-{ts()}"

    if args.dataset_id:
        dataset_id = args.dataset_id
        print(f"Using existing dataset_id: {dataset_id}")
    else:
        existing = client.find_dataset_by_name(dataset_name) if args.reuse_dataset else None
        if existing:
            dataset_id = existing["id"]
            print(f"Reusing dataset: {dataset_name} ({dataset_id})")
        else:
            mineru_ext = build_mineru_parser_ext(args) if args.pdf_parser == "mineru" else None
            parser_config = default_parser_config(args.pdf_parser, args.task_page_size, mineru_ext)
            print(f"Creating dataset: {dataset_name}")
            print(f"Parser config: {json.dumps(parser_config, ensure_ascii=False)}")
            dataset = client.create_dataset(
                name=dataset_name,
                embedding_model=args.embedding_model,
                chunk_method=args.chunk_method,
                parser_config=parser_config,
            )
            dataset_id = dataset["id"]
            print(f"Created dataset_id: {dataset_id}")

    report_path = Path(args.report or f"/home/mnt/zhangkejun/ragflow_import_report_{ts()}.json")
    total_start = time.monotonic()
    upload_started_at = now_local()
    upload_start = time.monotonic()

    uploaded_docs, upload_failures, upload_details = upload_many(client, dataset_id, files, max(1, args.parallel_upload))
    upload_end = time.monotonic()
    upload_finished_at = now_local()
    upload_elapsed_seconds = upload_end - upload_start
    upload_summary = summarize_upload_timing(
        upload_details=upload_details,
        started_at=upload_started_at,
        finished_at=upload_finished_at,
        elapsed_seconds=upload_elapsed_seconds,
    )

    # Prefer exact document IDs returned by upload to avoid matching older failed
    # documents when RAGFlow renames retries to "(1)", "(2)", etc.
    uploaded_doc_ids = [
        doc.get("id") for doc in uploaded_docs
        if isinstance(doc, dict) and doc.get("id")
    ]

    # Use the server-side document list as source of truth.
    docs = client.list_documents(dataset_id)
    by_id = {d.get("id"): d for d in docs if d.get("id")}
    file_names = {p.name for p in files}
    if uploaded_doc_ids:
        target_docs = [by_id[doc_id] for doc_id in uploaded_doc_ids if doc_id in by_id]
    else:
        target_docs = [d for d in docs if d.get("name") in file_names]
    document_ids = [d["id"] for d in target_docs if d.get("id")]

    print(f"Server documents matched to input files: {len(target_docs)}")
    if uploaded_doc_ids:
        missing_ids = [doc_id for doc_id in uploaded_doc_ids if doc_id not in by_id]
        if missing_ids:
            print(f"WARNING: {len(missing_ids)} uploaded document IDs are missing from server listing:")
            for doc_id in missing_ids:
                print(f"  - {doc_id}")
    elif len(target_docs) != len(files):
        missing = sorted(file_names - {d.get("name") for d in target_docs})
        print(f"WARNING: {len(missing)} files are not present as documents after upload:")
        for name in missing:
            print(f"  - {name}")

    parse_started_at = None
    parse_finished_at = None
    parse_elapsed = None
    final_docs = target_docs
    api_stage_events: list[dict[str, Any]] = []
    parse_timed_out = False

    if args.no_parse:
        print("Upload completed. --no-parse was set, so parsing was not started.")
    else:
        if not document_ids:
            print("ERROR: no document IDs available to parse.", file=sys.stderr)
            return 3

        parse_started_at = now_local()
        parse_start = time.monotonic()
        batches = chunked(document_ids, max(0, args.parse_batch_size))
        print(
            f"Starting parse for {len(document_ids)} documents at {parse_started_at.isoformat()} "
            f"in {len(batches)} batch(es)",
            flush=True,
        )

        # Per-document stage tracking for API-based timing
        doc_stage: dict[str, str] = {did: "queued" for did in document_ids}
        stage_enter_times: dict[str, float] = {}
        stage_leave_times: dict[str, float] = {}
        doc_last_msg_len: dict[str, int] = {did: 0 for did in document_ids}
        api_stage_events: list[dict[str, Any]] = []

        deadline = parse_start + args.timeout_hours * 3600
        parse_timed_out = False
        for batch_index, batch_ids in enumerate(batches, start=1):
            if time.monotonic() > deadline:
                parse_timed_out = True
                print("WARNING: timeout reached before starting the next parse batch.", file=sys.stderr, flush=True)
                break

            print(
                f"Starting parse batch {batch_index}/{len(batches)} with {len(batch_ids)} document(s)",
                flush=True,
            )
            client.parse_documents(dataset_id, batch_ids)

            batch_label = f"POLL batch {batch_index}/{len(batches)}"
            last_summary = None
            while True:
                docs = client.list_documents(dataset_id)
                by_id = {d.get('id'): d for d in docs}
                batch_docs = [by_id.get(doc_id, {}) for doc_id in batch_ids]
                final_docs = [by_id.get(doc_id, {}) for doc_id in document_ids]
                now_ts = time.monotonic()

                stage_counts: dict[str, int] = {}
                new_log_lines: list[str] = []
                for d in batch_docs:
                    did = d.get("id")
                    if not did:
                        continue
                    new_stage = detect_doc_stage(d)
                    if new_stage not in stage_enter_times and new_stage not in ("queued",):
                        stage_enter_times[new_stage] = now_ts
                    old_stage = doc_stage.get(did, "queued")
                    if new_stage != old_stage:
                        doc_stage[did] = new_stage
                        api_stage_events.append({
                            "doc_id": did,
                            "document_name": d.get("name"),
                            "category": new_stage if new_stage in ("parse", "embedding", "ingestion") else "other",
                            "from_stage": old_stage,
                            "to_stage": new_stage,
                            "timestamp": now_local().isoformat(),
                            "progress": float(d.get("progress") or 0),
                        })
                    stage_counts[new_stage] = stage_counts.get(new_stage, 0) + 1
                    msg = d.get("progress_msg") or ""
                    prev_len = doc_last_msg_len.get(did, 0)
                    if len(msg) > prev_len:
                        new_lines = msg[prev_len:].strip()
                        if new_lines:
                            new_log_lines.extend(new_lines.split("\n")[:3])
                        doc_last_msg_len[did] = len(msg)

                for s in ("parse", "embedding", "ingestion"):
                    if s not in stage_leave_times and s in stage_enter_times and stage_counts.get(s, 0) == 0:
                        stage_leave_times[s] = now_ts
                for evt in api_stage_events:
                    if evt.get("duration_seconds") is None:
                        cat = evt.get("category")
                        leave = stage_leave_times.get(cat)
                        if leave is not None:
                            evt["duration_seconds"] = round(leave - stage_enter_times.get(cat, now_ts), 3)

                summary = status_summary(batch_docs)
                if summary != last_summary:
                    stage_parts = []
                    for s in ("queued", "parse", "embedding", "ingestion"):
                        c = stage_counts.get(s, 0)
                        if c:
                            stage_parts.append(f"{s}={c}")
                    print(
                        f"[{batch_label} {now_local().strftime('%Y-%m-%d %H:%M:%S')}] "
                        f"DONE={summary['DONE']} FAIL={summary['FAIL']} "
                        f"RUNNING={summary['RUNNING']} UNSTART={summary['UNSTART']}",
                        flush=True,
                    )
                    if stage_parts:
                        print(f"        Stages: {' | '.join(stage_parts)}", flush=True)
                    for line in new_log_lines[:3]:
                        if line.strip():
                            print(f"        | {line.strip()[:120]}", flush=True)
                    last_summary = summary

                if all(is_terminal(doc) for doc in batch_docs):
                    break
                if time.monotonic() > deadline:
                    parse_timed_out = True
                    print("WARNING: timeout reached before all documents reached terminal status.", file=sys.stderr, flush=True)
                    break
                time.sleep(max(1, args.poll_interval))

            if parse_timed_out:
                break
            if args.parse_batch_delay > 0 and batch_index < len(batches):
                time.sleep(args.parse_batch_delay)

        parse_finished_at = now_local()
        parse_elapsed = time.monotonic() - parse_start
        for s in ("parse", "embedding", "ingestion"):
            if s in stage_enter_times and s not in stage_leave_times:
                stage_leave_times[s] = time.monotonic()

    total_elapsed = time.monotonic() - total_start
    retry_rounds: list[dict[str, Any]] = []
    if args.retry_failed_doc_rounds > 0 and not args.no_parse:
        for round_idx in range(1, args.retry_failed_doc_rounds + 1):
            retryable_docs = [
                d for d in final_docs
                if d.get("id") and d.get("run") in FAIL_VALUES and is_retryable_failure(d)
            ]
            if not retryable_docs:
                break
            retry_ids = [str(d["id"]) for d in retryable_docs]
            retry_names = [str(d.get("name") or d["id"]) for d in retryable_docs]
            print(
                f"Retry round {round_idx}: retrying {len(retry_ids)} failed document(s): "
                + ", ".join(retry_names[:10]),
                flush=True,
            )
            if args.retry_failed_doc_delay > 0:
                time.sleep(args.retry_failed_doc_delay)
            client.parse_documents(dataset_id, retry_ids)
            retried_docs, retry_timed_out = wait_for_documents(
                client=client,
                dataset_id=dataset_id,
                document_ids=retry_ids,
                poll_interval=args.poll_interval,
                timeout_hours=args.retry_failed_doc_timeout_hours,
                label=f"RETRY {round_idx}",
            )
            by_id = {d.get("id"): d for d in client.list_documents(dataset_id)}
            final_docs = [by_id.get(doc_id, {}) for doc_id in document_ids]
            retry_rounds.append(
                {
                    "round": round_idx,
                    "document_ids": retry_ids,
                    "document_names": retry_names,
                    "timed_out": retry_timed_out,
                    "summary": status_summary(retried_docs),
                }
            )

    final_summary = status_summary(final_docs)
    failed_docs = [
        {
            "id": d.get("id"),
            "name": d.get("name"),
            "run": d.get("run"),
            "progress": d.get("progress"),
            "progress_msg": d.get("progress_msg"),
            "retryable": is_retryable_failure(d),
        }
        for d in final_docs
        if d.get("run") in FAIL_VALUES
    ]
    unfinished_docs = [
        {
            "id": d.get("id"),
            "name": d.get("name"),
            "run": d.get("run"),
            "progress": d.get("progress"),
            "progress_msg": d.get("progress_msg"),
        }
        for d in final_docs
        if d.get("run") not in DONE_VALUES and d.get("run") not in FAIL_VALUES
    ]

    # Build API-based stage timing summary
    api_stage_summary = summarize_api_stage_timing(api_stage_events) if api_stage_events else None

    worker_timing = None
    timing_summary = None
    if not args.no_parse and args.docker_log_timing and parse_started_at and parse_finished_at:
        print("Collecting worker/stage timing from Docker logs...", flush=True)
        worker_timing = collect_worker_timing_from_docker_logs(
            compose_dir=Path(args.compose_dir),
            compose_project=args.compose_project,
            service_name=args.compose_service,
            since=parse_started_at - dt.timedelta(seconds=5),
            until=parse_finished_at + dt.timedelta(seconds=5),
        )
        timing_summary = summarize_worker_timing(worker_timing)

    phase_timing_analysis = build_phase_timing_analysis(
        upload_summary=upload_summary,
        worker_summary=timing_summary,
        api_stage_summary=api_stage_summary,
        parse_started_at=parse_started_at,
        parse_finished_at=parse_finished_at,
        parse_elapsed=parse_elapsed,
        file_count=len(files),
    )

    report = {
        "dataset": {
            "id": dataset_id,
            "name": dataset_name,
        },
        "input": {
            "data_dir": str(data_dir),
            "file_count": len(files),
            "total_size_bytes": total_bytes,
            "excluded_file_count": len(excluded_files),
            "excluded_files": [{"name": p.name, "size_bytes": p.stat().st_size} for p in excluded_files],
        },
        "settings": {
            "parallel_upload": args.parallel_upload,
            "pdf_parser_requested": args.pdf_parser,
            "chunk_method": args.chunk_method,
            "task_page_size": args.task_page_size,
            "embedding_model": args.embedding_model,
            "mineru": build_mineru_parser_ext(args) if args.pdf_parser == "mineru" else None,
        },
        "result": {
            "total_seconds": round(total_elapsed, 3),
            "total_elapsed": fmt_duration(total_elapsed),
            "uploaded_document_count": len(uploaded_docs),
            "server_matched_document_count": len(target_docs),
            "final_summary": final_summary,
            "parse_timed_out": parse_timed_out,
            "upload_failures": upload_failures,
            "failed_documents": failed_docs,
            "unfinished_documents": unfinished_docs,
            "retry_rounds": retry_rounds,
        },
        "phase_timing_analysis": phase_timing_analysis,
    }
    if args.verbose_report:
        report["documents"] = final_docs
        report["worker_timing_raw"] = worker_timing
        report["upload_details"] = upload_details

    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n=== RESULT ===")
    print(f"Dataset: {dataset_name} ({dataset_id})")
    print(f"File count: {len(files)}")
    print(f"Upload elapsed: {phase_timing_analysis['upload']['wall_elapsed']}")
    print(f"Parse (upload+parse+embed+ingest) wall: {report['result']['total_elapsed']}")
    print(f"Final summary: {final_summary}")
    print("API-based phase timing:")
    for category in ("upload", "parse", "embedding", "database"):
        phase = phase_timing_analysis.get(category) or {}
        wall = phase.get("wall_elapsed")
        api = phase.get("api_timing")
        if category == "upload":
            print(
                f"  upload: wall={phase.get('wall_elapsed')} "
                f"throughput={phase.get('throughput_bytes_per_second')}B/s "
                f"files={phase.get('file_count')}"
            )
        elif api:
            print(
                f"  {category}: {api.get('total_elapsed')} "
                f"(avg per doc: {api.get('average_elapsed')}, events: {api.get('event_count')})"
            )
        elif wall:
            print(f"  {category}: wall={wall}")
        else:
            print(f"  {category}: no timing data")
    if timing_summary:
        print("Docker worker timing (supplementary):")
        if timing_summary.get("error"):
            print(f"  unavailable: {timing_summary['error']}")
        else:
            overall = timing_summary.get("overall") or {}
            for cat in ("parse", "embedding", "database"):
                bucket = overall.get(cat) or {}
                if bucket:
                    print(f"  {cat}: {bucket.get('total_elapsed')} (events: {bucket.get('duration_event_count')})")
    print(f"\nReport: {report_path}")
    if upload_failures or failed_docs or unfinished_docs:
        if args.ignore_failed_documents:
            print(
                "WARNING: proceeding despite upload/parse failures; check report for skipped documents.",
                file=sys.stderr,
            )
            return 0
        print("Some files failed. Check the JSON report for details.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
