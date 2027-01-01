# Academic Research Council (ARC)

ARC is a local-first Python toolkit for tracking computational studies, sources, evidence and independent judgments. The Python package lives under `src/arc/`.

## Installation

Install Python 3.11 or newer. From a clone or an extracted download, open a terminal in the directory containing `pyproject.toml`.

Windows PowerShell

~~~powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\python.exe -m arc --help
.\.venv\Scripts\Activate.ps1
~~~

If PowerShell blocks activation, use `.\.venv\Scripts\python.exe` in place of `python` below.

Linux and macOS

~~~sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
python -m arc --help
~~~

For local PDF features, run `python -m pip install ".[pdf]"` in the same environment.

## Verify the installed CLI

Run these commands from the directory where you want to keep a local study. Use a fresh study path for a new run.

~~~text
python -m arc --contract-version
python -m arc init --mode fixture --profile council-demo --case success --study runs/council-demo
python -m arc start --study runs/council-demo
python -m arc verify --check full --study runs/council-demo
python -m arc status --study runs/council-demo
~~~

The offline demo uses synthetic inputs and makes no network or model calls. Live literature acquisition is disabled in this distribution.

## Build and test

~~~text
python -m pip install build
python -m build
python scripts/check_packaging.py
~~~

`python -m build` writes a source distribution and builds a wheel from it under `dist/`. The packaging check inspects both artifacts and tests a checkout install and a wheel install in separate environments, running the CLI outside the repository. Pass `--offline` to use preinstalled build tools. Offline builds require the pinned dependencies listed in `pyproject.toml`.

The wheel includes all five Box2 JSON files and the existing synthetic M4 and M5 documents. Their source paths are under `src/arc/fixtures/`.
