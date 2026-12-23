# The praxis-harness worker (`praxis-harness serve`) and the techne CLI. Bubblewrap needs user
# namespaces from the runtime: in Kubernetes hostUsers: false and a seccomp profile that allows it.
FROM python:3.13-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534 AS build
# git: praxis-runtime is a pinned Git dependency.
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir --target /opt/uv uv==0.8.22
# Into the image's own Python: Bubblewrap mounts /usr and nothing else, and sandboxed steps import
# the package too. The exact sync also removes pip.
ENV UV_PROJECT_ENVIRONMENT=/usr/local UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src src
RUN /opt/uv/bin/uv sync --locked --no-dev --no-editable --no-cache

FROM python:3.13-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534
RUN apt-get update && apt-get install -y --no-install-recommends bubblewrap && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 techne && useradd --uid 1000 --gid 1000 --create-home techne \
    && install -d -o techne -g techne -m 0700 /var/lib/praxis-harness
COPY --from=build /usr/local /usr/local
COPY profiles /usr/share/techne/profiles
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 1000:1000
WORKDIR /var/lib/praxis-harness
EXPOSE 8710
CMD ["praxis-harness", "serve", "--config", "/etc/techne/config/worker.toml"]
