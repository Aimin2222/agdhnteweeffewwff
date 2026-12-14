@echo off
setlocal
cd /d "%~dp0"

echo [FFmpeg] Checking FFmpeg...
where ffmpeg >nul 2>nul
if errorlevel 1 (
  if exist "C:\ffmpeg\bin\ffmpeg.exe" (
    set "PATH=C:\ffmpeg\bin;%PATH%"
  ) else (
    echo.
    echo [FFmpeg] ffmpeg was not found.
    echo Install FFmpeg and add it to PATH, or put ffmpeg.exe and
    echo ffprobe.exe in C:\ffmpeg\bin, then run this again.
    pause
    exit /b 20
  )
)

echo [App] Starting Roast Material...
python -m roast_app
if errorlevel 1 (
  echo Roast Material stopped. Check Python / FFmpeg setup.
  pause
)
endlocal
