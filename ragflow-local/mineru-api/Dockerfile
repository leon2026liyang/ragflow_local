FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_HTTP_TIMEOUT=200 \
    UV_HTTP_RETRIES=3 \
    MINERU_MODEL_SOURCE=modelscope

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
      curl \
      fonts-noto-cjk \
      libgl1 \
      libglib2.0-0 \
      libgomp1 \
      poppler-utils \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --upgrade pip setuptools wheel \
      -i https://pypi.tuna.tsinghua.edu.cn/simple \
      --extra-index-url https://pypi.org/simple \
    && pip install \
      torch==2.12.0+cpu \
      torchvision==0.27.0+cpu \
      --index-url https://download.pytorch.org/whl/cpu \
    && pip install "mineru[core]" \
      -i https://pypi.tuna.tsinghua.edu.cn/simple \
      --extra-index-url https://pypi.org/simple

WORKDIR /workspace
EXPOSE 8000

CMD ["mineru-api", "--host", "0.0.0.0", "--port", "8000"]
