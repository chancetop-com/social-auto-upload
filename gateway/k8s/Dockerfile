# syntax=docker/dockerfile:1
# ============================================================
# Gateway application layer.
#
# DEPS_IMAGE must name the dependencies image built by
# k8s/Dockerfile.deps (a local tag for build-local.sh, a digest-pinned ACR
# reference for build-gateway.sh). Only the project itself is reinstalled here,
# so application source changes never invalidate the dependency cache.
#
# The dependency image carries its own copy of /build (source, build/lib and an
# egg-info directory for dependency images built before the build tree was
# cleaned). That directory is deleted before the fresh source is copied:
# COPY merges directories and setuptools reuses a stale build/lib, so modules,
# alembic migrations and entry points deleted or renamed since the dependency
# image was built would otherwise survive and be packaged by the reinstall.
#
# The standalone multi-stage gateway/Dockerfile remains the self-contained
# local-verification image; keep its runtime contract in sync.
# ============================================================
ARG DEPS_IMAGE
FROM ${DEPS_IMAGE}

ARG SOURCE_REVISION

ENV PATH="/opt/gateway/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN rm -rf /build && mkdir -p /build
WORKDIR /build
COPY pyproject.toml ./
COPY sau_gateway ./sau_gateway

RUN /opt/gateway/bin/pip install --no-cache-dir --no-deps --force-reinstall . \
 && find /opt/gateway -name '__pycache__' -type d -prune -exec rm -rf {} + \
 && rm -rf /build

WORKDIR /app
USER 65532:65532
EXPOSE 8080 8081
ENTRYPOINT ["publish-task-gateway-web-api"]
CMD ["serve"]
LABEL org.opencontainers.image.revision=$SOURCE_REVISION
