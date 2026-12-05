@echo off
setlocal
cd /d "%~dp0"
python -m montage_studio --gui
if errorlevel 1 (
  echo Montage Studio stopped. Check Python / NumPy / FFmpeg setup.
  pause
)
endlocal
