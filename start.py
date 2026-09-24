"""Start AutoMM (development server):  python start.py

First run creates .venv, installs requirements.txt and copies .env.example to
.env; every run then launches run.py with the virtual environment's Python.
Uses only the standard library, so any Python 3 on PATH can run it.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
PYTHON = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def main():
    os.chdir(ROOT)
    if not PYTHON.exists():
        print("Creating virtual environment...")
        subprocess.check_call([sys.executable, "-m", "venv", str(VENV)])
        subprocess.check_call([str(PYTHON), "-m", "pip", "install", "--upgrade", "pip"])
        subprocess.check_call([str(PYTHON), "-m", "pip", "install", "-r", "requirements.txt"])
    if not (ROOT / ".env").exists():
        shutil.copyfile(ROOT / ".env.example", ROOT / ".env")
    try:
        return subprocess.call([str(PYTHON), "run.py"])
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    code = main()
    # Keep a double-clicked console window open, as start.bat's `pause` did.
    if os.name == "nt":
        input("Press Enter to close...")
    sys.exit(code)
