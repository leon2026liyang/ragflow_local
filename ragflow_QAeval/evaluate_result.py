# -*- coding: utf-8 -*-
"""
Evaluate QA accuracy by comparing answers against ground truth using an LLM judge.

Usage:
  python evaluate_result.py --input qa_answers.csv --output 评测结果.xlsx
  python evaluate_result.py  # uses defaults from ragflow_result_output/
"""

import argparse
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import pandas as pd
from openai import OpenAI

# ====================== 配置 ======================
MAX_RETRY = 3
PARALLEL_WORKERS = 5

API_KEY = "none"
BASE_URL = "http://10.119.21.177:8000/v1/"
MODEL = "lazyllm"

DEFAULT_OUTPUT_DIR = "/home/mnt/zhangkejun/ragflow/ragflow_result_output"


def get_accuracy(item, api_key, base_url, model):
    client = OpenAI(api_key=api_key, base_url=base_url)

    question = item["question"]
    answer = item["answer"]
    ground_truth = item["ground_truth"]

    prompt = """
【任务：严格答案准确率评分】
【全局唯一规则，所有样本统一标准，禁止松紧不一致】
本评分仅基于**事实性内容匹配度**，不考量语言流畅性、表述风格、逻辑连贯性等非事实维度，具体分级标准如下：
1.0 = 答案与标准答案核心信息完全一致
0.8 = 答案正确，仅表述不同
0.6 = 答案主体正确，少量细节缺失
0.4 = 答案部分正确，关键信息有缺失
0.2 = 答案沾边，但核心错误
0.0 = 完全错误、答非所问

【输出强制要求】
- 只输出 0.0、0.2、0.4、0.6、0.8、1.0 其中一个浮点数
- 不输出任何文字、标点、空格、解释
- 全程保持统一评分尺度，不产生漂移

【问题】
{question}

【标准答案】
{ground_truth}

【待评估答案】
{answer}

【分数】
""".strip()

    for retry in range(MAX_RETRY):
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt.format(
                    question=question,
                    answer=answer,
                    ground_truth=ground_truth
                )}],
                temperature=0.0,
                seed=42,
                top_p=1.0,
            )

            score_str = resp.choices[0].message.content.strip()
            score = float(score_str)
            score = max(0.0, min(1.0, score))

            item["accuracy"] = score
            return item

        except Exception as e:
            time.sleep(1)

    item["accuracy"] = 0.0
    return item


def main():
    parser = argparse.ArgumentParser(description="Evaluate QA answers using an LLM judge.")
    parser.add_argument("--input", "-i", default=None,
                        help="CSV or XLSX file with columns: question, answer, ground_truth. "
                             "Default: latest ragflow_qa_answers_*.csv in ragflow_result_output/")
    parser.add_argument("--output", "-o", default=None,
                        help="Output xlsx path. Default: ragflow_result_output/评测结果.xlsx")
    parser.add_argument("--api-key", default=API_KEY)
    parser.add_argument("--base-url", default=BASE_URL)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--workers", type=int, default=PARALLEL_WORKERS)
    args = parser.parse_args()

    os.makedirs(DEFAULT_OUTPUT_DIR, exist_ok=True)

    # Resolve input file
    input_path = args.input
    if input_path is None:
        # Find latest ragflow_qa_answers_*.csv in output dir
        if os.path.isdir(DEFAULT_OUTPUT_DIR):
            candidates = sorted(
                [f for f in os.listdir(DEFAULT_OUTPUT_DIR)
                 if f.startswith("ragflow_qa_answers_") and f.endswith(".csv")],
                reverse=True,
            )
            if candidates:
                input_path = os.path.join(DEFAULT_OUTPUT_DIR, candidates[0])
                print(f"Auto-detected input: {input_path}")
        if input_path is None:
            print("ERROR: no input file specified and no qa answers found in output dir.", file=__import__("sys").stderr)
            return 2

    # Resolve output file
    output_path = args.output
    if output_path is None:
        output_path = os.path.join(DEFAULT_OUTPUT_DIR, "评测结果.xlsx")

    # Read input
    if input_path.endswith(".csv"):
        df_raw = pd.read_csv(input_path, encoding="utf-8-sig")
    else:
        df_raw = pd.read_excel(input_path)
    data = df_raw.to_dict("records")

    # Ensure required columns
    missing = [col for col in ("question", "answer", "ground_truth") if col not in df_raw.columns]
    if missing:
        print(f"ERROR: input file missing columns: {missing}", file=__import__("sys").stderr)
        print(f"Available columns: {list(df_raw.columns)}", file=__import__("sys").stderr)
        return 2

    total = len(data)
    print(f"开始并行评估，并发数: {args.workers}，总任务数: {total}")

    results = []
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = [
            executor.submit(get_accuracy, item, args.api_key, args.base_url, args.model)
            for item in data
        ]
        for i, future in enumerate(as_completed(futures)):
            res = future.result()
            results.append(res)
            print(f"完成 {i+1}/{total} | 得分: {res['accuracy']:.2f} | {str(res['question'])[:40]}")

    df = pd.DataFrame(results)
    print("\n" + "=" * 60)
    print(f"最终平均准确率: {df['accuracy'].mean():.3f}")
    print("=" * 60)

    df.to_excel(output_path, index=False)
    print(f"结果已保存为 {output_path}")


if __name__ == "__main__":
    raise SystemExit(main())
