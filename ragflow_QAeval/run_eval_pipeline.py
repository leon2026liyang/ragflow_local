#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pandas as pd


@dataclass
class DatasetConfig:
    source_name: str
    source_dir: Path
    question_file: Path
    pdf_dir: Path


def now_stamp() -> str:
    return dt.datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")


def sanitize_name(name: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z._-]+", "_", name).strip("._-")
    return cleaned or "dataset"


def find_dataset_configs(eval_root: Path) -> list[DatasetConfig]:
    configs: list[DatasetConfig] = []
    for child in sorted(p for p in eval_root.iterdir() if p.is_dir()):
        xlsx_files = sorted(
            p for p in child.rglob("*")
            if p.is_file() and p.suffix.lower() in {".xlsx", ".xls"} and not p.name.startswith("~$")
        )
        if len(xlsx_files) != 1:
            raise RuntimeError(f"{child.name}: expected exactly one xlsx/xls file, found {len(xlsx_files)}")

        pdf_dirs: list[tuple[int, int, Path]] = []
        for maybe_dir in sorted(p for p in child.rglob("*") if p.is_dir()):
            pdf_count = sum(1 for p in maybe_dir.iterdir() if p.is_file() and p.suffix.lower() == ".pdf")
            if pdf_count:
                depth = len(maybe_dir.relative_to(child).parts)
                pdf_dirs.append((pdf_count, -depth, maybe_dir))
        if not pdf_dirs:
            raise RuntimeError(f"{child.name}: no directory with pdf files found")

        pdf_dirs.sort(key=lambda item: (-item[0], -item[1], str(item[2])))
        configs.append(
            DatasetConfig(
                source_name=child.name,
                source_dir=child,
                question_file=xlsx_files[0],
                pdf_dir=pdf_dirs[0][2],
            )
        )
    return configs


def parse_reference_doc_names(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, float) and pd.isna(value):
        return []
    text = str(value).strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except Exception:
        try:
            parsed = ast.literal_eval(text)
        except Exception:
            parsed = text
    if isinstance(parsed, list):
        return [str(item).strip() for item in parsed if str(item).strip()]
    if isinstance(parsed, str) and parsed.strip():
        return [parsed.strip()]
    return []


def build_smoke_input(config: DatasetConfig, output_root: Path, question_limit: int, doc_limit: int) -> DatasetConfig:
    df = pd.read_excel(config.question_file)
    if df.empty:
        raise RuntimeError(f"{config.source_name}: question file is empty")
    df = df.head(max(1, question_limit)).copy()

    smoke_root = output_root / "_smoke_inputs" / config.source_name / now_stamp()
    smoke_root.mkdir(parents=True, exist_ok=True)
    smoke_xlsx = smoke_root / config.question_file.name
    smoke_pdf_dir = smoke_root / "pdfs"
    smoke_pdf_dir.mkdir(parents=True, exist_ok=True)

    wanted_names: list[str] = []
    if "reference_doc" in df.columns:
        for value in df["reference_doc"].tolist():
            for name in parse_reference_doc_names(value):
                if name not in wanted_names:
                    wanted_names.append(name)
    if not wanted_names:
        wanted_names = [p.name for p in sorted(config.pdf_dir.glob("*.pdf"))[: max(1, doc_limit)]]
    wanted_names = wanted_names[: max(1, doc_limit)]

    copied = 0
    for name in wanted_names:
        src = config.pdf_dir / name
        if src.exists():
            shutil.copy2(src, smoke_pdf_dir / src.name)
            copied += 1
    if copied == 0:
        raise RuntimeError(f"{config.source_name}: failed to prepare smoke pdf subset")

    df.to_excel(smoke_xlsx, index=False)
    return DatasetConfig(
        source_name=f"{config.source_name}_smoke",
        source_dir=smoke_root,
        question_file=smoke_xlsx,
        pdf_dir=smoke_pdf_dir,
    )


def run_cmd(cmd: list[str], log_path: Path, env: dict[str, str]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8") as log_fh:
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
        )
        assert process.stdout is not None
        for line in process.stdout:
            sys.stdout.write(line)
            log_fh.write(line)
        ret = process.wait()
    if ret != 0:
        raise subprocess.CalledProcessError(ret, cmd)


def read_json(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def latest_file(directory: Path, pattern: str) -> Path:
    matches = sorted(directory.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    if not matches:
        raise RuntimeError(f"No file matched {pattern} in {directory}")
    return matches[0]


def collect_retry_file_paths(import_report: dict) -> list[Path]:
    failures = import_report.get("result", {}).get("upload_failures") or []
    retry_paths: list[Path] = []
    for item in failures:
        file_value = item.get("file")
        if not file_value:
            continue
        path = Path(str(file_value))
        if path.exists():
            retry_paths.append(path)
    return retry_paths


def prepare_retry_dir(paths: list[Path], retry_root: Path) -> Path:
    retry_root.mkdir(parents=True, exist_ok=True)
    for path in paths:
        target = retry_root / path.name
        if target.exists():
            target.unlink()
        os.symlink(path, target)
    return retry_root


def verify_mineru_layout(dataset_id: str) -> str | None:
    query = (
        "select JSON_UNQUOTE(JSON_EXTRACT(parser_config,'$.layout_recognize')) "
        f"from knowledgebase where id='{dataset_id}' limit 1;"
    )
    cmd = [
        "docker", "exec", "ragflow-mysql", "mysql",
        "-uroot", "-pinfini_rag_flow", "-D", "rag_flow", "-N", "-B",
        "-e", query,
    ]
    try:
        result = subprocess.run(cmd, check=True, capture_output=True, text=True)
    except Exception:
        return None
    return result.stdout.strip() or None


def run_one_dataset(
    config: DatasetConfig,
    args: argparse.Namespace,
    scripts_dir: Path,
    output_root: Path,
    env: dict[str, str],
) -> dict[str, str]:
    run_id = now_stamp()
    kb_name = sanitize_name(config.source_name if args.smoke else config.source_name)
    if args.smoke:
        smoke_base = kb_name[:-6] if kb_name.endswith("_smoke") else kb_name
        dataset_name = f"{smoke_base}_smoke_{run_id}"
    elif args.dataset_name_suffix:
        dataset_name = f"{kb_name}_{sanitize_name(args.dataset_name_suffix)}"
    else:
        dataset_name = kb_name

    run_dir = output_root / kb_name / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    import_report = run_dir / f"{dataset_name}_import_timing.json"
    import_log = run_dir / f"{dataset_name}_import.log"
    qa_log = run_dir / f"{dataset_name}_qa.log"
    eval_log = run_dir / f"{dataset_name}_eval.log"

    def build_import_cmd(data_dir: Path, report_path: Path, reuse_dataset: bool) -> list[str]:
        cmd = [
            args.python,
            str(scripts_dir / "import_ragflow_pdfs_ly.py"),
            "--api-key", args.ragflow_api_key,
            "--base-url", args.ragflow_base_url,
            "--data-dir", str(data_dir),
            "--dataset-name", dataset_name,
            "--embedding-model", args.embedding_model,
            "--pdf-parser", "mineru",
            "--mineru-api-url", args.mineru_api_url,
            "--mineru-parse-method", args.mineru_parse_method,
            "--mineru-lang", args.mineru_lang,
            "--chunk-method", args.chunk_method,
            "--task-page-size", str(args.task_page_size),
            "--parallel-upload", str(args.parallel_upload),
            "--parse-batch-size", str(args.parse_batch_size),
            "--parse-batch-delay", str(args.parse_batch_delay),
            "--poll-interval", str(args.poll_interval),
            "--timeout-hours", str(args.timeout_hours),
            "--retry-failed-doc-rounds", str(args.retry_failed_doc_rounds),
            "--retry-failed-doc-delay", str(args.retry_failed_doc_delay),
            "--retry-failed-doc-timeout-hours", str(args.retry_failed_doc_timeout_hours),
            "--compose-dir", str(args.compose_dir),
            "--compose-project", args.compose_project,
            "--compose-service", args.compose_service,
            "--report", str(report_path),
        ]
        for suffix in args.suffix:
            cmd.extend(["--suffix", suffix])
        if reuse_dataset:
            cmd.append("--reuse-dataset")
        if args.docker_log_timing:
            cmd.append("--docker-log-timing")
        if args.ignore_failed_documents:
            cmd.append("--ignore-failed-documents")
        if not args.mineru_formula_enable:
            cmd.append("--mineru-no-formula")
        if not args.mineru_table_enable:
            cmd.append("--mineru-no-table")
        return cmd

    import_reports: list[str] = []
    run_cmd(build_import_cmd(config.pdf_dir, import_report, args.reuse_dataset), import_log, env)
    import_reports.append(str(import_report))
    import_data = read_json(import_report)

    retry_round = 0
    while retry_round < args.retry_upload_rounds:
        retry_paths = collect_retry_file_paths(import_data)
        if not retry_paths:
            break
        retry_round += 1
        retry_dir = prepare_retry_dir(retry_paths, run_dir / f"_retry_upload_round_{retry_round}")
        retry_report = run_dir / f"{dataset_name}_import_retry_{retry_round}.json"
        retry_log = run_dir / f"{dataset_name}_import_retry_{retry_round}.log"
        print(
            f"Retrying upload failures round {retry_round}: {len(retry_paths)} file(s)",
            flush=True,
        )
        run_cmd(build_import_cmd(retry_dir, retry_report, True), retry_log, env)
        import_reports.append(str(retry_report))
        import_data = read_json(retry_report)

    dataset_id = str(import_data["dataset"]["id"])

    qa_cmd = [
        args.python,
        str(scripts_dir / "ragflow_qa_benchmark_ly.py"),
        "--api-key", args.ragflow_api_key,
        "--base-url", args.ragflow_base_url,
        "--question-file", str(config.question_file),
        "--question-column", args.question_column,
        "--dataset-name", dataset_name,
        "--chat-name", f"{dataset_name}_chat",
        "--output-dir", str(run_dir),
        "--timeout", str(args.qa_timeout),
        "--top-n", str(args.top_n),
        "--similarity-threshold", str(args.similarity_threshold),
    ]
    if args.chat_llm_id:
        qa_cmd.extend(["--llm-id", args.chat_llm_id])
    if args.rerank_id:
        qa_cmd.extend(["--rerank-id", args.rerank_id])
    if args.qa_limit > 0:
        qa_cmd.extend(["--limit", str(args.qa_limit)])
    if args.qa_start > 1:
        qa_cmd.extend(["--start", str(args.qa_start)])
    if args.qa_sleep > 0:
        qa_cmd.extend(["--sleep", str(args.qa_sleep)])
    if args.reuse_session:
        qa_cmd.append("--reuse-session")

    run_cmd(qa_cmd, qa_log, env)
    qa_xlsx_src = latest_file(run_dir, "ragflow_qa_answers_*.xlsx")
    qa_csv_src = latest_file(run_dir, "ragflow_qa_answers_*.csv")
    qa_summary_src = latest_file(run_dir, "ragflow_qa_summary_*.json")

    qa_xlsx = run_dir / f"{dataset_name}_qa.xlsx"
    qa_csv = run_dir / f"{dataset_name}_qa.csv"
    qa_summary = run_dir / f"{dataset_name}_qa_summary.json"
    shutil.copy2(qa_xlsx_src, qa_xlsx)
    shutil.copy2(qa_csv_src, qa_csv)
    shutil.copy2(qa_summary_src, qa_summary)

    eval_xlsx = run_dir / f"{dataset_name}_eval.xlsx"
    eval_cmd = [
        args.python,
        str(scripts_dir / "evaluate_result.py"),
        "--input", str(qa_xlsx),
        "--output", str(eval_xlsx),
        "--api-key", args.eval_api_key,
        "--base-url", args.eval_base_url,
        "--model", args.eval_model,
        "--workers", str(args.eval_workers),
    ]
    run_cmd(eval_cmd, eval_log, env)

    layout = verify_mineru_layout(dataset_id)
    summary = {
        "source_name": config.source_name,
        "dataset_name": dataset_name,
        "dataset_id": dataset_id,
        "question_file": str(config.question_file),
        "pdf_dir": str(config.pdf_dir),
        "run_dir": str(run_dir),
        "import_report": str(import_report),
        "import_reports": import_reports,
        "qa_xlsx": str(qa_xlsx),
        "qa_csv": str(qa_csv),
        "qa_summary": str(qa_summary),
        "eval_xlsx": str(eval_xlsx),
        "layout_recognize": layout or "",
    }
    summary_path = run_dir / f"{dataset_name}_run_summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def parse_args() -> argparse.Namespace:
    project_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="One-stop RAGFlow import / QA / evaluate runner.")
    parser.add_argument("--project-root", default=str(project_root))
    parser.add_argument("--eval-root", default=str(project_root / "eval_set"))
    parser.add_argument("--output-root", default=str(project_root / "QA_output"))
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--dataset", action="append", default=[], help="Dataset folder name under eval_set. Can be repeated.")
    parser.add_argument("--all", action="store_true", help="Run all dataset folders under eval_set.")
    parser.add_argument("--smoke", action="store_true", help="Run against a generated small subset.")
    parser.add_argument("--smoke-limit-questions", type=int, default=1)
    parser.add_argument("--smoke-limit-docs", type=int, default=1)
    parser.add_argument("--continue-on-error", action="store_true")
    parser.add_argument("--reuse-dataset", action="store_true")
    parser.add_argument("--dataset-name-suffix", default="")
    parser.add_argument("--retry-upload-rounds", type=int, default=2)
    parser.add_argument(
        "--suffix",
        action="append",
        default=[],
        help="File suffix to import. Can be repeated, e.g. --suffix .pdf",
    )

    parser.add_argument("--ragflow-api-key", default=os.getenv("RAGFLOW_API_KEY"))
    parser.add_argument("--ragflow-base-url", default="http://127.0.0.1:9380")
    parser.add_argument("--embedding-model", default=os.getenv("RAGFLOW_EMBEDDING_MODEL", "Qwen/Qwen3-Embedding-0.6B@SILICONFLOW"))
    parser.add_argument("--mineru-api-url", default="http://127.0.0.1:8001")
    parser.add_argument("--mineru-parse-method", choices=["auto", "txt", "ocr"], default="auto")
    parser.add_argument("--mineru-lang", default="English")
    parser.add_argument("--mineru-formula-enable", action="store_true", default=True)
    parser.add_argument("--mineru-table-enable", action="store_true", default=True)
    parser.add_argument("--chunk-method", default="naive")
    parser.add_argument("--task-page-size", type=int, default=12)
    parser.add_argument("--parallel-upload", type=int, default=4)
    parser.add_argument("--parse-batch-size", type=int, default=0)
    parser.add_argument("--parse-batch-delay", type=float, default=0.0)
    parser.add_argument("--poll-interval", type=int, default=10)
    parser.add_argument("--timeout-hours", type=float, default=48)
    parser.add_argument("--retry-failed-doc-rounds", type=int, default=0)
    parser.add_argument("--retry-failed-doc-delay", type=float, default=10.0)
    parser.add_argument("--retry-failed-doc-timeout-hours", type=float, default=6.0)
    parser.add_argument("--ignore-failed-documents", action="store_true")
    parser.add_argument("--docker-log-timing", action="store_true", default=True)
    parser.add_argument("--compose-dir", default=str(project_root / "ragflow-local"))
    parser.add_argument("--compose-project", default="ragflow-local")
    parser.add_argument("--compose-service", default="ragflow")

    parser.add_argument("--question-column", default="question")
    parser.add_argument("--qa-timeout", type=int, default=300)
    parser.add_argument("--top-n", type=int, default=6)
    parser.add_argument("--similarity-threshold", type=float, default=0.1)
    parser.add_argument("--chat-llm-id", default=os.getenv("RAGFLOW_LLM_ID", ""))
    parser.add_argument("--rerank-id", default=os.getenv("RAGFLOW_RERANK_ID", ""))
    parser.add_argument("--qa-limit", type=int, default=0)
    parser.add_argument("--qa-start", type=int, default=1)
    parser.add_argument("--qa-sleep", type=float, default=0.0)
    parser.add_argument("--reuse-session", action="store_true")

    parser.add_argument("--eval-api-key", default="none")
    parser.add_argument("--eval-base-url", default="http://10.119.21.177:8000/v1/")
    parser.add_argument("--eval-model", default="lazyllm")
    parser.add_argument("--eval-workers", type=int, default=5)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not args.ragflow_api_key:
        print("ERROR: --ragflow-api-key is required or set RAGFLOW_API_KEY.", file=sys.stderr)
        return 2

    eval_root = Path(args.eval_root)
    output_root = Path(args.output_root)
    scripts_dir = Path(__file__).resolve().parent
    configs = {cfg.source_name: cfg for cfg in find_dataset_configs(eval_root)}

    if args.all:
        selected = [configs[name] for name in sorted(configs)]
    elif args.dataset:
        missing = [name for name in args.dataset if name not in configs]
        if missing:
            raise RuntimeError(f"Unknown dataset(s): {', '.join(missing)}")
        selected = [configs[name] for name in args.dataset]
    else:
        raise RuntimeError("Use --all or specify at least one --dataset.")

    env = os.environ.copy()
    env["RAGFLOW_API_KEY"] = args.ragflow_api_key
    env["PYTHONUNBUFFERED"] = "1"

    results: list[dict[str, str]] = []
    failures: list[tuple[str, str]] = []
    for config in selected:
        current = config
        if args.smoke:
            current = build_smoke_input(config, output_root, args.smoke_limit_questions, args.smoke_limit_docs)
        print(
            f"\n=== RUN {config.source_name} ===\n"
            f"question_file={current.question_file}\n"
            f"pdf_dir={current.pdf_dir}\n",
            flush=True,
        )
        try:
            summary = run_one_dataset(current, args, scripts_dir, output_root, env)
            results.append(summary)
            print(
                f"SUCCESS {summary['source_name']} dataset_name={summary['dataset_name']} "
                f"layout_recognize={summary['layout_recognize'] or 'unknown'}",
                flush=True,
            )
        except Exception as exc:
            failures.append((config.source_name, str(exc)))
            print(f"FAIL {config.source_name}: {exc}", file=sys.stderr, flush=True)
            if not args.continue_on_error:
                break

    manifest = {
        "generated_at": dt.datetime.now().astimezone().isoformat(),
        "results": results,
        "failures": [{"dataset": name, "error": err} for name, err in failures],
    }
    manifest_path = output_root / f"pipeline_manifest_{now_stamp()}.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nManifest: {manifest_path}", flush=True)

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
