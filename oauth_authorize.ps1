# Run the one-time OAuth PKCE authorization CLI from its project directory
# on Windows. This script ensures the working directory is correct so
# that the .env file is found by pydantic-settings, and that it runs
# with this project's own virtualenv.
#
# Windows equivalent of oauth_authorize.sh.
#
# Usage:
#   .\oauth_authorize.ps1
#
# This is interactive: it prints an authorization URL to open in your
# browser, then waits for the redirect (or prompts you to paste the
# callback URL if the local listener can't be used). Run it directly in
# a terminal -- don't background it, since it needs your input.

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
Set-Location $ScriptDir

& "$ScriptDir\.venv\Scripts\python.exe" "$ScriptDir\oauth_authorize.py"
