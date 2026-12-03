# The operator's workstation for the drill: the repository's hash-pinned tooling image
# (Ansible, ansible-lint) plus an SSH client, running as the calling user's UID so the
# results it writes into the repository belong to that user.
ARG TOOLS_IMAGE=observability-tools:local
FROM ${TOOLS_IMAGE}

USER root
RUN apt-get update \
    && apt-get install --yes --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/*

ARG OPERATOR_UID=1000
ARG OPERATOR_GID=1000
RUN if ! getent group "${OPERATOR_GID}" > /dev/null; then groupadd --gid "${OPERATOR_GID}" drill; fi \
    && if getent passwd "${OPERATOR_UID}" > /dev/null; then \
           usermod --login drill --home /home/drill --move-home "$(getent passwd "${OPERATOR_UID}" | cut -d: -f1)"; \
       else \
           useradd --create-home --uid "${OPERATOR_UID}" --gid "${OPERATOR_GID}" drill; \
       fi
USER drill
ENV HOME=/home/drill \
    ANSIBLE_CONFIG=/work/ansible/ansible.cfg \
    ANSIBLE_ROLES_PATH=/work/ansible/roles \
    ANSIBLE_FORCE_COLOR=0
WORKDIR /work/ansible
