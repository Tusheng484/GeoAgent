@echo off
setlocal
cd /d "%~dp0"
set "PYTHONPATH=%~dp0src"
set "PYTHONUTF8=1"
set "QROOT="
if defined GEOPILOT_QGIS_ROOT call :qgis "%GEOPILOT_QGIS_ROOT%"
if not defined QROOT for /D %%D in ("%ProgramFiles%\QGIS*") do if not defined QROOT call :qgis "%%~fD"
if not defined QROOT for /D %%D in ("%LOCALAPPDATA%\Programs\QGIS*") do if not defined QROOT call :qgis "%%~fD"
set "RUNTIME="
if exist ".venv\Scripts\python.exe" set "RUNTIME=%~dp0.venv\Scripts\python.exe"
if not defined RUNTIME if defined QROOT for /D %%P in ("%QROOT%\apps\Python3*") do if exist "%%~fP\python.exe" set "RUNTIME=%%~fP\python.exe"
set "BROWSER=--open"
if /I "%GEOPILOT_NO_BROWSER%"=="1" set "BROWSER="
if defined RUNTIME goto run
py -3 -I -B -c "import sys; raise SystemExit(sys.version_info < (3,11))" >nul 2>&1
if not errorlevel 1 goto runpy
python -I -B -c "import sys; raise SystemExit(sys.version_info < (3,11))" >nul 2>&1
if not errorlevel 1 goto runpath
for /f "usebackq delims=" %%D in (`powershell.exe -NoProfile -STA -Command "Add-Type -AssemblyName System.Windows.Forms; $picker = New-Object Windows.Forms.FolderBrowserDialog; $picker.Description = 'Select the QGIS LTR installation folder'; if ($picker.ShowDialog() -eq 'OK') { [Console]::WriteLine($picker.SelectedPath) }"`) do if exist "%%~fD\apps\qgis-ltr\bin\qgis_process.exe" set "QROOT=%%~fD"
if defined QROOT for /D %%P in ("%QROOT%\apps\Python3*") do if exist "%%~fP\python.exe" set "RUNTIME=%%~fP\python.exe"
if defined RUNTIME goto run
echo GeoPilot needs an existing QGIS LTR with Python 3.11+ or trusted Python 3.11+.
echo For a custom QGIS installation set GEOPILOT_QGIS_ROOT to its installation folder and retry.
pause
exit /b 1
:run
if defined QROOT goto runq
"%RUNTIME%" -B -m geopilot serve --demo-generator "scripts/demo_agent_project.py" %BROWSER% %*
goto done
:runq
"%RUNTIME%" -B -m geopilot serve --qgis-root "%QROOT%" --demo-generator "scripts/demo_agent_project.py" %BROWSER% %*
goto done
:runpy
if defined QROOT goto runpyq
py -3 -B -m geopilot serve --demo-generator "scripts/demo_agent_project.py" %BROWSER% %*
goto done
:runpyq
py -3 -B -m geopilot serve --qgis-root "%QROOT%" --demo-generator "scripts/demo_agent_project.py" %BROWSER% %*
goto done
:runpath
if defined QROOT goto runpathq
python -B -m geopilot serve --demo-generator "scripts/demo_agent_project.py" %BROWSER% %*
goto done
:runpathq
python -B -m geopilot serve --qgis-root "%QROOT%" --demo-generator "scripts/demo_agent_project.py" %BROWSER% %*
:done
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%
:qgis
if exist "%~1\apps\qgis-ltr\bin\qgis_process.exe" set "QROOT=%~1"
exit /b 0

