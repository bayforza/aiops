# AIOps Copilot image. Runs as a non-root user with a read-only root filesystem (charts/aiops-copilot).
# Build: docker build -t <registry>/aiops-copilot:<version> .
FROM python:3.12-slim AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --prefix=/install ".[all]"

FROM python:3.12-slim
LABEL org.opencontainers.image.source="https://github.com/bayforza/aiops" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.description="Local, read-only AIOps incident copilot"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 AIOPS_CONFIG=/etc/aiops/config.yaml
COPY --from=build /install /usr/local
COPY runbooks /app/runbooks
# git: the read-only "git" collector reads recent commits from the GitOps clone the chart's init container makes.
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*'
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin aiops \
    && mkdir -p /data && chown 10001:10001 /data
WORKDIR /app
USER 10001
EXPOSE 8080
ENTRYPOINT ["aiops-copilot"]
CMD ["serve"]
