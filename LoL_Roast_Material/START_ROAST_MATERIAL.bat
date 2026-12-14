@echo off
setlocal
cd /d "%~dp0"

echo [FFmpeg] Checking FFmpeg...
python ..\LoL_AutoCine\tools\setup_gpu_ffmpeg.py
if errorlevel 1 (
  echo.
  echo [FFmpeg] Setup did not complete. The app needs FFmpeg to run.
  echo Check the message above, then try again.
  pause
  exit /b 20
)

echo [App] Starting Roast Material...
python -m roast_app
if errorlevel 1 (
  echo Roast Material stopped. Check Python / FFmpeg setup.
  pause
)
endlocal
