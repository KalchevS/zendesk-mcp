# Zendesk MCP Server — Docker Image
# Exposes the MCP server over HTTP/SSE on port 8998.
#
# Build:
#   docker build -t zendesk-mcp .
#
# Credentials are supplied at RUNTIME, not baked into the image:
#   - API-token mode: pass ZD_SUBDOMAIN/ZD_EMAIL/ZD_API_TOKEN via
#     `docker run -e ...`, `docker run --env-file .env`, or
#     docker-compose.yml's `env_file:` (already configured).
#   - OAuth PKCE mode: pass ZD_SUBDOMAIN/ZD_OAUTH_CLIENT_ID/
#     ZD_OAUTH_REDIRECT_URI/ZD_OAUTH_SCOPE the same way. The
#     Credential_Store written by `python oauth_authorize.py` must
#     survive container restarts, so it is a mounted VOLUME rather
#     than a file copied in at build time.
#
# Run (API token):
#   docker run -p 8998:8998 --env-file .env zendesk-mcp
#
# Run (OAuth PKCE) — mount a host directory over the Credential_Store
# path so the token set persists across restarts, and run the one-time
# authorization CLI against that same mount before (or instead of)
# starting the long-lived server:
#   docker run --rm -it -v $(pwd)/oauth_data:/root/.config/zendesk-mcp \
#     --env-file .env zendesk-mcp python oauth_authorize.py
#   docker run -p 8998:8998 -v $(pwd)/oauth_data:/root/.config/zendesk-mcp \
#     --env-file .env zendesk-mcp
#
# Override port:
#   docker run -p 9090:9090 -e MCP_PORT=9090 zendesk-mcp

FROM python:3.12-slim

# Set working directory
WORKDIR /app

# Install dependencies first (layer caching)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application source
COPY config.py .
COPY zendesk_client.py .
COPY tools.py .
COPY tools_extra.py .
COPY mcp_server.py .
COPY mcp_server_http.py .
COPY oauth_pkce.py .
COPY redaction.py .
COPY oauth_credentials.py .
COPY oauth_transactions.py .
COPY oauth_flow.py .
COPY auth_providers.py .
COPY oauth_authorize.py .

# The Credential_Store (default path ~/.config/zendesk-mcp/oauth_token.json,
# resolving to /root/.config/zendesk-mcp here since this image runs as
# root) is written and refreshed at RUNTIME by OAuthPkceAuthProvider and
# by the one-time `python oauth_authorize.py` migration. It must persist
# across container restarts, so it is declared as a volume rather than
# copied into the image at build time — baking it in wouldn't help
# anyway, since it is overwritten on every token refresh.
VOLUME ["/root/.config/zendesk-mcp"]

# Expose the HTTP/SSE port
EXPOSE 8998

# Health check for container orchestration
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8998/health')" || exit 1

# Run the HTTP/SSE server
CMD ["python", "mcp_server_http.py"]
