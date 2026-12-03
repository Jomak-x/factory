FROM python@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89
RUN mkdir -p /opt/factory-checks && chmod 0755 /opt/factory-checks
COPY --chmod=0444 verify_orders.py /opt/factory-checks/verify_orders.py
