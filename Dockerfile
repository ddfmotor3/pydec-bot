# PY-DEC Telegram bot — image with both interpreters.
#
# marshal is tied to the interpreter version, so the image carries CPython 3.12
# (from the base image) and CPython 3.14 (installed by uv). The bot itself runs
# on 3.12; the 3.14 interpreter is only used to decode 3.14 payloads.

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYDEC_PY312=/usr/local/bin/python3.12 \
    PYDEC_PY314=/usr/local/bin/python3.14 \
    PYDEC_DEFAULT_PY=3.12

COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

RUN uv python install 3.14 \
    && ln -sf "$(uv python find 3.14)" /usr/local/bin/python3.14 \
    && python3.14 -c "import sys, marshal, lzma, bz2; print('py3.14 ready', sys.version)"

WORKDIR /app
COPY pydec_core.py worker.py bot.py ./

RUN useradd -m -u 10001 bot && chown -R bot:bot /app
USER bot

CMD ["python3.12", "bot.py"]
