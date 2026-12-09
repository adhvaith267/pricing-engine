FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv

COPY pyproject.toml alembic.ini ./
COPY app ./app
COPY harness ./harness
RUN pip install --no-cache-dir . && useradd --system --uid 10001 promo
USER promo

EXPOSE 8000
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--timeout-keep-alive", "65"]
