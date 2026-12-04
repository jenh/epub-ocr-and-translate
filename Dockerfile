FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

ARG EXTRAS=""

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
COPY templates ./templates

RUN pip install --no-cache-dir ".${EXTRAS}"

WORKDIR /books
ENTRYPOINT ["eoat"]
CMD ["--help"]
