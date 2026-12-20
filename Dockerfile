FROM python:3.15-slim

LABEL org.opencontainers.image.title="s3mirror" \
      org.opencontainers.image.description="Automation-friendly S3 bucket mirroring for S3-compatible endpoints" \
      org.opencontainers.image.vendor="Netspeedy" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.url="https://netspeedy.github.io/s3mirror/" \
      org.opencontainers.image.source="https://github.com/netspeedy/s3mirror"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN groupadd --system s3mirror \
    && useradd --system --gid s3mirror --home-dir /app --no-create-home s3mirror

COPY requirements.txt ./
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY s3mirror.py ./

USER s3mirror

# Last, so a new build date doesn't invalidate the layers above.
ARG VERSION=dev
ARG VCS_REF=unknown
ARG BUILD_DATE=unknown
LABEL org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.created="${BUILD_DATE}"

ENTRYPOINT ["python", "/app/s3mirror.py"]
CMD ["--help"]
