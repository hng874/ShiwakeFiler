@echo off
rem ===== ShiwakeFiler build script (run once on your PC) =====
cd /d %~dp0

:checkrun
tasklist /fi "imagename eq ShiwakeFiler.exe" | find /i "ShiwakeFiler.exe" >nul
if not errorlevel 1 (
  echo.
  echo ShiwakeFiler.exe is running. Please close it, then press any key.
  pause >nul
  goto checkrun
)

if not exist shiwake_cutter.py (
  echo.
  echo WARNING: shiwake_cutter.py not found. The cutter E key will not work.
  echo.
)

python -m pip install --upgrade pyinstaller PySide6 av send2trash pillow
if errorlevel 1 goto err

if exist dist\ShiwakeFiler (
  rmdir /s /q dist\ShiwakeFiler
  if exist dist\ShiwakeFiler (
    echo.
    echo Cannot delete dist\ShiwakeFiler. Close Explorer windows / apps using it and retry.
    goto err
  )
)

python -m PyInstaller --noconfirm --clean --windowed --name ShiwakeFiler --collect-all av shiwake_filer.py
if errorlevel 1 goto err
echo.
echo ===== DONE =====
echo Zip the folder  dist\ShiwakeFiler  and send it.
echo Users just run  ShiwakeFiler.exe  inside it (no Python needed).
explorer dist
pause
exit /b 0
:err
echo.
echo ===== BUILD FAILED =====
pause
exit /b 1
