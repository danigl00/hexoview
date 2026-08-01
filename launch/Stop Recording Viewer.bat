@echo off
rem Stops the recording viewer. Safe to run even if it is not running.
title Stop recording viewer
echo Closing the recording viewer...
set FOUND=0
for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":5007" ^| findstr "LISTENING"') do (
    taskkill /F /PID %%p >nul 2>&1
    set FOUND=1
)
if "%FOUND%"=="1" (echo Stopped.) else (echo It was not running.)
timeout /t 3 >nul
