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
printf "${SDIR}/data  127.0.0.1(rw,all_squash,anonuid=${HOST_UID},anongid=${HOST_GID},insecure)\n"  > /tmp/exports
printf "${SDIR}/git   127.0.0.1(ro,all_squash,anonuid=${HOST_UID},anongid=${HOST_GID},insecure)\n"  >> /tmp/exports
printf "${SDIR}/stubs 127.0.0.1(ro,all_squash,anonuid=${HOST_UID},anongid=${HOST_GID},insecure)\n" >> /tmp/exports
exec unfsd -l 127.0.0.1 -d -p -e /tmp/exports -n "${NFS_PORT}" -m "${NFS_PORT}" -t
