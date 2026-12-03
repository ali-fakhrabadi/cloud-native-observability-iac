# A disposable "server" for the migration drill: an official Debian or Ubuntu image with
# systemd and an SSH server, reached by Ansible over real SSH like a VM. It runs
# privileged (as the Molecule test machines do) so UFW, sshd, PostgreSQL and nginx behave
# as on a server; firewall rules stay inside the container's network namespace.
ARG BASE_IMAGE=debian:12
FROM ${BASE_IMAGE}

ENV container=docker \
    DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install --yes --no-install-recommends \
        ca-certificates iproute2 openssh-server python3 python3-apt rsync sudo \
        systemd systemd-sysv \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* \
    # Ansible's apt module (cache_valid_time) would take the emptied directory for a
    # fresh cache: mark it as old.
    && touch -d @0 /var/lib/apt/lists \
    && rm -f /lib/systemd/system/multi-user.target.wants/getty.target \
              /lib/systemd/system/sysinit.target.wants/systemd-firstboot.service \
              /lib/systemd/system/systemd-update-utmp* \
    && systemctl mask systemd-logind.service getty.target \
    # Every container gets its own host keys at first boot (see lab-first-boot.sh).
    && rm -f /etc/ssh/ssh_host_* \
    # The admin account a cloud image or installer creates: key login, sudo.
    && useradd --create-home --shell /bin/bash --groups sudo deploy \
    && printf 'deploy ALL=(ALL) NOPASSWD:ALL\n' > /etc/sudoers.d/90-deploy \
    && chmod 0440 /etc/sudoers.d/90-deploy

# First boot: host keys and the operator's public key (what cloud-init does on a VM).
COPY lab-first-boot.sh /usr/local/sbin/lab-first-boot
COPY lab-first-boot.service /etc/systemd/system/lab-first-boot.service
RUN chmod 0755 /usr/local/sbin/lab-first-boot \
    && systemctl enable lab-first-boot.service ssh.service

STOPSIGNAL SIGRTMIN+3
CMD ["/lib/systemd/systemd"]
