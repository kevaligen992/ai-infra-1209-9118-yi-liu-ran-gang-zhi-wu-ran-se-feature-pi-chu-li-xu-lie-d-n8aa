FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    DYE_VAT_DB_PATH=/app/data/dye_vat.sqlite \
    DYE_VAT_CONFIG_DIR=/app/configs \
    DYE_VAT_SAMPLE_DIR=/app/sample_data

COPY pyproject.toml README.md ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src

RUN mkdir -p /app/data

COPY tests ./tests
EXPOSE 8000

CMD ["python3", "-m", "dye_vat_feats.server", "--host", "0.0.0.0", "--port", "8000"]
