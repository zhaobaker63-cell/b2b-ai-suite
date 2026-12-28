@echo off
cd /d "%~dp0\.."
echo ========================================================
echo  Mail Read-Only MCP - Setup Wizard
echo ========================================================
python -m mailbox_mcp setup
pause