FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY pyproject.toml LICENSE ./
COPY mailmirror ./mailmirror
RUN pip install --no-cache-dir . && pip check && mkdir /app/state && chown 10001:10001 /app/state
USER 10001:10001
HEALTHCHECK --interval=60s --timeout=15s --start-period=5m --retries=3 CMD ["mailmirror","health"]
ENTRYPOINT ["mailmirror"]
CMD ["daemon"]
