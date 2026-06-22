#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime as dt
import sys
import time
from pathlib import Path

import requests


def now() -> str:
    return dt.datetime.now().astimezone().isoformat()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Repair RAGFlow documents that are DONE but have zero chunks.")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--api-key", required=True)
    parser.add_argument("--dataset-id", required=True)
    parser.add_argument("--source-dir", required=True)
    parser.add_argument("--max-rounds", type=int, default=3)
    parser.add_argument("--poll-interval", type=int, default=10)
    parser.add_argument("--doc-timeout-minutes", type=int, default=90)
    return parser.parse_args()


class Client:
    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        if not self.base_url.endswith("/api/v1"):
            self.base_url += "/api/v1"
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update({"Authorization": f"Bearer {api_key}"})

    def _url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def json(self, method: str, path: str, **kwargs) -> dict:
        resp = self.session.request(method, self._url(path), timeout=120, **kwargs)
        payload = resp.json()
        if resp.status_code >= 400 or payload.get("code") not in (0, None):
            raise RuntimeError(f"{method} {path} failed: HTTP {resp.status_code}, payload={payload}")
        return payload

    def list_documents(self, dataset_id: str) -> list[dict]:
        docs: list[dict] = []
        page = 1
        while True:
            payload = self.json("GET", f"/datasets/{dataset_id}/documents", params={"page": page, "page_size": 500})
            batch = payload.get("data", {}).get("docs") or []
            docs.extend(batch)
            if len(batch) < 500:
                return docs
            page += 1

    def delete_documents(self, dataset_id: str, ids: list[str]) -> None:
        self.json("DELETE", f"/datasets/{dataset_id}/documents", json={"ids": ids})

    def upload_pdf(self, dataset_id: str, path: Path) -> dict:
        with path.open("rb") as fh:
            files = [("file", (path.name, fh, "application/pdf"))]
            payload = self.json("POST", f"/datasets/{dataset_id}/documents", files=files)
        data = payload.get("data") or []
        if not data:
            raise RuntimeError(f"upload returned no documents for {path}")
        return data[0]

    def start_parse(self, dataset_id: str, doc_id: str) -> None:
        self.json("POST", f"/datasets/{dataset_id}/chunks", json={"document_ids": [doc_id]})


def is_done(doc: dict) -> bool:
    return str(doc.get("run")) == "DONE" or float(doc.get("progress") or 0) >= 1.0


def zero_chunk_docs(docs: list[dict]) -> list[dict]:
    return [
        doc for doc in docs
        if is_done(doc) and int(doc.get("chunk_count") or 0) == 0
    ]


def wait_until_parsed(client: Client, dataset_id: str, doc_id: str, name: str, timeout_minutes: int, poll_interval: int) -> bool:
    deadline = time.time() + timeout_minutes * 60
    while True:
        docs = {d.get("id"): d for d in client.list_documents(dataset_id)}
        current = docs.get(doc_id)
        if current is None:
            print(f"[{now()}] MISSING {name} ({doc_id})", flush=True)
            return False
        run = str(current.get("run"))
        chunk_count = int(current.get("chunk_count") or 0)
        if run == "DONE" and chunk_count > 0:
            print(f"[{now()}] DONE {name} chunks={chunk_count}", flush=True)
            return True
        if run == "DONE" and chunk_count == 0:
            print(f"[{now()}] ZERO {name} progress_msg={(current.get('progress_msg') or '')[:160]}", flush=True)
            return False
        if run == "FAIL":
            print(f"[{now()}] FAIL {name} progress_msg={(current.get('progress_msg') or '')[:160]}", flush=True)
            return False
        if time.time() > deadline:
            print(f"[{now()}] TIMEOUT {name}", flush=True)
            return False
        time.sleep(max(1, poll_interval))


def main() -> int:
    args = parse_args()
    source_dir = Path(args.source_dir)
    client = Client(args.base_url, args.api_key)

    for round_idx in range(1, args.max_rounds + 1):
        docs = client.list_documents(args.dataset_id)
        bad_docs = zero_chunk_docs(docs)
        print(f"[{now()}] round={round_idx} zero_chunk_docs={len(bad_docs)}", flush=True)
        if not bad_docs:
            return 0

        repaired = 0
        for doc in bad_docs:
            name = str(doc.get("name") or "")
            doc_id = str(doc.get("id") or "")
            src = source_dir / name
            if not src.exists():
                print(f"[{now()}] SKIP missing source file: {src}", flush=True)
                continue

            print(f"[{now()}] REPAIR start {name} old_id={doc_id}", flush=True)
            client.delete_documents(args.dataset_id, [doc_id])
            new_doc = client.upload_pdf(args.dataset_id, src)
            new_id = str(new_doc.get("id") or "")
            print(f"[{now()}] REPAIR uploaded {name} new_id={new_id}", flush=True)
            client.start_parse(args.dataset_id, new_id)
            if wait_until_parsed(client, args.dataset_id, new_id, name, args.doc_timeout_minutes, args.poll_interval):
                repaired += 1

        print(f"[{now()}] round={round_idx} repaired={repaired}", flush=True)

    remaining = zero_chunk_docs(client.list_documents(args.dataset_id))
    print(f"[{now()}] remaining_zero_chunk_docs={len(remaining)}", flush=True)
    return 1 if remaining else 0


if __name__ == "__main__":
    raise SystemExit(main())
