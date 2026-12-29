# ACR builds all stages together. Local builds may supply a cached deps target.
ARG PYTHON_IMAGE=python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1
ARG DEPS_IMAGE=deps

FROM ${PYTHON_IMAGE} AS deps
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
COPY pyproject.toml requirements.lock ./
RUN python -m venv /opt/gateway \
 && python -c 'import tomllib; print(*tomllib.load(open("pyproject.toml", "rb"))["project"]["dependencies"], sep="\n")' > /tmp/requirements.txt \
 && /opt/gateway/bin/pip install --no-cache-dir -c requirements.lock -r /tmp/requirements.txt

FROM ${DEPS_IMAGE} AS package
WORKDIR /build
COPY sau_gateway ./sau_gateway
RUN /opt/gateway/bin/pip install --no-cache-dir --no-deps . \
 && /opt/gateway/bin/pip check \
 && find /opt/gateway -name '__pycache__' -type d -prune -exec rm -rf {} +

FROM ${PYTHON_IMAGE} AS runtime
ARG SOURCE_REVISION
ENV PATH="/opt/gateway/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
COPY --from=package /opt/gateway /opt/gateway
WORKDIR /app
USER 65532:65532
EXPOSE 8080 8081
ENTRYPOINT ["publish-task-gateway-web-api"]
CMD ["serve"]
LABEL org.opencontainers.image.revision=$SOURCE_REVISION
