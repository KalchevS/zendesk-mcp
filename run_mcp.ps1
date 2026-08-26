# Launch the Zendesk MCP server from its project directory on Windows.
# This script ensures the working directory is correct so that
# the .env file is found by pydantic-settings.
#
# Windows equivalent of run_mcp.sh, for Claude Desktop / other stdio
# clients that need a launcher script rather than invoking python.exe
# with args directly.
#
# Usage (Claude Desktop claude_desktop_config.json):
#   {
#     "mcpServers": {
#       "zendesk": {
#         "command": "powershell.exe",
#         "args": ["-ExecutionPolicy", "Bypass", "-File", "C:\\path\\to\\zendesk-mcp\\run_mcp.ps1"]
#       }
#     }
#   }

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
Set-Location $ScriptDir

& "$ScriptDir\.venv\Scripts\python.exe" "$ScriptDir\mcp_server.py"
