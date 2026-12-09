FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FMC_MCP_TRANSPORT=streamable-http \
    FMC_MCP_HOST=0.0.0.0 \
    FMC_MCP_PORT=8768 \
    FMC_MCP_AUDIT_LOG=/data/audit.jsonl

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --system --uid 10001 fmcmcp \
    && mkdir -p /data && chown fmcmcp /data
COPY server.py fmc_client.py ./

USER fmcmcp
VOLUME /data
EXPOSE 8768
CMD ["python", "server.py"]
