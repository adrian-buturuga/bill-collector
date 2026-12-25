# check=skip=SecretsUsedInArgOrEnv
# Skipped because it takes BILL_COLLECTOR_KEY_FILE, which is a path, for a secret.

# Both base images are pinned by digest; the tag beside it says what the digest is.
FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv

FROM python:3.13-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534 AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_NO_CACHE=1
WORKDIR /build
COPY pyproject.toml uv.lock README.md LICENSE ./
# Exactly the locked versions, checked by hash. --locked fails if the lock file is out of date.
RUN UV_PROJECT_ENVIRONMENT=/opt/build uv sync --locked --only-group build \
 && UV_PROJECT_ENVIRONMENT=/opt/bill-collector \
    uv sync --locked --no-default-groups --no-install-project --compile-bytecode
COPY src ./src
# With the locked build tools, so nothing else is downloaded here.
RUN uv build --wheel --offline --no-build-isolation --python /opt/build/bin/python \
 && uv pip install --python /opt/bill-collector/bin/python --offline --no-deps \
    --compile-bytecode dist/*.whl

FROM python:3.13-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534
# Nothing is installed in a running container.
RUN python -m pip uninstall --yes --quiet --root-user-action=ignore pip \
 && rm -r /usr/local/lib/python3.13/ensurepip \
 && groupadd --gid 10001 app \
 && useradd --uid 10001 --gid app --no-create-home --home-dir /nonexistent \
    --shell /usr/sbin/nologin app \
 && install --directory --owner=app --group=app --mode=0700 /data
COPY --from=build /opt/bill-collector /opt/bill-collector
# The address is that of the container. Who can reach it depends on how its port is published;
# compose.yaml publishes it on this computer only. The key is a mounted file, never a variable.
ENV PATH=/opt/bill-collector/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    BILL_COLLECTOR_IN_CONTAINER=true \
    BILL_COLLECTOR_DATA_DIR=/data \
    BILL_COLLECTOR_HOST=0.0.0.0 \
    BILL_COLLECTOR_KEY_FILE=/run/secrets/bill_collector_key
USER 10001:10001
WORKDIR /
VOLUME /data
EXPOSE 8080
# Starting Python for it takes more than 5 seconds on a slow computer.
HEALTHCHECK --interval=30s --timeout=15s --start-period=30s --start-interval=2s --retries=3 \
    CMD ["python", "-m", "bill_collector.healthcheck"]
ENTRYPOINT ["bill-collector"]
CMD ["serve"]
