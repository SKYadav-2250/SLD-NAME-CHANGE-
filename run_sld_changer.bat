@echo off
setlocal
if exist "D:\LKEA\SmartComm\plugins\Python311\python.exe" (
    "D:\LKEA\SmartComm\plugins\Python311\python.exe" "%~dp0sld_changer.py" %*
) else (
    python "%~dp0sld_changer.py" %*
)
if errorlevel 1 pause
