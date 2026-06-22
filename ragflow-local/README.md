# Local RAGFlow + MinerU Deployment

This folder contains a local CPU deployment for RAGFlow and MinerU.

## Start

```bash
cd /home/sensetime/liyang15/MyProject/ragflow-local
docker compose up -d --build
```

## Access

- RAGFlow Web, local: http://localhost or http://localhost:8088
- RAGFlow Web, laptop on the same network: http://10.119.24.129:8088
- RAGFlow API: http://localhost:9380
- RAGFlow Admin API: http://localhost:9381
- MinerU API docs, local: http://localhost:8001/docs
- MinerU API docs, laptop on the same network: http://10.119.24.129:8001/docs
- MinIO console: http://localhost:19001
- Elasticsearch, host bridge only: http://172.17.0.1:9200

If the server IP changes, run `hostname -I` and replace `10.119.24.129` with the current address.

If direct browser access from a laptop is blocked by network policy, open an SSH tunnel from the laptop:

```bash
ssh -N \
  -L 18088:127.0.0.1:8088 \
  -L 18001:127.0.0.1:8001 \
  liyang15@10.119.24.129
```

Then open:

- RAGFlow Web via tunnel: http://127.0.0.1:18088
- MinerU API docs via tunnel: http://127.0.0.1:18001/docs

Current temporary Cloudflare URL for RAGFlow Web:

- https://formation-consolidation-ping-realty.trycloudflare.com

This URL is backed by a `tmux` session named `ragflow-tunnel`. To stop it:

```bash
tmux kill-session -t ragflow-tunnel
```

## Verify

```bash
curl -fsS http://localhost/api/v1/system/healthz
curl -fsS http://localhost:8001/openapi.json | rg 'file_parse'
curl -sS http://10.119.24.129:8088/ | rg -o '<title>[^<]+'
```

To verify MinerU parsing end to end with the bundled smoke PDF:

```bash
curl -f -sS -m 600 -o /tmp/mineru_smoke.zip \
  -F 'files=@mineru-output/mineru_smoke.pdf;type=application/pdf' \
  -F 'lang_list=ch' \
  -F 'backend=pipeline' \
  -F 'parse_method=txt' \
  -F 'formula_enable=false' \
  -F 'table_enable=false' \
  -F 'return_md=true' \
  -F 'return_content_list=true' \
  -F 'return_images=false' \
  -F 'response_format_zip=true' \
  http://localhost:8001/file_parse

python3 - <<'PY'
import zipfile
with zipfile.ZipFile('/tmp/mineru_smoke.zip') as z:
    print('\n'.join(z.namelist()))
    for name in z.namelist():
        if name.endswith('.md'):
            print(z.read(name).decode('utf-8', errors='ignore'))
PY
```

## Notes

- MinerU runs in CPU mode because no NVIDIA GPU was detected.
- RAGFlow uses `MINERU_APISERVER=http://host.docker.internal:8001` to call MinerU.
- RAGFlow uses `host.docker.internal:9200` for Elasticsearch because this host's Docker bridge timed out on direct `es01:9200` container traffic.
- The first MinerU parse can be slow because models may be downloaded on demand.
- Persistent data is stored in Docker volumes; logs and MinerU output are in this folder.
