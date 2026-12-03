#!/bin/sh
# First boot of a lab server: unique SSH host keys and the operator's key for `deploy`.
set -eu

ssh-keygen -A

install -d -m 0700 -o deploy -g deploy /home/deploy/.ssh
install -m 0600 -o deploy -g deploy /etc/lab/authorized_keys /home/deploy/.ssh/authorized_keys
