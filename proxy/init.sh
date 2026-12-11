#!/bin/sh
set -e

# Interface assignments (Docker attaches in order):
#   eth0 = sandbox-net (inbound from sandbox containers)
#   eth1 = host-facing bridge (outbound to internet)
INBOUND=eth0
OUTBOUND=eth1

# Configurable via env vars (set by plugin at container start)
BW_RATE="${BW_RATE:-10mbit}"
BW_BURST="${BW_BURST:-1mbit}"
BW_LATENCY="${BW_LATENCY:-100ms}"

# Port filtering (comma-separated TCP port numbers):
#   ALLOWED_PORTS — whitelist; only these ports are forwarded.
#                   Default: 80,443
#   BLOCKED_PORTS — blacklist; these ports are dropped even if whitelisted.
#                   Default: empty (no extra blocks)
#
# Evaluation order: BLOCKED_PORTS rules are inserted first (DROP),
# then ALLOWED_PORTS rules (ACCEPT), then a final DROP-all.
# So a port in both lists is blocked.
ALLOWED_PORTS="${ALLOWED_PORTS:-}"
BLOCKED_PORTS="${BLOCKED_PORTS:-}"
BLOCK_HOST_IPS="${BLOCK_HOST_IPS:-}"   # comma-separated host public IPv4 addresses to refuse

# ---------------------------------------------------------------------------
# IP forwarding — set via --sysctl at container start; verify here.
# ---------------------------------------------------------------------------
if [ "$(cat /proc/sys/net/ipv4/ip_forward)" != "1" ]; then
  echo "[proxy] ERROR: ip_forward is not enabled" >&2
  exit 1
fi

# ---------------------------------------------------------------------------
# Wait for both interfaces to appear (eth1 is attached after container starts)
# ---------------------------------------------------------------------------
for iface in "$INBOUND" "$OUTBOUND"; do
  for i in $(seq 1 30); do
    ip link show "$iface" >/dev/null 2>&1 && break
    sleep 0.5
  done
  if ! ip link show "$iface" >/dev/null 2>&1; then
    echo "[proxy] ERROR: interface $iface did not appear" >&2
    exit 1
  fi
done

# ---------------------------------------------------------------------------
# Fail-safe: flush all rules and apply deny-all FORWARD policy.
# Called on any iptables error to ensure we never leave a partial/open chain.
# ---------------------------------------------------------------------------
deny_all() {
  echo "[proxy] ERROR: iptables setup failed — flushing all rules and applying deny-all FORWARD policy" >&2
  iptables -F FORWARD 2>/dev/null || true
  iptables -F INPUT 2>/dev/null || true
  iptables -P FORWARD DROP
  iptables -P INPUT DROP
  exit 1
}

# ---------------------------------------------------------------------------
# iptables — FORWARD chain
# Run with set -e suspended so any failure is caught and routes to deny_all.
# ---------------------------------------------------------------------------
setup_iptables() {
  # Allow established/related return traffic
  iptables -A FORWARD -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT

  # INPUT (traffic to the proxy itself): only DNS from the sandbox side
  iptables -P INPUT DROP
  iptables -A INPUT -i lo -j ACCEPT
  iptables -A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
  iptables -A INPUT -i "$INBOUND" -p udp --dport 53 -j ACCEPT
  iptables -A INPUT -i "$INBOUND" -p tcp --dport 53 -j ACCEPT

  # BLOCKED_DST: all non-public IPv4 space (the whole LAN, loopback, metadata, multicast, ...)
  iptables -N BLOCKED_DST
  for net in 0.0.0.0/8 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 \
             192.0.0.0/24 192.0.2.0/24 198.51.100.0/24 203.0.113.0/24 198.18.0.0/15 224.0.0.0/4 240.0.0.0/4; do
    iptables -A BLOCKED_DST -d "$net" -j DROP
  done
  # the host's own public addresses would loop back to host services via eth1
  for ip in $(echo "$BLOCK_HOST_IPS" | tr ',' ' '); do
    case "$ip" in *[!0-9.]*|'') echo "[proxy] invalid BLOCK_HOST_IPS entry: '$ip'" >&2; return 1 ;; esac
    iptables -A BLOCKED_DST -d "$ip" -j DROP
  done
  iptables -A FORWARD -j BLOCKED_DST

  # Blacklist: drop explicitly blocked ports first
  if [ -n "$BLOCKED_PORTS" ]; then
    echo "$BLOCKED_PORTS" | tr ',' '\n' | while read -r port; do
      port="$(echo "$port" | tr -d '[:space:]')"
      [ -z "$port" ] && continue
      case "$port" in
        ''|*[!0-9]*) echo "[proxy] invalid port in BLOCKED_PORTS: '$port'" >&2; return 1 ;;
      esac
      iptables -A FORWARD -i "$INBOUND" -o "$OUTBOUND" -p tcp --dport "$port" -j DROP
    done
  fi

  # Whitelist: if ALLOWED_PORTS set, accept only those ports then drop the rest.
  # If ALLOWED_PORTS is empty, all non-blocked ports are allowed.
  if [ -n "$ALLOWED_PORTS" ]; then
    echo "$ALLOWED_PORTS" | tr ',' '\n' | while read -r port; do
      port="$(echo "$port" | tr -d '[:space:]')"
      [ -z "$port" ] && continue
      case "$port" in
        ''|*[!0-9]*) echo "[proxy] invalid port in ALLOWED_PORTS: '$port'" >&2; return 1 ;;
      esac
      iptables -A FORWARD -i "$INBOUND" -o "$OUTBOUND" -p tcp --dport "$port" -j ACCEPT
    done
    # Drop everything not explicitly allowed
    iptables -A FORWARD -i "$INBOUND" -j DROP
  fi
}

# IPv6: none on the session network; keep it closed if it ever appears
sysctl -qw net.ipv6.conf.all.disable_ipv6=1 2>/dev/null || true
ip6tables -P FORWARD DROP 2>/dev/null || true
ip6tables -P INPUT DROP 2>/dev/null || true

set +e
setup_iptables
ipt_status=$?
set -e
if [ $ipt_status -ne 0 ]; then
  deny_all
fi

# ---------------------------------------------------------------------------
# iptables — NAT
# ---------------------------------------------------------------------------
iptables -t nat -A POSTROUTING -o "$OUTBOUND" -j MASQUERADE

# ---------------------------------------------------------------------------
# tc — bandwidth shaper on outbound interface
# Any failure (bad rate format, kernel module missing, etc.) exits the proxy.
# No proxy = no internet for the sandbox.
# ---------------------------------------------------------------------------
if ! tc qdisc add dev "$OUTBOUND" root tbf \
     rate "$BW_RATE" burst "$BW_BURST" latency "$BW_LATENCY" 2>/tmp/tc_err; then
  echo "[proxy] ERROR: tc shaper failed (BW_RATE='$BW_RATE' BW_BURST='$BW_BURST' BW_LATENCY='$BW_LATENCY'): $(cat /tmp/tc_err)" >&2
  echo "[proxy] ERROR: proxy exiting — no internet access for sandbox" >&2
  exit 1
fi

# ---------------------------------------------------------------------------
# dnsmasq — DNS forwarder, listens on eth0 (sandbox-net side)
# ---------------------------------------------------------------------------
cat > /etc/dnsmasq.conf << EOF
interface=$INBOUND
bind-interfaces
no-resolv
server=8.8.8.8
server=8.8.4.4
bogus-priv
stop-dns-rebind
port=53
EOF

dnsmasq --keep-in-foreground &

echo "[proxy] ready"
# Keep container alive
exec tail -f /dev/null
