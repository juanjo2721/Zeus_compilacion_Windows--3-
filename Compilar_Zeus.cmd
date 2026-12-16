@echo off
setlocal
cd /d "%~dp0"
python "%~dp0compilar_zeus.py"
if errorlevel 1 (
    echo.
    echo No se pudo compilar Zeus. Revisa el detalle del error que aparece arriba.
    pause
    exit /b 1
)
pause
