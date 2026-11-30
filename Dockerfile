FROM python:3.11-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONUNBUFFERED=1
ENV DISPLAY=:99

RUN apt-get update -qq && \
    apt-get install -y --no-install-recommends \
        ca-certificates \
        chromium \
        chromium-driver \
        fonts-liberation \
        git \
        procps \
        xvfb && \
    rm -rf /var/lib/apt/lists/*

RUN python -m pip install --no-cache-dir --upgrade pip && \
    python -m pip install --no-cache-dir \
        selenium==4.18.1 \
        undetected-chromedriver==3.5.5 \
        setuptools>=69.0.0 \
        PyNaCl==1.5.0

WORKDIR /app
CMD ["bash"]
