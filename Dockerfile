FROM python:3.15-slim

# git reads repos at a commit; nothing else is needed at runtime. The upgrade takes the base's
# security fixes released since its last rebuild (publish's scan fails on any with a fix).
RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10001 mapper

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
# The eval set and its triggers: the release's live gate runs them from this image (evals/README.md).
COPY evals ./evals
RUN pip install --no-cache-dir ".[service,live,postgres,telemetry]"

USER mapper
VOLUME ["/data"]
EXPOSE 8080
# Shared mode requires issuer, environment, public key and grants (README).
# VALXEL_LLM_GATEWAY_URL and VALXEL_LLM_GATEWAY_API_KEY come from the
# deployment's secret store; VALXEL_ESTATE_MAPPER_REPO_ROOT if local repositories are mounted. With
# VALXEL_ESTATE_MAPPER_DATABASE_URL (the service, in the tool's cluster) the store is Postgres and /data is
# scratch only: any pod serves any workspace. Without it, the store is files under /data.
ENTRYPOINT ["valxel-estate-mapper", "serve", "--host", "0.0.0.0", "--port", "8080", "--store", "/data", "--live"]
