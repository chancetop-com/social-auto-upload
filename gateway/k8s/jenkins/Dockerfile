ARG PYTHON_IMAGE=python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1
FROM ${PYTHON_IMAGE} AS package
COPY wheelhouse /wheelhouse
RUN python -m venv /opt/gateway \
 && /opt/gateway/bin/python -m pip install --no-cache-dir --no-index --find-links=/wheelhouse publish-task-gateway-web-api \
 && /opt/gateway/bin/python -m pip check

FROM ${PYTHON_IMAGE}
ENV PATH="/opt/gateway/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
COPY --from=package /opt/gateway /opt/gateway
WORKDIR /app
USER 65532:65532
EXPOSE 8080 8081
ENTRYPOINT ["publish-task-gateway-web-api"]
CMD ["serve"]
