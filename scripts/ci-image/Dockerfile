# Image for scripts/test_versions.sh: one Python version, plus what the CI
# runner has that the tests use (git, node). Built on demand by that script:
#
#   docker build -t ci-py:3.12  --build-arg PY=3.12  --build-arg BASE=3.12 scripts/ci-image
#   docker build -t ci-py:3.14t --build-arg PY=3.14t --build-arg BASE=3.14 scripts/ci-image
#
# BASE is the official image's Python; PY is the interpreter the tests run on.
# They differ only for a free-threaded build ("3.14t"), which has no official
# image: it is installed with uv and put first on PATH as `python`.
ARG BASE=3.12
FROM python:${BASE}-slim-trixie
ARG PY=3.12
ARG UV_VERSION=0.13.12
RUN apt-get update \
 && apt-get install -y --no-install-recommends git nodejs ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 1000 runner
ENV UV_PYTHON_INSTALL_DIR=/opt/uvpy
RUN case "$PY" in \
      *t) pip install --no-cache-dir "uv==${UV_VERSION}" \
          && uv python install "$PY" \
          && mkdir -p /opt/ci-python/bin \
          && ln -s "$(uv python find --managed-python "$PY")" /opt/ci-python/bin/python \
          && /opt/ci-python/bin/python -c "import sys; assert not sys._is_gil_enabled(), 'not a free-threaded build'" ;; \
      *)  mkdir -p /opt/ci-python/bin ;; \
    esac
ENV PATH=/opt/ci-python/bin:$PATH
USER runner
ENV HOME=/home/runner
