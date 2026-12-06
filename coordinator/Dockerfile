FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /srv

RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client sshpass git \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir ansible-core

# Shared package first (better layer caching).
COPY common /srv/common
RUN pip install --no-cache-dir /srv/common

COPY coordinator/requirements.txt /srv/coordinator/requirements.txt
RUN pip install --no-cache-dir -r /srv/coordinator/requirements.txt

COPY coordinator /srv/coordinator
# Agent deploy/teardown scripts and Ansible playbooks shipped to remote hosts.
COPY deploy/agent-bootstrap.sh deploy/agent-teardown.sh /srv/deploy/
COPY deploy/ansible /srv/deploy/ansible
WORKDIR /srv/coordinator
RUN chmod +x entrypoint.sh

EXPOSE 8000
CMD ["./entrypoint.sh"]
