#!/bin/bash
# Run the one-time OAuth PKCE authorization CLI from its project directory.
# This script ensures the working directory is correct so that
# the .env file is found by pydantic-settings, and that it runs with
# this project's own virtualenv (so `httpx` and friends are importable)
# rather than whatever global python3 happens to be on PATH.
#
# Usage:
#   ./oauth_authorize.sh
#
# This is interactive: it prints an authorization URL to open in your
# browser, then waits for the redirect (or prompts you to paste the
# callback URL if the local listener can't be used). Run it directly in
# a terminal -- don't background it, since it needs your input.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"
exec "$SCRIPT_DIR/.venv/bin/python3" "$SCRIPT_DIR/oauth_authorize.py"
