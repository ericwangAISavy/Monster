@echo off
cd /d "%~dp0"
rem Live workflow view in its own console window (reads Monster's local live log only).
start "Monster workflow" cmd /k uv run python -m monster.watch
uv run monster --overlay-helper "C:\Program Files\Monster\Overlay\MonsterOverlay.exe" --remote-mcp
