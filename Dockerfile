FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && useradd --create-home --uid 10001 twiggy

COPY alembic.ini .
COPY migrations ./migrations
COPY twiggy ./twiggy
COPY public ./public
COPY data ./data

# Files extracted from a ZIP may be readable only by their owner.
RUN chmod -R a+rX /app

USER twiggy
EXPOSE 3000
CMD ["python", "-m", "twiggy.main"]
