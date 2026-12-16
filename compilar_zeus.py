import subprocess
import sys
import tempfile
from pathlib import Path
from datetime import datetime


def compilar():
    if sys.platform != 'win32':
        raise SystemExit('La compilacion de Zeus.exe debe hacerse en Windows.')
    proyecto = Path(__file__).resolve().parent
    carpeta = Path.home() / 'CronosLocal' / 'Zeus' / 'Distribuciones'
    fecha = datetime.now().strftime('%Y%m%d_%H%M%S')
    try:
        carpeta.mkdir(parents=True, exist_ok=True)
        salida = Path(tempfile.mkdtemp(prefix=f'Zeus_{fecha}_', dir=carpeta))
    except PermissionError as exc:
        raise SystemExit(f'Windows no permite escribir en:\n{carpeta}\n\nDetalle: {exc}') from exc
    print(f'Destino de compilacion: {salida}', flush=True)
    with tempfile.TemporaryDirectory(prefix='zeus_compilacion_') as temporal:
        trabajo = Path(temporal)
        entorno = trabajo / 'entorno'
        subprocess.run([sys.executable, '-m', 'venv', str(entorno)], check=True)
        python = entorno / 'Scripts' / 'python.exe'
        subprocess.run([str(python), '-m', 'pip', 'install',
                        'customtkinter==5.2.2', 'openpyxl==3.1.5', 'pyinstaller>=6.11,<7'], check=True)
        subprocess.run([
            str(python), '-m', 'PyInstaller', '--noconfirm', '--onedir', '--windowed',
            '--name', 'Zeus', '--collect-data', 'customtkinter', '--distpath', str(salida),
            '--workpath', str(trabajo / 'build'), '--specpath', str(trabajo),
            str(proyecto / 'app_pmc_v2.py')
        ], check=True, cwd=trabajo)
    ejecutable = salida / 'Zeus' / 'Zeus.exe'
    if not ejecutable.is_file():
        raise RuntimeError('La compilacion termino sin generar Zeus.exe.')
    print(f'\nEjecutable generado: {ejecutable}')
    print('Conserva toda la carpeta Zeus y coloca una copia de tu base junto a Zeus.exe.')


if __name__ == '__main__':
    compilar()
