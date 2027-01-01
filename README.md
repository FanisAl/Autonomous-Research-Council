# Academic Research Council (ARC)

ARC is a local Python toolkit for tracking computational studies, sources, evidence and independent judgments. The command-line interface stores study state locally.

## Install

Use Python 3.11 or newer. From this directory, in a Python environment set aside for ARC, run:

~~~text
python -m pip install .
python -m arc --contract-version
~~~

## Try the offline Council demo

~~~text
python -m arc init --mode fixture --profile council-demo --case success --study runs/council-demo
python -m arc start --study runs/council-demo
python -m arc verify --check full --study runs/council-demo
~~~

Use a fresh study path each time. The demo uses built-in synthetic inputs and makes zero model or network calls. See the available CLI commands with `python -m arc --help`.

Local PDF features require the optional dependency installed with `python -m pip install ".[pdf]"`.
Live literature acquisition is disabled in this distribution.
