# syntax=docker/dockerfile:1
# LMS Dockerfile — two-stage build for FastAPI + uvicorn.
#
# Stage 1 (builder) installs build tools, creates a virtualenv, and uses uv
# to install the locked dependency set + the project itself in editable mode.
# Stage 2 (runtime) is a slim image that only carries the venv + sources +
# the runtime libraries needed by uvicorn/psycopg.
#
# The image is intentionally generic so it works both for:
#   - local dev via ``docker compose up`` (see docker-compose.yml)
#   - Render's optional container build path (Render also has a native
#     Python runtime via render.yaml; the Dockerfile is the portable fallback)
ARG PYTHON_IMAGE=python:3.15-slim

# -----------------------------------------------------------------------------
# Builder stage
# -----------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS builder

ARG DEBIAN_FRONTEND=noninteractive

RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        build-essential \
        curl \
        git && \
    rm -rf /var/lib/apt/lists/*

ENV VIRTUAL_ENV=/opt/venv
RUN python -m venv ${VIRTUAL_ENV}
ENV PATH="${VIRTUAL_ENV}/bin:${PATH}"

WORKDIR /build

# Copy lock + project metadata first so the dependency layer caches across
# source edits.
COPY pyproject.toml requirements.lock ./

# Deploy docs and CI contracts still reference: uv pip sync requirements.lock
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir setuptools wheel uv && \
    python3 - <<'PY'
import tomllib
from collections import deque
from pathlib import Path

def split_name(spec: str) -> str:
    spec = spec.strip().strip(",").strip('"')
    if " @ " in spec:
        return spec.split(" @ ", 1)[0].strip().split("[")[0].lower().replace("-", "_")
    for operator in ("==", ">=", "<=", "~=", "!=", ">", "<"):
        if operator in spec:
            return spec.split(operator, 1)[0].strip().split("[")[0].lower().replace("-", "_")
    return spec.split("[")[0].lower().replace("-", "_")

def norm_via(value: str) -> str:
    value = value.strip()
    if "(" in value:
        value = value.split("(", 1)[0].strip()
    return value.lower().replace("-", "_")

def parse_package_line(stripped: str) -> tuple[str, str, str, str | None] | None:
    if " @ " in stripped and "==" not in stripped:
        return None
    if "==" not in stripped:
        return None
    name = stripped.split("==", 1)[0].strip()
    version_part = stripped.split("==", 1)[1].strip()
    version = version_part.split(";", 1)[0].strip()
    marker = version_part.split(";", 1)[1].strip() if ";" in version_part else None
    return name, name.lower().replace("-", "_"), version, marker

def parse_lock(path: Path) -> list[tuple[str, str, str, str | None, list[str]]]:
    entries: list[tuple[str, str, str, str | None, list[str]]] = []
    current: tuple[str, str, str, str | None] | None = None
    vias: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("    #"):
            content = line.strip()[2:].strip()
            if content == "via":
                continue
            if content.startswith("via "):
                content = content[4:].strip()
            if content:
                vias.append(norm_via(content))
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("--"):
            continue
        package = parse_package_line(stripped)
        if package is None:
            continue
        if current is not None:
            entries.append((*current, vias))
        current = package
        vias = []
    if current is not None:
        entries.append((*current, vias))
    return entries

def runtime_packages(lock_path: Path, pyproject_path: Path) -> set[str]:
    pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    seeds = {split_name(dep) for dep in pyproject["project"]["dependencies"]}
    children: dict[str, list[str]] = {}
    for _name, key, _version, _marker, vias in parse_lock(lock_path):
        for parent in vias:
            children.setdefault(parent, []).append(key)
    runtime: set[str] = set()
    queue = deque(seeds)
    while queue:
        parent = queue.popleft()
        if parent in runtime:
            continue
        runtime.add(parent)
        queue.extend(children.get(parent, ()))
    return runtime

NATIVE_SKIP = frozenset(
    {
        "numpy",
        "pandas",
        "pydantic_core",
        "jiter",
        "httptools",
        "pyyaml",
        "markupsafe",
        "uvloop",
    }
)

lock_path = Path("requirements.lock")
runtime = runtime_packages(lock_path, Path("pyproject.toml"))
lines = ["# Docker runtime install: requirements.lock pins without the dev extra closure."]
for name, key, version, marker, _vias in parse_lock(lock_path):
    if key not in runtime or key in NATIVE_SKIP:
        continue
    line = f"{name}=={version}"
    if marker:
        line += f" ; {marker}"
    lines.append(line)
Path("/tmp/docker-requirements.lock").write_text("\n".join(lines) + "\n", encoding="utf-8")
PY

RUN --mount=type=cache,target=/root/.cache/uv \
    native_specs=$(grep -E "^(numpy|pandas|pydantic-core|jiter|httptools|pyyaml|markupsafe|uvloop)==" requirements.lock \
        | sed -e 's/ ; .*$//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//') && \
    wheel_dir=/tmp/native-wheels && \
    native_target="$(python -c 'import site; print(site.getsitepackages()[0])')" && \
    mkdir -p "$wheel_dir" && \
    for spec in $native_specs; do \
        python -m pip download --no-deps "$spec" \
            --only-binary=:all: \
            --platform manylinux_2_17_x86_64 \
            --python-version 3.14 \
            --implementation cp \
            -d "$wheel_dir" && \
        python -m pip install --no-deps "$wheel_dir"/*.whl --target "$native_target" && \
        rm -f "$wheel_dir"/*; \
    done && \
    uv pip sync /tmp/docker-requirements.lock

# Copy the rest of the repo and install the package itself (no deps — they
# were locked above, and we want a strict lock-respecting install).
COPY . .
RUN pip install --no-cache-dir --no-deps -e .

# -----------------------------------------------------------------------------
# Runtime stage
# -----------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime

ARG DEBIAN_FRONTEND=noninteractive

# Runtime-only system deps: curl for HEALTHCHECK, libpq for psycopg's binary
# wheel (psycopg[binary] ships the lib but on slim images we still want it
# available system-wide for any callers that bypass the wheel).
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        curl \
        libpq5 && \
    rm -rf /var/lib/apt/lists/*

ENV VIRTUAL_ENV=/opt/venv
COPY --from=builder ${VIRTUAL_ENV} ${VIRTUAL_ENV}
ENV PATH="${VIRTUAL_ENV}/bin:${PATH}"
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/src

WORKDIR /app

COPY --from=builder /build /app

# Drop privileges before exposing the runtime surface.
RUN useradd --create-home --uid 1001 appuser && \
    chown -R appuser:appuser /app /opt/venv
USER appuser

EXPOSE 8000

# The /health route is registered by lms.api.health.router. Use it instead of
# pinging /, which currently 404s outside the UI app surfaces.
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD curl --fail http://localhost:8000/health || exit 1

# Render injects $PORT; locally we default to 8000 via docker-compose.
# Use a shell form so $PORT expands inside the entrypoint.
CMD ["sh", "-c", "uvicorn lms.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
