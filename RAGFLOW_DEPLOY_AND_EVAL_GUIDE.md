# RAGFlow 从零部署到测评操作手册

本文档从“仓库准备”开始整理，目标是让一台新机器可以从零部署 `RAGFlow + MinerU`，并完成数据集 `import -> qa -> eval` 全流程。

本文档基于当前这套实际目录与脚本：

- 项目根目录：`/home/sensetime/liyang15/MyProject`
- RAGFlow 部署目录：`/home/sensetime/liyang15/MyProject/ragflow-local`
- 评测脚本目录：`/home/sensetime/liyang15/MyProject/ragflow_QAeval`
- 数据集目录：`/home/sensetime/liyang15/MyProject/eval_set`
- 输出目录：`/home/sensetime/liyang15/MyProject/QA_output`

不包含的内容：

- Python 评测环境搭建
- 我们这次最终模型配置细节说明
- 关键代码改动原理展开
- 坑点总表和参数模板单列总结

## 1. 仓库准备

### 1.1 建议目录结构

建议统一放在同一个工作目录下，例如：

```bash
mkdir -p /home/your_user/workspace
cd /home/your_user/workspace
```

推荐结构：

```text
workspace/
├── MyProject/
│   ├── ragflow-local/
│   ├── ragflow_QAeval/
│   ├── eval_set/
│   └── QA_output/
└── optional_other_repos/
```

### 1.2 需要准备的内容

本流程最少需要三类内容：

1. `RAGFlow` 的本地部署目录
2. 评测脚本目录
3. 数据集目录

在当前环境里，这三类内容已经被整理到同一个项目下：

- `ragflow-local`
  - 保存 `docker-compose.yml`
  - 保存 MySQL 初始化 SQL
  - 保存 MinerU API Dockerfile / 构建内容
  - 保存运行日志与输出目录挂载
- `ragflow_QAeval`
  - `import_ragflow_pdfs_ly.py`
  - `ragflow_qa_benchmark_ly.py`
  - `evaluate_result.py`
  - `run_eval_pipeline.py`
- `eval_set`
  - 每个子目录对应一个数据集
  - 每个数据集目录内需要有 1 个问答表格和 1 个 PDF 目录

### 1.3 如果你要重新 clone

建议直接从原始仓库重新 `clone`，不要从旧机器手工拷目录。

先准备目录：

```bash
mkdir -p /home/your_user/workspace/MyProject
cd /home/your_user/workspace/MyProject
```

如果三部分分别是独立仓库：

```bash
git clone <RAGFLOW_LOCAL_ORIGIN_REPO> ragflow-local
git clone <RAGFLOW_QAEVAL_ORIGIN_REPO> ragflow_QAeval
git clone <EVAL_SET_ORIGIN_REPO> eval_set
mkdir -p QA_output
```

如果 `ragflow-local` 和 `ragflow_QAeval` 属于同一个总仓：

```bash
git clone <PROJECT_ORIGIN_REPO> MyProject
cd MyProject
mkdir -p QA_output
```

如果 `eval_set` 不在代码仓里，就单独同步：

```bash
rsync -avP <source_eval_set_path>/ /home/your_user/workspace/MyProject/eval_set/
```

当前这台机器上的目录不是 git 工作树，所以本文档无法自动写出原始 remote URL；上面的占位符需要替换成你们真实仓库地址。

### 1.4 仓库就绪检查

检查部署目录：

```bash
ls /home/your_user/workspace/MyProject/ragflow-local
```

至少应有：

```text
docker-compose.yml
init.sql
mineru-api
README.md
```

检查评测脚本目录：

```bash
ls /home/your_user/workspace/MyProject/ragflow_QAeval
```

至少应有：

```text
import_ragflow_pdfs_ly.py
ragflow_qa_benchmark_ly.py
evaluate_result.py
run_eval_pipeline.py
```

检查数据集目录：

```bash
find /home/your_user/workspace/MyProject/eval_set -maxdepth 2 -type d | head
```

### 1.5 数据集目录约束

`run_eval_pipeline.py` 的数据集发现逻辑要求：

1. 每个数据集必须是 `eval_set` 下的一个独立子目录
2. 每个数据集目录内必须且只能找到一个 `xlsx/xls`
3. 该目录下必须能找到一个包含 PDF 的目录

例如：

```text
eval_set/
└── cfqa/
    ├── cfqa_200cases.xlsx
    └── cfqa_pdfs/
        ├── 002626_2022.pdf
        ├── 002714_2019.pdf
        └── ...
```

不建议把说明文件、下载报告、txt 总结文件混入待导入 PDF 目录。如果无法避免，导入时应显式限制后缀，只导 `PDF`。

## 2. Docker 与 RAGFlow 基础部署

### 2.1 当前 compose 文件位置

当前实际使用的 compose 文件是：

`/home/sensetime/liyang15/MyProject/ragflow-local/docker-compose.yml`

服务包括：

- `ragflow-server`
- `ragflow-es01`
- `ragflow-mysql`
- `ragflow-redis`
- `ragflow-minio`
- `ragflow-mineru-api`

### 2.2 启动前建议

进入部署目录：

```bash
cd /home/your_user/workspace/MyProject/ragflow-local
```

建议先看一眼 compose：

```bash
sed -n '1,260p' docker-compose.yml
```

关注这些点：

- `ragflow` 是否依赖 `mysql/es01/minio/redis/mineru-api`
- `MINERU_APISERVER` 是否指向本地 MinerU
- `ES_HOST` 是否使用 `host.docker.internal`
- 端口是否与你机器现有服务冲突

### 2.3 启动服务

标准启动命令：

```bash
cd /home/your_user/workspace/MyProject/ragflow-local
docker compose up -d --build
```

如果只是普通重启，不需要重新 build：

```bash
docker compose up -d
```

### 2.4 查看容器状态

```bash
docker ps --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
```

期望看到类似：

```text
ragflow-server
ragflow-es01
ragflow-mysql
ragflow-redis
ragflow-minio
ragflow-mineru-api
```

### 2.5 健康检查

RAGFlow 健康检查：

```bash
curl -fsS http://127.0.0.1:9380/api/v1/system/healthz
```

MinerU OpenAPI 检查：

```bash
curl -fsS http://127.0.0.1:8001/openapi.json | head
```

查看容器健康状态：

```bash
docker ps --format 'table {{.Names}}\t{{.Status}}' | grep ragflow
```

如果某个容器一直不是 `healthy`，优先看该容器日志。

### 2.6 常用容器日志命令

查看 RAGFlow 主日志：

```bash
docker logs --tail 200 ragflow-server
```

实时看 RAGFlow 主日志：

```bash
docker logs -f ragflow-server
```

查看 MinerU API 日志：

```bash
docker logs --tail 200 ragflow-mineru-api
```

查看 MySQL 日志：

```bash
docker logs --tail 200 ragflow-mysql
```

### 2.7 停止与重启

停止整套服务：

```bash
cd /home/your_user/workspace/MyProject/ragflow-local
docker compose down
```

重启单个关键服务：

```bash
docker restart ragflow-server
docker restart ragflow-mineru-api
```

### 2.8 不建议随便清理的内容

不要随便执行下面这类命令，除非明确要清空环境：

```bash
docker compose down -v
docker volume rm ...
```

原因：

- 会清掉 MySQL / MinIO / ES 数据
- 已入库的知识库会丢失
- 后续只能重新导入

## 3. MinerU 解析链路部署

### 3.1 当前实际架构

当前这套使用的是本地 `MinerU`，不是云端服务。

调用链路：

1. 评测脚本调用本地 `RAGFlow API`
2. `RAGFlow` 在导入文档时调用 `MINERU_APISERVER`
3. `MINERU_APISERVER` 指向本地 `mineru-api`

当前实际目标地址是：

```text
http://host.docker.internal:8001
```

### 3.2 本地 MinerU 服务

本地 `MinerU` 由 compose 内的 `mineru-api` 服务提供。

启动：

```bash
cd /home/your_user/workspace/MyProject/ragflow-local
docker compose up -d mineru-api
```

如果是整套环境首次启动，直接：

```bash
docker compose up -d --build
```

### 3.3 如何确认当前走的是本地 MinerU

检查 compose 配置：

```bash
grep -n 'MINERU_APISERVER' /home/your_user/workspace/MyProject/ragflow-local/docker-compose.yml
```

检查 MinerU API：

```bash
curl -fsS http://127.0.0.1:8001/openapi.json | head
```

检查 RAGFlow 日志里是否出现本地调用地址：

```bash
docker logs --tail 200 ragflow-server | grep -E 'MinerU|8001|file_parse'
```

如果日志里能看到类似：

```text
invoke api: http://host.docker.internal:8001/file_parse
```

说明当前走的是本地 MinerU。

### 3.4 MinerU 端到端冒烟

可以直接拿一个 PDF 调 `file_parse`：

```bash
curl -f -sS -m 600 -o /tmp/mineru_smoke.zip \
  -F 'files=@/path/to/test.pdf;type=application/pdf' \
  -F 'lang_list=ch' \
  -F 'backend=pipeline' \
  -F 'parse_method=txt' \
  -F 'formula_enable=false' \
  -F 'table_enable=false' \
  -F 'return_md=true' \
  -F 'return_content_list=true' \
  -F 'return_images=false' \
  -F 'response_format_zip=true' \
  http://127.0.0.1:8001/file_parse
```

如果这个请求不通，后续 `RAGFlow import` 基本也不会稳定。

### 3.5 `MinerU not found` 是什么意思

这通常不是“没装 MinerU”，而是文档解析结果没被正确产出或读取。

常见伴随日志是：

```text
[ERROR]MinerU not found.
No chunk built from xxx.pdf
```

常见影响：

- 当前文档 `chunk_num=0`
- 文档导入失败或导入为空
- 后续 QA 准确率明显偏低

### 3.6 `No chunk built` 怎么理解

这表示文档虽然上传并尝试解析了，但没有生成可入库 chunk。

常见原因：

1. PDF 本身异常
2. MinerU 解析失败
3. RAGFlow 没拿到解析结果

遇到这种情况，不建议直接继续 QA/Eval，应先确认该文档是否真的有 chunk。

### 3.7 何时需要重启 MinerU

以下情况建议先重启 `ragflow-mineru-api`：

1. 多个文档连续报 `MinerU not found`
2. `curl http://127.0.0.1:8001/openapi.json` 异常
3. MinerU API 请求明显卡死
4. 大量文档出现 `No chunk built`

命令：

```bash
docker restart ragflow-mineru-api
```

如果怀疑 `RAGFlow` 也有问题，可以一起重启：

```bash
docker restart ragflow-server ragflow-mineru-api
```

## 4. 环境切换与运行上下文切换

这里的“切换环境”主要指三件事：

1. 切换目录
2. 切换服务状态
3. 切换评测目标与运行会话

### 4.1 切换到部署环境

```bash
cd /home/your_user/workspace/MyProject/ragflow-local
```

这个目录用于：

- 启停 RAGFlow
- 看 compose
- 看本地 MinerU

### 4.2 切换到评测脚本环境

```bash
cd /home/your_user/workspace/MyProject/ragflow_QAeval
```

这个目录用于：

- 跑 import
- 跑 QA
- 跑 Eval
- 看脚本

### 4.3 切换到数据集环境

```bash
cd /home/your_user/workspace/MyProject/eval_set
```

这个目录用于：

- 检查数据集结构
- 核对是否混入非 PDF
- 确认问答表和 PDF 目录是否匹配

### 4.4 切换 tmux 会话

建议所有长任务都在 `tmux` 里运行。

新建会话：

```bash
tmux new -s ragflow-run
```

退出但不杀会话：

```bash
Ctrl+b d
```

回到会话：

```bash
tmux attach -t ragflow-run
```

查看所有会话：

```bash
tmux ls
```

杀掉会话：

```bash
tmux kill-session -t ragflow-run
```

### 4.5 推荐的 tmux 使用方式

部署服务时单独一个会话：

```bash
tmux new -s ragflow-stack
```

跑大规模评测再单独一个会话：

```bash
tmux new -s eval-cfqa
```

这样服务日志与测评日志不会混在一起。

## 5. 数据集组织规范

### 5.1 标准格式

每个数据集目录推荐长这样：

```text
eval_set/
└── dataset_name/
    ├── dataset_name_200cases.xlsx
    └── dataset_name_pdfs/
        ├── a.pdf
        ├── b.pdf
        └── ...
```

### 5.2 脚本如何识别数据集

`run_eval_pipeline.py` 会：

1. 扫描 `eval_set` 下每个子目录
2. 找到唯一的 `xlsx/xls`
3. 找到包含最多 PDF 的那个目录
4. 把这个目录作为 `pdf_dir`

因此要避免：

1. 一个数据集目录里放多个 `xlsx`
2. 一个数据集目录里存在多个候选 PDF 目录但内容混乱
3. 把无关 PDF 放进数据集目录

### 5.3 为什么建议只导 PDF

我们这次已经踩过一个实际问题：数据集目录里混入了：

- `README.txt`
- `cfqa_summary.txt`
- `download_report.txt`

结果被导入脚本当作待处理文件一起上传，导致：

- 导入统计不纯
- 任务数增加
- 报告里出现无关文档
- 更难判断到底哪些目标文档完成了

因此在正式跑时建议显式加：

```bash
--suffix .pdf
```

## 6. 从零开始跑一个数据集

这一节只写实际命令，不展开 Python 环境细节。

### 6.1 最推荐的单数据集全流程命令

以 `cfqa` 为例：

```bash
cd /home/your_user/workspace/MyProject

/path/to/python ragflow_QAeval/run_eval_pipeline.py \
  --dataset cfqa \
  --output-root /home/your_user/workspace/MyProject/QA_output \
  --ragflow-api-key <YOUR_RAGFLOW_API_KEY> \
  --ragflow-base-url http://127.0.0.1:9380 \
  --embedding-model 'bgem3_emb_dense_custom@OpenAI-API-Compatible' \
  --chat-llm-id 'minimax-m27@OpenAI-API-Compatible' \
  --rerank-id 'Qwen3-Reranker-8B@OpenAI-API-Compatible' \
  --mineru-api-url http://127.0.0.1:8001 \
  --mineru-parse-method auto \
  --task-page-size 4 \
  --parallel-upload 1 \
  --parse-batch-size 1 \
  --parse-batch-delay 1 \
  --poll-interval 10 \
  --timeout-hours 24 \
  --retry-failed-doc-rounds 1 \
  --retry-failed-doc-delay 10 \
  --retry-failed-doc-timeout-hours 2 \
  --docker-log-timing \
  --suffix .pdf
```

说明：

- `--dataset cfqa`
  - 指定 `eval_set/cfqa`
- `--suffix .pdf`
  - 只导 PDF
- `--parallel-upload 1`
  - 避免导入过猛
- `--parse-batch-size 1`
  - 一个文档一个文档串行解析，稳定性更高
- `--timeout-hours 24`
  - 大数据集不要设太小

### 6.2 用 tmux 跑单数据集

推荐命令：

```bash
tmux new-session -d -s cfqa-run '
cd /home/your_user/workspace/MyProject &&
/path/to/python ragflow_QAeval/run_eval_pipeline.py \
  --dataset cfqa \
  --output-root /home/your_user/workspace/MyProject/QA_output \
  --ragflow-api-key <YOUR_RAGFLOW_API_KEY> \
  --ragflow-base-url http://127.0.0.1:9380 \
  --embedding-model "bgem3_emb_dense_custom@OpenAI-API-Compatible" \
  --chat-llm-id "minimax-m27@OpenAI-API-Compatible" \
  --rerank-id "Qwen3-Reranker-8B@OpenAI-API-Compatible" \
  --mineru-api-url http://127.0.0.1:8001 \
  --mineru-parse-method auto \
  --task-page-size 4 \
  --parallel-upload 1 \
  --parse-batch-size 1 \
  --parse-batch-delay 1 \
  --poll-interval 10 \
  --timeout-hours 24 \
  --retry-failed-doc-rounds 1 \
  --retry-failed-doc-delay 10 \
  --retry-failed-doc-timeout-hours 2 \
  --docker-log-timing \
  --suffix .pdf \
2>&1 | tee /home/your_user/workspace/MyProject/QA_output/batch_logs/cfqa_run.log'
```

### 6.3 输出结果在哪里

单数据集跑完后，结果会在：

```text
QA_output/<dataset_name>/<timestamp>/
```

例如：

```text
QA_output/cfqa/20260616-102318/
```

关键文件：

- `cfqa_import_timing.json`
- `cfqa_import.log`
- `cfqa_qa.xlsx`
- `cfqa_qa.log`
- `cfqa_eval.xlsx`
- `cfqa_eval.log`
- `cfqa_run_summary.json`

### 6.4 什么时候算“真正跑完”

至少应满足：

1. `import_timing.json` 存在
2. `qa.xlsx` 存在
3. `eval.xlsx` 存在
4. `run_summary.json` 存在
5. 日志末尾没有异常退出

## 7. 批量跑多个数据集

### 7.1 顺序批量跑

例如一次跑三个数据集：

```bash
cd /home/your_user/workspace/MyProject

/path/to/python ragflow_QAeval/run_eval_pipeline.py \
  --dataset cfqa \
  --dataset citevqa \
  --dataset induocrbench \
  --continue-on-error \
  --output-root /home/your_user/workspace/MyProject/QA_output \
  --ragflow-api-key <YOUR_RAGFLOW_API_KEY> \
  --ragflow-base-url http://127.0.0.1:9380 \
  --embedding-model 'bgem3_emb_dense_custom@OpenAI-API-Compatible' \
  --chat-llm-id 'minimax-m27@OpenAI-API-Compatible' \
  --rerank-id 'Qwen3-Reranker-8B@OpenAI-API-Compatible' \
  --mineru-api-url http://127.0.0.1:8001 \
  --mineru-parse-method auto \
  --task-page-size 4 \
  --parallel-upload 1 \
  --parse-batch-size 1 \
  --parse-batch-delay 1 \
  --poll-interval 10 \
  --timeout-hours 24 \
  --retry-failed-doc-rounds 1 \
  --retry-failed-doc-delay 10 \
  --retry-failed-doc-timeout-hours 2 \
  --docker-log-timing \
  --suffix .pdf
```

### 7.2 `--continue-on-error` 的意义

如果前一个数据集失败，后一个继续跑。

适合批量实验场景，否则前面一个数据集挂了，后面全停。

### 7.3 不建议的并发方式

不建议同时并发多个“重型 import”任务，尤其是：

- 都要走 MinerU
- 都是长 PDF
- 都是大批量年度报告

容易出现：

- 解析极慢
- timeout
- `No chunk built`
- 排查困难

### 7.4 可以并发的情况

相对安全的并发：

1. 一个数据集在做 `QA/Eval`
2. 另一个小数据集在做轻量 `import`

但即使如此，也建议先确认 RAGFlow/MinerU 负载可接受。

## 8. 监控与日志

### 8.1 最常用的三个监控入口

看评测总日志：

```bash
tail -f /home/your_user/workspace/MyProject/QA_output/batch_logs/<your_log>.log
```

看 tmux 当前窗格：

```bash
tmux capture-pane -pt <session_name> | tail -n 120
```

看 RAGFlow 服务端日志：

```bash
docker logs -f ragflow-server
```

### 8.2 看后台进程

```bash
ps -ef | grep -E 'run_eval_pipeline.py|import_ragflow_pdfs_ly.py|ragflow_qa_benchmark_ly.py|evaluate_result.py' | grep -v grep
```

### 8.3 如何看某个数据集当前目录

```bash
find /home/your_user/workspace/MyProject/QA_output/cfqa -maxdepth 2 -type f | sort
```

### 8.4 如何判断是“慢”还是“卡住”

优先看三件事：

1. `tmux` 日志是否仍有批次推进
2. `ragflow-server` heartbeat 的 `done/pending/current` 是否变化
3. 当前活跃文档是否长时间不变

如果是慢：

- 批次号还在往前走
- 偶尔有 `Indexing done` / `Task done`
- heartbeat 的 `done` 会增长

如果是卡住：

- 很长时间都在同一文档
- `done/pending/current` 长时间完全不变
- 对应进程 CPU 也几乎为 0

### 8.5 监控命令模板

实时看 tmux + 进程：

```bash
watch -n 10 "
echo '== tmux ==';
tmux ls;
echo;
echo '== workers ==';
ps -ef | grep -E 'run_eval_pipeline.py|import_ragflow_pdfs_ly.py|ragflow_qa_benchmark_ly.py|evaluate_result.py' | grep -v grep
"
```

实时看主日志：

```bash
tail -f /home/your_user/workspace/MyProject/QA_output/batch_logs/<log_name>.log
```

实时看 RAGFlow 后端：

```bash
docker logs -f ragflow-server
```

## 9. 导入阶段常见问题与排查

### 9.1 大文档非常慢

表现：

- 单个 PDF 可能解析 20 分钟到 1 小时以上
- 年报类文档尤其明显

原因：

- 页数多
- 表格复杂
- MinerU 解析耗时高
- embedding 和 indexing 本身也要时间

处理建议：

- `parse-batch-size=1`
- `parallel-upload=1`
- `timeout-hours` 设大
- 不要同时跑多个大数据集 import

### 9.2 `timeout-hours` 设太小

这是最常见问题之一。

例如 `cfqa` 曾经在 `8h` 超时后退出，结果是：

- 43 个文件只完成 26 个
- 1 个还在 RUNNING
- 16 个还没开始
- 导致只有部分导入结果，没有 QA/Eval

所以大数据集建议：

```bash
--timeout-hours 24
```

必要时更高。

### 9.3 部分导入成功，但 `import_timing.json` 不完整

这是因为脚本在当前运行结束时只写“这一轮”的完整结果。

如果中途超时退出：

- 报告里会明确写 `parse_timed_out: true`
- `unfinished_documents` 会列出没完成的文档

但它不会自动变成“完整全量成功”的报告。

如果你要求一份干净、完整的 import 报告，通常要：

1. 重建一个新的干净知识库
2. 重新做整套 import

### 9.4 混入非目标文件

如果 PDF 目录里混入：

- `README.txt`
- 汇总文本
- 下载报告

脚本默认可能也会上传它们，因为导入脚本支持多种后缀。

规避方式：

```bash
--suffix .pdf
```

### 9.5 `chunk_num=0`

这是强烈异常信号，意味着文档虽然走了一遍流程，但没有形成有效 chunk。

可能原因：

- MinerU 失败
- 文档异常
- RAGFlow 获取解析产物失败

处理方式：

1. 先确认该文档是否确实需要重传
2. 单独删除坏文档并重传
3. 如果问题普遍，重启 MinerU / RAGFlow
4. 不建议直接基于 `chunk_num=0` 的库继续 QA

## 10. QA / Eval 阶段常见问题与排查

### 10.1 `RPM limit reached`

这是问答或评测请求被上游模型限流了，不是脚本语法错误。

典型报错类似：

```text
Request was rejected due to rate limiting. Details: RPM limit reached.
```

影响：

- 当前题目失败
- 如果没有补跑，结果文件会残缺

处理方式：

1. 降低并发
2. 加 `sleep`
3. 从失败点续跑 QA

### 10.2 如何从中断点续跑 QA

`run_eval_pipeline.py` 支持把 `qa_start` 传给 QA 脚本。

例如从第 105 题开始：

```bash
/path/to/python ragflow_QAeval/run_eval_pipeline.py \
  --dataset your_dataset \
  --qa-start 105 \
  ...
```

如果只是单独跑 QA 脚本，也可以直接对 `ragflow_qa_benchmark_ly.py` 传 `--start`。

### 10.3 准确率明显偏低怎么排查

优先排三类问题：

1. 解析入库问题
2. 检索配置问题
3. 问答模型/重排模型问题

排查顺序建议：

1. 看导入是否成功，有没有 `chunk_num=0`
2. 看知识库是否真有 chunk
3. 抽样看 QA 的引用文档是否正确
4. 再看模型配置是否正确

如果导入本身就不完整，后面准确率低通常不是 Eval 脚本的问题。

## 11. 恢复、补跑与重建策略

### 11.1 什么时候可以补跑

适合补跑的情况：

1. import 已完整成功，只是 QA 中断
2. QA 已完成，只是 Eval 中断
3. 少数文档上传失败，但整体库结构正常

### 11.2 什么时候建议直接重建

以下情况更建议重建一套新库：

1. import 超时，只完成一部分
2. 报告不完整，但你需要完整 import 报告
3. 混入了错误文件类型
4. 大量 `chunk_num=0`
5. 知识库已经难以判断哪些文档是干净的

### 11.3 为什么旧库补跑不一定合适

因为：

1. 报告很难自动合并成一份完整 clean report
2. 可能引入重复文档
3. 旧失败状态会影响排查
4. 很难确认哪些结果来自哪一轮

### 11.4 推荐恢复策略

如果你更重视“结果干净可复现”，优先级应是：

1. 新建库
2. 只导目标 PDF
3. 跑完整 import
4. 再跑 QA
5. 再跑 Eval

## 12. 最终验收标准

一个数据集完整结束后，至少检查以下内容。

### 12.1 文件层面

在结果目录中应看到：

- `*_import_timing.json`
- `*_import.log`
- `*_qa.xlsx`
- `*_qa.log`
- `*_eval.xlsx`
- `*_eval.log`
- `*_run_summary.json`

### 12.2 进程层面

不应再有对应主流程进程：

```bash
ps -ef | grep -E 'run_eval_pipeline.py|import_ragflow_pdfs_ly.py|ragflow_qa_benchmark_ly.py|evaluate_result.py' | grep -v grep
```

### 12.3 服务层面

RAGFlow 应该仍然健康：

```bash
curl -fsS http://127.0.0.1:9380/api/v1/system/healthz
```

### 12.4 内容层面

要确认不是“空跑”：

1. `import_timing.json` 中 `parse_timed_out` 不是 `true`
2. `final_summary` 中没有大量 `UNSTART/RUNNING`
3. `qa.xlsx` 不是空表
4. `eval.xlsx` 确实有 200 题打分结果

## 13. 附录

### 13.1 常用路径

部署目录：

```text
/home/sensetime/liyang15/MyProject/ragflow-local
```

评测脚本：

```text
/home/sensetime/liyang15/MyProject/ragflow_QAeval
```

数据集目录：

```text
/home/sensetime/liyang15/MyProject/eval_set
```

输出目录：

```text
/home/sensetime/liyang15/MyProject/QA_output
```

### 13.2 常用命令速查

启动整套服务：

```bash
cd /home/sensetime/liyang15/MyProject/ragflow-local
docker compose up -d --build
```

看服务状态：

```bash
docker ps --format 'table {{.Names}}\t{{.Status}}'
```

看 RAGFlow 日志：

```bash
docker logs -f ragflow-server
```

看 MinerU 日志：

```bash
docker logs -f ragflow-mineru-api
```

跑单数据集：

```bash
cd /home/sensetime/liyang15/MyProject
/path/to/python ragflow_QAeval/run_eval_pipeline.py --dataset cfqa ...
```

看 tmux 会话：

```bash
tmux ls
```

看某个会话输出：

```bash
tmux capture-pane -pt <session_name> | tail -n 120
```

看批处理日志：

```bash
tail -f /home/sensetime/liyang15/MyProject/QA_output/batch_logs/<log_name>.log
```

### 13.3 常见故障排查顺序

如果“跑不动”，按这个顺序查：

1. `docker ps` 看容器是否都在
2. `curl healthz` 看 RAGFlow API 是否健康
3. `curl openapi.json` 看 MinerU API 是否健康
4. `docker logs ragflow-server` 看后端是否报错
5. `tmux capture-pane` 看前台脚本是否仍在推进
6. 看输出目录里是否已有 `import_timing.json / qa.xlsx / eval.xlsx`
