FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates tar xvfb \
    && rm -rf /var/lib/apt/lists/*

# 安装 sing-box >= 1.12.0 以原生支持 AnyTLS
ARG SINGBOX_VERSION=1.12.12
RUN ARCH=$(dpkg --print-architecture) && \
    curl -fL "https://github.com/SagerNet/sing-box/releases/download/v${SINGBOX_VERSION}/sing-box-${SINGBOX_VERSION}-linux-${ARCH}.tar.gz" -o /tmp/sb.tar.gz && \
    tar -xzf /tmp/sb.tar.gz -C /tmp && \
    mv /tmp/sing-box-${SINGBOX_VERSION}-linux-${ARCH}/sing-box /usr/local/bin/sing-box && \
    chmod +x /usr/local/bin/sing-box && \
    rm -rf /tmp/sb.tar.gz /tmp/sing-box-*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && \
    patchright install chromium && \
    patchright install-deps chromium

COPY . .

# 每 10~12 小时随机间隔执行一次，虚拟屏幕分辨率设为 1920x1080 以兼容所有视口
CMD ["sh", "-c", "while true; do xvfb-run -a --server-args='-screen 0 1920x1080x24' python -u main.py; SLEEP_SEC=$((36000 + RANDOM % 7200)); echo \"休眠 ${SLEEP_SEC} 秒...\"; sleep ${SLEEP_SEC}; done"]
