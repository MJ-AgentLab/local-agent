ARG PYTHON_BASE=python:3.12.13-slim-bookworm@sha256:6e13e65c55e33adf203d77ee371cf8bf5d81bd4902ef07565721f46bf44917af
FROM ${PYTHON_BASE}
WORKDIR /client
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY pyproject.toml uv.lock ./
RUN --network=none --mount=type=bind,from=packages,target=/packages \
    python -m pip install --no-index --only-binary=:all: --require-hashes --no-cache-dir \
      --find-links=/packages -r /packages/requirements.txt && python -m pip check
COPY quality/U3-v0.2.1.md quality/
COPY lam/ lam/
ARG LAM_SOURCE_SHA
LABEL org.local-agent.source="$LAM_SOURCE_SHA"
RUN --network=none printf '%s\n' "$LAM_SOURCE_SHA" > /client/source.sha256
USER 10001:10001
ENTRYPOINT ["python","-B","-m","lam"]
CMD ["--mode","mock","--report","/reports/result.json"]
