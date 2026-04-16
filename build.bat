@echo off
:: IBT Overlay — build script
:: Requires: pip install pyinstaller
:: Output:   dist\IBTOverlay.exe

echo.
echo =========================================
echo  Building IBTOverlay.exe ...
echo =========================================
echo.

pyinstaller IBTOverlay.spec --clean

if %ERRORLEVEL% EQU 0 (
    echo.
    echo =========================================
    echo  Build succeeded!
    echo  Output: dist\IBTOverlay.exe
    echo =========================================
    explorer dist
) else (
    echo.
    echo =========================================
    echo  Build FAILED -- check output above.
    echo =========================================
)

pause
