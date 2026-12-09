FROM alpine:3.19

# iptables: FORWARD chain filtering + MASQUERADE NAT
# iproute2: tc TBF bandwidth shaper
# dnsmasq: DNS forwarder for sandbox containers
RUN apk add --no-cache iptables iproute2 dnsmasq

COPY init.sh /init.sh
RUN chmod +x /init.sh

ENTRYPOINT ["/init.sh"]
