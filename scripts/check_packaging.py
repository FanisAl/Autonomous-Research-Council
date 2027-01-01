"""Build and smoke-test ARC distributions from outside the source tree."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import venv
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "arc"
REQUIRED = {
    "__init__.py",
    "__main__.py",
    "cli.py",
    "fixtures/box2/source.json",
    "fixtures/box2/correct.json",
    "fixtures/box2/deficient-witness.json",
    "fixtures/box2/missing-source.json",
    "fixtures/box2/zero-mode.json",
    "fixtures/m4/m4-charter.txt",
    "fixtures/m5/m5-charter.txt",
    "fixtures/m5/m5-fixture-approval.txt",
}


def run(argv, cwd):
    command = [str(arg) for arg in argv]
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                            env={**os.environ, "PYTHONUTF8": "1"}, timeout=180)
    if result.returncode:
        raise RuntimeError(f"{command!r} exited {result.returncode}\n{result.stdout}{result.stderr}")
    return result.stdout.strip()


def inventory():
    files = {path.relative_to(PACKAGE).as_posix(): path.read_bytes()
             for path in PACKAGE.rglob("*")
             if path.is_file() and "__pycache__" not in path.parts and path.suffix not in {".pyc", ".pyo"}}
    missing = REQUIRED - files.keys()
    duplicates = {path.name for path in ROOT.glob("*.py")} & files.keys()
    if missing or duplicates:
        raise RuntimeError(f"Invalid source layout. Missing package files: {sorted(missing)}; "
                           f"duplicate root modules: {sorted(duplicates)}")
    return files


def verify_artifacts(wheel, sdist, files):
    with ZipFile(wheel) as archive:
        bad_member = archive.testzip()
        if bad_member:
            raise RuntimeError(f"Corrupt wheel member: {bad_member}")
        for name, original in files.items():
            if archive.read(f"arc/{name}") != original:
                raise RuntimeError(f"Wheel changed arc/{name}")

    with tarfile.open(sdist, "r:gz") as archive:
        roots = {member.name.split("/")[0] for member in archive.getmembers()}
        if len(roots) != 1:
            raise RuntimeError(f"Expected a single sdist root, got {roots}")
        prefix = roots.pop()
        for name, original in files.items():
            member = archive.extractfile(f"{prefix}/src/arc/{name}")
            if member is None or member.read() != original:
                raise RuntimeError(f"Source distribution changed src/arc/{name}")


def verify_install(directory, target, *, offline, checkout):
    environment = directory / "venv"
    directory.mkdir()
    venv.create(environment, with_pip=True, system_site_packages=offline and checkout)
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    pip = [python, "-I", "-B", "-m", "pip", "--disable-pip-version-check", "install"]
    if offline:
        pip.extend(("--no-index", "--no-build-isolation", "--force-reinstall"))
    if checkout:
        run([*pip, "."], target)
    else:
        run([*pip, target], directory)

    python_command = [python, "-I", "-B"]
    installed = Path(run([*python_command, "-c",
         "from pathlib import Path; import sys, arc; "
         "package = Path(arc.__file__).resolve(); "
         "assert package.is_relative_to(Path(sys.prefix).resolve()), package; "
         "print(package.parent)"], directory))
    cli = [*python_command, "-m", "arc"]
    run([*cli, "--help"], directory)
    if run([*cli, "--contract-version"], directory) != "1":
        raise RuntimeError("Unexpected CLI contract version")

    study = directory / "runs" / "council-demo"
    run([*cli, "init", "--mode", "fixture", "--profile", "council-demo",
         "--case", "success", "--study", study], directory)
    run([*cli, "start", "--study", study], directory)
    verification = json.loads(run([*cli, "verify", "--check", "full", "--study", study], directory))
    status = json.loads(run([*cli, "status", "--study", study], directory))
    if verification["integrity"] != "OK" or status["status"] != "COMPLETED":
        raise RuntimeError(f"Council fixture did not verify: {verification!r}, {status!r}")
    run([*cli, "run", "--fixture", "box2", "--case", "correct",
         "--study", directory / "runs" / "box2"], directory)
    fixture = installed / "fixtures" / "m5"
    run([*cli, "m5", "init", "--panel", "primary", "--charter", fixture / "m5-charter.txt",
         "--approval", fixture / "m5-fixture-approval.txt",
         "--study", directory / "runs" / "m5"], directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="Use preinstalled build requirements")
    args = parser.parse_args()
    files = inventory()

    with tempfile.TemporaryDirectory(prefix="arc-packaging-") as work:
        work = Path(work)
        build = [sys.executable, "-B", "-m", "build", "--outdir", work / "dist"]
        if args.offline:
            build.append("--no-isolation")
        print(run([*build, ROOT], work).splitlines()[-1], flush=True)
        wheel, = (work / "dist").glob("*.whl")
        sdist, = (work / "dist").glob("*.tar.gz")
        verify_artifacts(wheel, sdist, files)
        print(f"Verified {len(files)} runtime files in the wheel and source distribution.", flush=True)
        verify_install(work / "checkout-install", ROOT, offline=args.offline, checkout=True)
        print("Checkout installation passed the external CLI and fixture checks.", flush=True)
        verify_install(work / "wheel-install", wheel, offline=args.offline, checkout=False)
        print("Wheel installation passed the external CLI and fixture checks.", flush=True)


if __name__ == "__main__":
    main()
