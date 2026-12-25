FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SQLITEANY_NO_BROWSER=1

WORKDIR /app

COPY main.py ./
COPY server ./server
COPY ui ./ui
COPY docs/completeness.json ./docs/completeness.json

RUN mkdir -p /data /config

EXPOSE 5432 9030 8090

CMD ["python", "main.py", "serve", "--config", "/config/config.jsonc"]
