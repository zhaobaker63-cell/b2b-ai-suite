@echo off
cd /d "%~dp0\.."
echo ========================================================
echo  Mail Read-Only MCP - Self Check
echo ========================================================
python -m mailbox_mcp check
pause