# aircargo — station (TUI) or relay in one image.
#   docker build -t aircargo .
#   docker run -d -p 8765:8765 aircargo relay                 # relay for the internet
#   docker run -it --network host -v ~/Downloads/aircargo:/downloads aircargo   # station (Linux)

FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim
RUN useradd --create-home --uid 1000 pilot && mkdir /downloads && chown pilot /downloads
COPY --from=build --chown=pilot /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    AIRCARGO_DOWNLOADS=/downloads \
    TERM=xterm-256color \
    COLORTERM=truecolor
USER pilot
VOLUME /downloads
# 8765 relay · 47475 station (WebSocket + phone page) · 47474/udp beacons
EXPOSE 8765 47475 47474/udp
ENTRYPOINT ["aircargo"]
