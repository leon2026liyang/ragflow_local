#!/usr/bin/env python3
"""
Run a question benchmark against a RAGFlow chat and record answers.

Default input:
  /home/mnt/zhangkejun/dataset/问题集100题.xlsx

Outputs are written to /home/mnt/zhangkejun/ragflow/ragflow_result_output by default:
  - ragflow_qa_answers_<timestamp>.csv
  - ragflow_qa_answers_<timestamp>.xlsx
  - ragflow_qa_answers_<timestamp>.jsonl
  - ragflow_qa_summary_<timestamp>.json
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import posixpath
import re
import sys
import time
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

try:
    import requests
except ImportError as exc:
    raise SystemExit("Missing dependency: requests. Install it with `pip install requests`.") from exc


DEFAULT_BASE_URL = "http://127.0.0.1:9388"
DEFAULT_QUESTION_FILE = "/home/mnt/zhangkejun/dataset/问题集.xlsx"
DEFAULT_OUTPUT_DIR = "/home/mnt/zhangkejun/ragflow/ragflow_result_output"

NS = {
    "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "rel": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "pkg_rel": "http://schemas.openxmlformats.org/package/2006/relationships",
}


def now_local() -> dt.datetime:
    return dt.datetime.now().astimezone()


def stamp() -> str:
    return now_local().strftime("%Y%m%d-%H%M%S")


def normalize_base_url(base_url: str) -> str:
    base_url = base_url.rstrip("/")
    if not base_url.endswith("/api/v1"):
        base_url += "/api/v1"
    return base_url


def cell_column_index(cell_ref: str) -> int:
    letters = re.sub(r"[^A-Z]", "", cell_ref.upper())
    value = 0
    for char in letters:
        value = value * 26 + ord(char) - ord("A") + 1
    return value - 1


def read_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    values: list[str] = []
    for item in root.findall("main:si", NS):
        values.append("".join(text.text or "" for text in item.findall(".//main:t", NS)))
    return values


def first_sheet_path(zf: zipfile.ZipFile) -> str:
    workbook = ET.fromstring(zf.read("xl/workbook.xml"))
    first_sheet = workbook.find("main:sheets/main:sheet", NS)
    if first_sheet is None:
        raise RuntimeError("No worksheet found in workbook.")
    rel_id = first_sheet.attrib.get(f"{{{NS['rel']}}}id")
    rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    for rel in rels.findall("pkg_rel:Relationship", NS):
        if rel.attrib.get("Id") == rel_id:
            target = rel.attrib["Target"]
            if target.startswith("/"):
                return target.lstrip("/")
            return posixpath.normpath(posixpath.join("xl", target))
    return "xl/worksheets/sheet1.xml"


def cell_value(cell: ET.Element, shared_strings: list[str]) -> str:
    cell_type = cell.attrib.get("t")
    if cell_type == "inlineStr":
        return "".join(text.text or "" for text in cell.findall(".//main:t", NS))
    value = cell.find("main:v", NS)
    raw = "" if value is None or value.text is None else value.text
    if cell_type == "s" and raw:
        return shared_strings[int(raw)]
    if cell_type == "b":
        return "TRUE" if raw == "1" else "FALSE"
    return raw


def read_xlsx_rows(path: Path) -> list[dict[str, str]]:
    with zipfile.ZipFile(path) as zf:
        shared_strings = read_shared_strings(zf)
        sheet_path = first_sheet_path(zf)
        root = ET.fromstring(zf.read(sheet_path))
        rows: list[list[str]] = []
        for row in root.findall(".//main:sheetData/main:row", NS):
            cells: dict[int, str] = {}
            max_col = -1
            for cell in row.findall("main:c", NS):
                idx = cell_column_index(cell.attrib.get("r", "A1"))
                cells[idx] = cell_value(cell, shared_strings)
                max_col = max(max_col, idx)
            rows.append([cells.get(i, "") for i in range(max_col + 1)])
    if not rows:
        return []
    headers = [h.strip() or f"column_{idx + 1}" for idx, h in enumerate(rows[0])]
    records: list[dict[str, str]] = []
    for row in rows[1:]:
        record = {headers[idx]: row[idx] if idx < len(row) else "" for idx in range(len(headers))}
        if any(value.strip() for value in record.values()):
            records.append(record)
    return records


class RagFlowClient:
    def __init__(self, base_url: str, api_key: str, timeout: int, max_retries: int = 6, retry_backoff: float = 2.0):
        self.base_url = normalize_base_url(base_url)
        self.timeout = timeout
        self.max_retries = max(1, max_retries)
        self.retry_backoff = max(0.1, retry_backoff)
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update({"Authorization": f"Bearer {api_key}"})

    def _url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def _request_with_retry(self, method: str, path: str, action: str, stream: bool = False, **kwargs: Any) -> requests.Response:
        last_error: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                return self.session.request(
                    method,
                    self._url(path),
                    timeout=self.timeout,
                    stream=stream,
                    **kwargs,
                )
            except requests.exceptions.RequestException as exc:
                last_error = exc
                if attempt >= self.max_retries:
                    break
                sleep_seconds = min(self.retry_backoff * attempt, 15.0)
                print(
                    f"[RETRY {attempt}/{self.max_retries}] {action} request error: {exc}; "
                    f"sleep {sleep_seconds:.1f}s and retry",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(sleep_seconds)
        raise RuntimeError(f"{action} failed after {self.max_retries} attempts: {last_error}")

    def request_json(self, method: str, path: str, action: str, **kwargs: Any) -> dict[str, Any]:
        resp = self._request_with_retry(method, path, action, **kwargs)
        try:
            payload = resp.json()
        except Exception as exc:
            raise RuntimeError(f"{action} failed: HTTP {resp.status_code}, non-JSON: {resp.text[:500]}") from exc
        if resp.status_code >= 400 or payload.get("code") not in (0, None):
            raise RuntimeError(f"{action} failed: HTTP {resp.status_code}, response={payload}")
        return payload

    def request_stream(self, method: str, path: str, action: str, **kwargs: Any) -> requests.Response:
        resp = self._request_with_retry(method, path, action, stream=True, **kwargs)
        if resp.status_code >= 400:
            raise RuntimeError(f"{action} failed: HTTP {resp.status_code}, body={resp.text[:500]}")
        return resp

    def list_datasets(self, page_size: int = 200) -> list[dict[str, Any]]:
        payload = self.request_json("GET", "/datasets", "list datasets", params={"page": 1, "page_size": page_size})
        data = payload.get("data") or {}
        return data if isinstance(data, list) else data.get("datasets", [])

    def list_chats(self, page_size: int = 200) -> list[dict[str, Any]]:
        payload = self.request_json("GET", "/chats", "list chats", params={"page": 1, "page_size": page_size})
        data = payload.get("data") or {}
        if isinstance(data, list):
            return data
        return data.get("chats") or []

    def resolve_dataset_id(self, dataset_id: str | None, dataset_name: str | None) -> str:
        if dataset_id:
            return dataset_id
        if not dataset_name:
            raise RuntimeError("Need --chat-id, or --dataset-id/--dataset-name to create a chat.")
        matches = [item for item in self.list_datasets() if item.get("name") == dataset_name]
        if not matches:
            raise RuntimeError(f"Dataset not found: {dataset_name}")
        return matches[0]["id"]

    def resolve_chat_id(self, chat_id_or_name: str | None) -> str | None:
        if not chat_id_or_name:
            return None
        if re.fullmatch(r"[0-9a-f]{32}", chat_id_or_name):
            return chat_id_or_name
        matches = [item for item in self.list_chats() if item.get("name") == chat_id_or_name]
        if not matches:
            raise RuntimeError(f"Chat not found: {chat_id_or_name}")
        return matches[0]["id"]

    def create_chat(
        self,
        name: str,
        dataset_id: str,
        top_n: int,
        similarity_threshold: float,
        llm_id: str | None = None,
        rerank_id: str | None = None,
    ) -> str:
        body = {
            "name": name,
            "dataset_ids": [dataset_id],
            "top_n": top_n,
            "similarity_threshold": similarity_threshold,
            "vector_similarity_weight": 0.3,
        }
        if llm_id:
            body["llm_id"] = llm_id
        if rerank_id:
            body["rerank_id"] = rerank_id
        payload = self.request_json("POST", "/chats", "create chat", json=body)
        return payload["data"]["id"]

    def ask(self, chat_id: str, question: str, session_id: str | None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "chat_id": chat_id,
            "messages": [{"role": "user", "content": question}],
            "stream": True,
        }
        if session_id:
            body["session_id"] = session_id
        resp = self.request_stream("POST", "/chat/completions", "chat completion", json=body)

        answer_parts: list[str] = []
        last_payload: dict[str, Any] | None = None
        for raw_line in resp.iter_lines(decode_unicode=True):
            if not raw_line:
                continue
            line = raw_line.strip()
            if not line.startswith("data:"):
                continue
            content = line[len("data:") :].strip()
            if not content:
                continue
            payload = json.loads(content)
            if payload.get("code") not in (0, None):
                raise RuntimeError(f"chat completion failed: {payload}")
            data = payload.get("data")
            if data is True:
                break
            if not isinstance(data, dict):
                continue
            piece = data.get("answer") or ""
            if piece:
                answer_parts.append(piece)
            last_payload = data

        if last_payload is None:
            return {}
        merged = dict(last_payload)
        merged["answer"] = "".join(answer_parts) if answer_parts else str(last_payload.get("answer") or "")
        return merged


def pick_question(record: dict[str, str], question_column: str) -> str:
    if question_column in record:
        return record[question_column].strip()
    lowered = {key.lower(): key for key in record}
    for candidate in ("question", "问题", "query", "prompt"):
        if candidate in lowered:
            return record[lowered[candidate]].strip()
    raise RuntimeError(f"Question column not found. Available columns: {', '.join(record.keys())}")


def compact_references(reference: Any) -> tuple[int, str]:
    if not isinstance(reference, dict):
        return 0, ""
    chunks = reference.get("chunks") or []
    doc_names: list[str] = []
    for chunk in chunks:
        name = chunk.get("doc_name") or chunk.get("document_name") or chunk.get("filename")
        if name and name not in doc_names:
            doc_names.append(str(name))
    return len(chunks), "; ".join(doc_names)


def _write_xlsx(path: Path, rows: list[dict[str, Any]], fields: list[str]) -> None:
    try:
        import openpyxl
    except ImportError:
        print("openpyxl not available, skip xlsx output", file=sys.stderr)
        return

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "QA Results"
    ws.append(fields)
    for row in rows:
        ws.append([row.get(field, "") for field in fields])
    wb.save(str(path))


def write_outputs(output_dir: Path, rows: list[dict[str, Any]], summary: dict[str, Any], run_stamp: str) -> dict[str, str]:
    output_dir.mkdir(parents=True, exist_ok=True)
    csv_path = output_dir / f"ragflow_qa_answers_{run_stamp}.csv"
    xlsx_path = output_dir / f"ragflow_qa_answers_{run_stamp}.xlsx"
    jsonl_path = output_dir / f"ragflow_qa_answers_{run_stamp}.jsonl"
    summary_path = output_dir / f"ragflow_qa_summary_{run_stamp}.json"

    fields = [
        "index",
        "status",
        "elapsed_seconds",
        "question",
        "answer",
        "ground_truth",
        "reference_doc",
        "reference_chunk_count",
        "retrieved_doc_names",
        "error",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in fields})
    _write_xlsx(xlsx_path, rows, fields)
    with jsonl_path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    return {"csv": str(csv_path), "xlsx": str(xlsx_path), "jsonl": str(jsonl_path), "summary": str(summary_path)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a RAGFlow QA benchmark from an XLSX question set.")
    parser.add_argument("--api-key", default=os.getenv("RAGFLOW_API_KEY"), help="RAGFlow API key, or env RAGFLOW_API_KEY.")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="RAGFlow API base URL. Default: %(default)s")
    parser.add_argument("--question-file", default=DEFAULT_QUESTION_FILE, help="XLSX question file.")
    parser.add_argument("--question-column", default="question", help="Question column name.")
    parser.add_argument("--chat-id", default=os.getenv("RAGFLOW_CHAT_ID"), help="Existing RAGFlow chat id.")
    parser.add_argument("--dataset-id", default=os.getenv("RAGFLOW_DATASET_ID"), help="Dataset id used to create a temporary chat when --chat-id is absent.")
    parser.add_argument("--dataset-name", default=os.getenv("RAGFLOW_DATASET_NAME"), help="Dataset name used to create a temporary chat when --chat-id is absent.")
    parser.add_argument("--chat-name", default=f"QA测试-{stamp()}", help="Temporary chat name when --chat-id is absent.")
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR, help="Output directory.")
    parser.add_argument("--limit", type=int, default=0, help="Limit question count. 0 means all.")
    parser.add_argument("--start", type=int, default=1, help="1-based question start index after header.")
    parser.add_argument("--sleep", type=float, default=0.0, help="Sleep seconds between questions.")
    parser.add_argument("--timeout", type=int, default=300, help="HTTP timeout seconds.")
    parser.add_argument("--top-n", type=int, default=6, help="Chat retrieval top_n when creating chat.")
    parser.add_argument("--similarity-threshold", type=float, default=0.1, help="Chat similarity threshold when creating chat.")
    parser.add_argument("--llm-id", default=os.getenv("RAGFLOW_LLM_ID"), help="Explicit chat llm_id for newly created chats.")
    parser.add_argument("--rerank-id", default=os.getenv("RAGFLOW_RERANK_ID"), help="Explicit rerank_id for newly created chats.")
    parser.add_argument("--reuse-session", action="store_true", help="Reuse a single session. Default creates an independent session per question.")
    args = parser.parse_args()

    if not args.api_key:
        print("ERROR: --api-key is required, or set RAGFLOW_API_KEY.", file=sys.stderr)
        return 2

    question_file = Path(args.question_file)
    records = read_xlsx_rows(question_file)
    if args.start > 1:
        records = records[args.start - 1 :]
    if args.limit > 0:
        records = records[: args.limit]
    if not records:
        print(f"ERROR: no questions found in {question_file}", file=sys.stderr)
        return 2

    client = RagFlowClient(args.base_url, args.api_key, args.timeout)
    chat_id = client.resolve_chat_id(args.chat_id)
    dataset_id = None
    if not chat_id:
        dataset_id = client.resolve_dataset_id(args.dataset_id, args.dataset_name)
        chat_id = client.create_chat(
            args.chat_name,
            dataset_id,
            args.top_n,
            args.similarity_threshold,
            llm_id=args.llm_id,
            rerank_id=args.rerank_id,
        )
        print(f"Created chat: {args.chat_name} ({chat_id}) for dataset {dataset_id}")
    else:
        print(f"Using chat: {chat_id}")

    run_stamp = stamp()
    started_at = now_local()
    rows: list[dict[str, Any]] = []
    success = 0
    failed = 0
    latencies: list[float] = []
    session_id: str | None = None

    for idx, record in enumerate(records, 1):
        question = pick_question(record, args.question_column)
        row: dict[str, Any] = {
            "index": idx,
            "question": question,
            "ground_truth": record.get("ground_truth", ""),
            "reference_context": record.get("reference_context", ""),
            "reference_doc": record.get("reference_doc", ""),
        }
        begin = time.monotonic()
        try:
            data = client.ask(chat_id, question, session_id if args.reuse_session else None)
            elapsed = time.monotonic() - begin
            answer = data.get("answer", "")
            reference = data.get("reference", {})
            chunk_count, doc_names = compact_references(reference)
            session_id = data.get("session_id") or session_id
            row.update(
                {
                    "status": "OK",
                    "answer": answer,
                    "elapsed_seconds": round(elapsed, 3),
                    "reference_chunk_count": chunk_count,
                    "retrieved_doc_names": doc_names,
                    "raw_response": data,
                }
            )
            success += 1
            latencies.append(elapsed)
            print(f"[{idx}/{len(records)}] OK {elapsed:.2f}s {question[:60]}", flush=True)
        except Exception as exc:
            elapsed = time.monotonic() - begin
            row.update({"status": "FAIL", "answer": "", "elapsed_seconds": round(elapsed, 3), "error": str(exc)})
            failed += 1
            print(f"[{idx}/{len(records)}] FAIL {question[:60]}: {exc}", file=sys.stderr, flush=True)
        rows.append(row)
        if args.sleep > 0 and idx < len(records):
            time.sleep(args.sleep)

    finished_at = now_local()
    total_seconds = (finished_at - started_at).total_seconds()
    summary = {
        "question_file": str(question_file),
        "base_url": args.base_url,
        "chat_id": chat_id,
        "dataset_id": dataset_id or args.dataset_id,
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "total_seconds": round(total_seconds, 3),
        "question_count": len(records),
        "success": success,
        "failed": failed,
        "avg_latency_seconds": round(sum(latencies) / len(latencies), 3) if latencies else None,
        "min_latency_seconds": round(min(latencies), 3) if latencies else None,
        "max_latency_seconds": round(max(latencies), 3) if latencies else None,
    }
    paths = write_outputs(Path(args.output_dir), rows, summary, run_stamp)

    print("\n=== RESULT ===")
    print(f"Questions: {len(records)}")
    print(f"Success: {success}")
    print(f"Failed: {failed}")
    print(f"Average latency: {summary['avg_latency_seconds']}s")
    print(f"CSV: {paths['csv']}")
    print(f"XLSX: {paths['xlsx']}")
    print(f"JSONL: {paths['jsonl']}")
    print(f"Summary: {paths['summary']}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
