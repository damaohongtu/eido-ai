# Shared Python, Claude Code and document tooling.
ARG PYTHON_IMAGE=docker.1ms.run/python:3.12-slim
FROM ${PYTHON_IMAGE}

# apt 与 pip 都只走 HTTP/1.1；实测阿里云对该协议限速约 135KB/s，清华源约 0.8–1.1MB/s
ARG DEBIAN_MIRROR=https://mirrors.tuna.tsinghua.edu.cn
# pip 只走 HTTP/1.1，阿里云镜像对该协议限速约 140KB/s；清华源 HTTP/1.1 约 1.1MB/s
ARG PYPI_MIRROR=https://pypi.tuna.tsinghua.edu.cn/simple
RUN sed -i "s|http://deb.debian.org|${DEBIAN_MIRROR}|g" /etc/apt/sources.list.d/debian.sources

RUN apt-get -o Acquire::Retries=5 update \
    && apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
        ca-certificates \
        curl \
        fonts-dejavu-core \
        fonts-noto-cjk \
        git \
        libmagic1 \
        poppler-utils \
        telnet \
        tini \
        vim \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY backend/requirements.txt /tmp/eido-requirements.txt
RUN pip install --no-cache-dir -r /tmp/eido-requirements.txt \
    -i "${PYPI_MIRROR}" \
    --default-timeout=300 \
    && rm /tmp/eido-requirements.txt
# Expose the native CLI from the same SDK wheel used by ClaudeSDKClient.
RUN ln -sf "$(python -c 'import claude_agent_sdk,pathlib; print(pathlib.Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude")')" /usr/local/bin/claude \
    && claude --version
