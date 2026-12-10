#!/bin/sh
set -e
# The workspace, git, and stubs are bind-mounted by Docker directly into
# session-unique paths:
#   /sessions/<SESSION_ID>/data  (rw)
#   /sessions/<SESSION_ID>/git   (ro)
#   /sessions/<SESSION_ID>/stubs (ro)
# Unique paths per session prevent kernel NFS client from reusing a stale
# (possibly ro-flagged) superblock from a previous session.
NFS_PORT="${NFS_PORT:-2049}"
SESSION_ID="${SESSION_ID:-default}"
SDIR="/sessions/${SESSION_ID}"
case "${HOST_UID}${HOST_GID}" in ""|*[!0-9]*) echo "HOST_UID/HOST_GID must be integers" >&2; exit 1;; esac
printf "${SDIR}/data  0.0.0.0/0(rw,all_squash,anonuid=${HOST_UID},anongid=${HOST_GID},insecure)\n"  > /etc/exports
printf "${SDIR}/git   0.0.0.0/0(ro,all_squash,anonuid=${HOST_UID},anongid=${HOST_GID},insecure)\n"  >> /etc/exports
printf "${SDIR}/stubs 0.0.0.0/0(ro,all_squash,anonuid=${HOST_UID},anongid=${HOST_GID},insecure)\n" >> /etc/exports
exec unfsd -d -p -e /etc/exports -n "${NFS_PORT}" -m "${NFS_PORT}" -t
