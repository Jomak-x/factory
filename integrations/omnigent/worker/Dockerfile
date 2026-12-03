FROM python@sha256:5f0cc9bc924d72614831d2b1575de5d7c4114609a0d42ca60dfc2f0abca10dd6 AS install
COPY dependencies.txt /build/dependencies.txt
COPY third-party/ /build/third-party/
COPY source-wheels/ /build/source-wheels/
RUN python -m venv /opt/omnigent \
 && /opt/omnigent/bin/pip install --disable-pip-version-check --no-index --no-deps --require-hashes \
      --find-links=/build/third-party -r /build/dependencies.txt \
 && /opt/omnigent/bin/pip install --disable-pip-version-check --no-index --no-deps /build/source-wheels/*.whl \
 && /opt/omnigent/bin/pip check

FROM python@sha256:5f0cc9bc924d72614831d2b1575de5d7c4114609a0d42ca60dfc2f0abca10dd6
ARG OMNIGENT_REVISION
ARG GOOSE_VERSION
LABEL org.opencontainers.image.revision=${OMNIGENT_REVISION} \
      org.opencontainers.image.source="https://github.com/omnigent-ai/omnigent" \
      org.jomak.factory.goose-version=${GOOSE_VERSION}
ENV PATH="/opt/omnigent/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
COPY --from=install /opt/omnigent /opt/omnigent
COPY --chmod=0755 goose /usr/local/bin/goose
COPY GOOSE-LICENSE /usr/local/share/licenses/goose/LICENSE
WORKDIR /workspace
ENTRYPOINT ["omnigent"]
