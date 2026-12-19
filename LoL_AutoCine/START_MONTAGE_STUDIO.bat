@echo off
chcp 65001 > nul
cd /d "%~dp0"
if not set MONTAGE_AI_MODEL (
    set MONTAGE_AI_MODEL=qwen3-janetto-text-v2:latest
)
if not set MONTAGE_VLM_MODEL (
    set MONTAGE_VLM_MODEL=qwen3-vl-janetto-v3:latest
)
python -c "import PySide6" >nul 2>&1
if not errorlevel 1 goto pyside_ok
echo PySide6がないので自動インストールします...
python -m pip install "PySide6>=6.5.0"
if not errorlevel 1 goto pyside_ok
echo.
echo [エラー] PySide6のインストールに失敗しました。
echo 上のエラーメッセージを確認してください。
pause
exit /b 1
:pyside_ok
python -m montage_studio.beat_this_env --setup >nul 2>&1
python -m montage_studio.one_click_ui
if not errorlevel 1 goto :eof
echo.
echo [エラー] Montage Studioの起動に失敗しました。終了コード: %errorlevel%
echo 上のエラーメッセージを確認してください。
pause
exit /b 1
