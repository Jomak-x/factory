FROM python@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89
COPY --chmod=0755 goose /usr/local/bin/goose
ENTRYPOINT ["goose"]
