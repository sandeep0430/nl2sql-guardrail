# Local run of the whole guardrail: seed, validate, evaluate, benchmark.
# No cloud credentials and no model API key are needed or read. The image has
# no network dependency at run time.
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    NL2SQL_GUARD_LOG_FORMAT=json

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir -e .

COPY contracts ./contracts
COPY corpus ./corpus
COPY benchmark ./benchmark
COPY examples ./examples
COPY Makefile ./

# The warehouse is built at run time, not baked in, so the image stays small
# and the sample is reproducible from the committed seed.
RUN useradd --create-home --uid 10001 guard && mkdir -p /app/warehouse && chown -R guard /app
USER guard

ENTRYPOINT ["python", "-m", "nl2sql_guard.cli"]
CMD ["catalog"]
