# Pinned by digest (python:3.11-slim on 2026-12-23). To update, replace it with the current one:
#   docker pull python:3.11-slim && docker image inspect python:3.11-slim --format '{{index .RepoDigests 0}}'
FROM python:3.11-slim@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d

WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates && rm -rf /var/lib/apt/lists/*

# Install official prebuilt monolith CLI (supports x86_64 and aarch64); the download is
# verified against a pinned SHA-256 so a changed or tampered release asset fails the build.
ARG MONOLITH_VERSION=v2.10.1
ARG MONOLITH_SHA256_X86_64=663ca914b078e91d5a854b4a07e913c613bbbcfe8fb11a24da1a6ab23c9205df
ARG MONOLITH_SHA256_AARCH64=7f8cac6291b4015b24b964fcdf115a196abecc59e9149f7aa485175943f99997
RUN ARCH=$(uname -m) && \
    case "${ARCH}" in \
        "x86_64") M_ARCH="x86_64"; M_SHA="${MONOLITH_SHA256_X86_64}" ;; \
        "aarch64"|"arm64") M_ARCH="aarch64"; M_SHA="${MONOLITH_SHA256_AARCH64}" ;; \
        *) echo "Unsupported architecture: ${ARCH}"; exit 1 ;; \
    esac && \
    curl -fsSL -o /usr/local/bin/monolith "https://github.com/Y2Z/monolith/releases/download/${MONOLITH_VERSION}/monolith-gnu-linux-${M_ARCH}" && \
    echo "${M_SHA}  /usr/local/bin/monolith" | sha256sum -c - && \
    chmod 755 /usr/local/bin/monolith

# The bot runs as an unprivileged user. entrypoint.sh starts as root only to fix the owner of
# the mounted data and account directories (older releases ran as root), then drops to this user.
RUN useradd --uid 10001 --user-group --create-home --home-dir /home/app --shell /usr/sbin/nologin app && \
    mkdir -p /home/app/.config/webpreview /app/data && \
    chown -R app:app /home/app /app/data && \
    chmod 755 /home/app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN chmod 755 /app/entrypoint.sh

ENV DC_DB_DIR=/app/data
ENV DB_PATH=/app/data/webpreview.db
ENV HOME=/home/app
ENV PYTHONDONTWRITEBYTECODE=1
VOLUME /app/data

ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["python", "-u", "bot.py", "serve"]
