@echo off
chcp 65001 > nul
cd /d "%~dp0"
if not set MONTAGE_AI_MODEL (
    set MONTAGE_AI_MODEL=qwen3:4b
)
if not set MONTAGE_VLM_MODEL (
    set MONTAGE_VLM_MODEL=ornith-1.5:9b
)
python -m montage_studio.beat_this_env --setup >nul 2>&1
python -m montage_studio.one_click_ui