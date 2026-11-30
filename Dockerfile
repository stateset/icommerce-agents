# The whole reference demo in one image: the FastAPI host, the storefront and the
# merchant portal, with the keyless tour run at start so there is state to look at.
#
# This is for trying the reference implementation on a laptop. It runs the host in
# demo authentication mode with seeded identities and the web apps as dev servers;
# docs/install.md and docs/operations.md describe a real deployment.
#
# Build from a checkout that has the vendor submodule:
#   git submodule update --init --recursive
FROM node:22-bookworm-slim AS node

# bookworm ships glibc 2.36; the prebuilt stateset-embedded wheel needs 2.34 or newer.
FROM python:3.12-slim-bookworm

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && useradd --create-home demo \
    && mkdir -p /app /data \
    && chown demo:demo /app /data

USER demo
WORKDIR /app
ENV PATH=/home/demo/.local/bin:$PATH \
    PIP_NO_CACHE_DIR=1 \
    PYTHONUNBUFFERED=1 \
    NEXT_TELEMETRY_DISABLED=1

COPY --chown=demo:demo . .
RUN test -f vendor/commerce-agents/commerce-common/pyproject.toml \
    || { echo "vendor/commerce-agents is empty: run 'git submodule update --init --recursive' first" >&2; exit 1; }
RUN pip install --user -r requirements.txt
RUN npm ci

VOLUME /data
EXPOSE 8000 3000 3100
CMD ["python", "scripts/run_demo.py", "--web", "--tour", "--db", "/data/demo.db"]
