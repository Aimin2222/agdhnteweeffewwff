@echo off
setlocal
cd /d "%~dp0"

echo [FFmpeg] Checking FFmpeg...
python tools\setup_gpu_ffmpeg.py
if errorlevel 1 (
  echo.
  echo [FFmpeg] Setup did not complete. The app needs FFmpeg to run.
  echo Check the message above, then try again.
  pause
  exit /b 20
)

echo [Beat This!] Checking beat tracking setup...
python -m montage_studio.beat_this_env --setup
if errorlevel 1 (
  echo [Beat This!] Setup did not complete. Starting with the built-in beat estimation.
  echo [Beat This!] You can retry from the button in the app.
)

echo [App] Starting Montage Studio...
python -m montage_studio --gui
if errorlevel 1 (
  echo Montage Studio stopped. Check Python / NumPy / FFmpeg setup.
  pause
)
endlocal
