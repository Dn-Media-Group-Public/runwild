FROM alpine:latest
RUN apk add --no-cache unfs3
RUN mkdir -p /data
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
EXPOSE 2049/tcp
ENTRYPOINT ["/entrypoint.sh"]
