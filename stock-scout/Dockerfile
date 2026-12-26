# One Dockerfile, one image per service. SERVICE picks the extra packages:
#   docker build --build-arg SERVICE=screener -t stock-scout/screener .
ARG BASE_IMAGE=python:3.13-slim
FROM ${BASE_IMAGE} AS build
ARG SERVICE
WORKDIR /src
RUN python -m venv /venv
# Dependencies first: this layer is rebuilt only when pyproject.toml changes, not on every code edit.
COPY pyproject.toml ./
RUN mkdir scout scout_sdk && touch scout/__init__.py scout_sdk/__init__.py && /venv/bin/pip install --no-cache-dir ".[${SERVICE}]" \
    && /venv/bin/pip uninstall -y stock-scout \
    && rm -rf build ./*.egg-info # or the empty placeholder files would end up in the image
COPY scout ./scout
COPY scout_sdk ./scout_sdk
RUN /venv/bin/pip install --no-cache-dir --no-deps .

FROM ${BASE_IMAGE}
RUN useradd --system --uid 10001 --no-create-home scout
COPY --from=build /venv /venv
COPY db /app/db
WORKDIR /app
ENV PATH=/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10001
EXPOSE 8000
