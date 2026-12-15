@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul 2>&1
cd /d "%~dp0"

set "LOG=%~dp0start.log"
set "PYTHONUNBUFFERED=1"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONFAULTHANDLER=1"
if not defined MONTAGE_AI_MODEL set "MONTAGE_AI_MODEL=qwen3:4b"
if not defined MONTAGE_VLM_MODEL set "MONTAGE_VLM_MODEL=ornith-1.5:9b"

> "%LOG%" echo ==== Montage Studio START %DATE% %TIME% ====
call :both "Folder: %CD%"
call :both "Log file: %LOG%"
call :both "MONTAGE_AI_MODEL=%MONTAGE_AI_MODEL%"
call :both "MONTAGE_VLM_MODEL=%MONTAGE_VLM_MODEL%"

echo.
echo [1/4] Checking Python...
>> "%LOG%" echo.
>> "%LOG%" echo [1/4] Checking Python...

set "PY="
call :try_python py -3
if not defined PY call :try_python python
if not defined PY call :try_python python3
if defined PY goto python_ok

call :both "[ERROR] Python was not found, or Python did not run."
call :both "Install Python from python.org and enable: Add python.exe to PATH"
goto fail

:python_ok
call :both "Python command: %PY%"
%PY% -c "import sys; print('Python exe:', sys.executable); print('Python version:', sys.version)"
set "RC=%ERRORLEVEL%"
%PY% -c "import sys; print('Python exe:', sys.executable); print('Python version:', sys.version)" >> "%LOG%" 2>&1
if "%RC%"=="0" goto python_pause
call :both "[ERROR] Python check failed. Exit code: %RC%"
goto fail

:python_pause
echo.
echo Python check finished. Press any key to continue to the PySide6 check.
pause

echo.
echo [2/4] Checking PySide6...
>> "%LOG%" echo.
>> "%LOG%" echo [2/4] Checking PySide6...
%PY% -c "import PySide6; print('PySide6 OK:', PySide6.__version__)" >> "%LOG%" 2>&1
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" goto pyside_ok

call :both "PySide6 check failed. Exit code: %RC%"
echo.
echo [3/4] Installing packages from requirements.txt...
>> "%LOG%" echo.
>> "%LOG%" echo [3/4] Installing packages from requirements.txt...
where powershell >nul 2>&1
if errorlevel 1 goto pip_direct
powershell -NoProfile -ExecutionPolicy Bypass -Command "& { & %PY% -m pip install -r requirements.txt 2>&1 | Tee-Object -FilePath $env:LOG -Append; exit $LASTEXITCODE }"
set "RC=%ERRORLEVEL%"
goto pip_done

:pip_direct
%PY% -m pip install -r requirements.txt
set "RC=%ERRORLEVEL%"
>> "%LOG%" echo pip exit code: %RC% - output was shown on screen only because PowerShell was not found.

:pip_done
if "%RC%"=="0" goto pip_recheck
call :both "[ERROR] pip install failed. Exit code: %RC%"
goto fail

:pip_recheck
%PY% -c "import PySide6; print('PySide6 OK after install:', PySide6.__version__)"
set "RC=%ERRORLEVEL%"
%PY% -c "import PySide6; print('PySide6 OK after install:', PySide6.__version__)" >> "%LOG%" 2>&1
if "%RC%"=="0" goto pyside_ok
call :both "[ERROR] PySide6 still cannot be imported. Exit code: %RC%"
goto fail

:pyside_ok
%PY% -c "import PySide6; print('PySide6 ready:', PySide6.__version__)"
call :both "PySide6 check finished."
echo.
echo Press any key to start the UI.
pause

echo.
echo [4/4] Starting UI: %PY% -m montage_studio.one_click_ui
>> "%LOG%" echo.
>> "%LOG%" echo [4/4] Starting UI: %PY% -m montage_studio.one_click_ui

echo.
echo Preparing beat_this environment...
>> "%LOG%" echo Preparing beat_this environment...
where powershell >nul 2>&1
if errorlevel 1 goto beat_direct
powershell -NoProfile -ExecutionPolicy Bypass -Command "& { & %PY% -m montage_studio.beat_this_env --setup 2>&1 | Tee-Object -FilePath $env:LOG -Append; exit $LASTEXITCODE }"
set "RC=%ERRORLEVEL%"
goto beat_done

:beat_direct
%PY% -m montage_studio.beat_this_env --setup
set "RC=%ERRORLEVEL%"
>> "%LOG%" echo beat_this setup exit code: %RC% - output was shown on screen only because PowerShell was not found.

:beat_done
call :both "beat_this setup exit code: %RC%"
if "%RC%"=="0" goto ui_start
call :both "[WARNING] beat_this setup failed. Continuing to UI startup so the UI error can be seen."

:ui_start
echo.
echo Starting UI now. If the UI window does not appear, read the error below.
>> "%LOG%" echo Starting UI now.
where powershell >nul 2>&1
if errorlevel 1 goto ui_direct
powershell -NoProfile -ExecutionPolicy Bypass -Command "& { & %PY% -m montage_studio.one_click_ui 2>&1 | Tee-Object -FilePath $env:LOG -Append; exit $LASTEXITCODE }"
set "RC=%ERRORLEVEL%"
goto ui_done

:ui_direct
%PY% -m montage_studio.one_click_ui
set "RC=%ERRORLEVEL%"
>> "%LOG%" echo UI exit code: %RC% - output was shown on screen only because PowerShell was not found.

:ui_done
echo.
call :both "UI exited. Exit code: %RC%"
call :both "Log file: %LOG%"
echo.
echo Press any key to close this window.
pause >nul
exit /b %RC%

:fail
echo.
call :both "[ERROR] Startup stopped. Log file: %LOG%"
echo.
echo Press any key to close this window.
pause >nul
exit /b 1

:try_python
if defined PY goto :eof
set "CAND=%*"
echo Trying Python command: %CAND%
>> "%LOG%" echo Trying Python command: %CAND%
where %1 >> "%LOG%" 2>&1
if errorlevel 1 goto :eof
%CAND% --version >> "%LOG%" 2>&1
if errorlevel 1 goto :eof
%CAND% -c "import sys; sys.exit(0)" >> "%LOG%" 2>&1
if errorlevel 1 goto :eof
set "PY=%CAND%"
goto :eof

:both
echo %~1
>> "%LOG%" echo %~1
goto :eof
