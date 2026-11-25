# syntax=docker/dockerfile:1
# REAL GitLab Agent — integration service image.
#
# Standard library only: there is no pip install step, so the image is small and
# the build needs no network access beyond the base image.
#
# The UID/GID must match the host `real-agent` account, because the state
# directory is 0700 and owned by it. Check with: id -u real-agent / id -g real-agent

FROM python:3.12-slim

ARG AGENT_UID=997
ARG AGENT_GID=983

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

RUN groupadd --system --gid "${AGENT_GID}" agent \
 && useradd --system --uid "${AGENT_UID}" --gid "${AGENT_GID}" \
            --home-dir /app --shell /usr/sbin/nologin agent

WORKDIR /app
COPY real_agent ./real_agent

USER ${AGENT_UID}:${AGENT_GID}

EXPOSE 18080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request,sys; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:18080/healthz', timeout=3).status == 200 else 1)"

ENTRYPOINT ["python3", "-m", "real_agent"]
