"""Package CiteFilter for Windows: dist\\CiteFilter\\CiteFilter.exe, then CiteFilter-Setup.exe.

Run it through build_windows.bat, after setup_windows.bat has finished and CiteFilter.bat works.

    build_windows.bat          full edition (local model libraries inside; large)
    build_windows.bat lite     without PyTorch, transformers and sentence-transformers

The installer step needs Inno Setup (free): https://jrsoftware.org/isdl.php
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHON = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
MODEL_PACKAGES = ("torch", "transformers", "sentence_transformers", "tokenizers")
# transformers checks the installed version of these at start-up, so their metadata must be packed too.
# Only those installed in .venv are packed: the list changes between transformers versions (5 dropped requests).
METADATA = ("torch", "transformers", "sentence-transformers", "tokenizers", "huggingface-hub", "safetensors", "regex",
            "requests", "packaging", "filelock", "numpy", "tqdm", "pyyaml", "kernels")


def installed(names):
    """The names among these that are installed in .venv (this script itself may run under another Python)."""
    script = ("import sys, importlib.metadata as m\n"
              "for n in sys.argv[1:]:\n"
              "    try:\n        m.distribution(n); print(n)\n"
              "    except m.PackageNotFoundError:\n        pass\n")
    found = subprocess.run([str(PYTHON), "-c", script, *names], capture_output=True, text=True, check=True).stdout.split()
    return [n for n in names if n in found]


def pyinstaller_args(lite):
    data = lambda source, target: ["--add-data", f"{ROOT / source}{os.pathsep}{target}"]
    args = ["--noconfirm", "--clean", "--windowed", "--name", "CiteFilter",
            "--icon", str(ROOT / "logo" / "citefilter.ico"),
            *data("logo", "logo"), *data("web", "web"), *data("poppler", "poppler"), *([] if lite else data("models", "models")), *data("llm.env.example", "."),
            *data("LICENSE", "."), *data("THIRD_PARTY_NOTICES.md", "."),
            "--collect-data", "docx"]
    if lite:
        for package in MODEL_PACKAGES:
            args += ["--exclude-module", package]
    else:
        # kernels (a dependency of transformers 5) reads a JSON file of its own at import: pack its data too
        for package in ("transformers", "sentence_transformers", "tokenizers", "kernels"):
            args += ["--collect-all", package]
        for package in installed(METADATA):
            args += ["--copy-metadata", package]
    return [*args, str(ROOT / "citefilter_ui.py")]


# the full edition ships the local model so it works offline; models/ is not in git, so fetch it when missing
MODELS = {"specter3_base": ("allenai/specter3-base", ["config.json", "config_sentence_transformers.json", "modules.json",
                                                     "sentence_bert_config.json", "1_Pooling/config.json",
                                                     "model.safetensors", "tokenizer.json", "tokenizer_config.json",
                                                     "README.md"])}
OLD_MODELS = ("specter2_base", "specter2_adapter")  # SPECTER2, used up to version 1.1.1: not shipped any more


def fetch_models():
    missing = [name for name, (_, files) in MODELS.items()
               if not all((ROOT / "models" / name / f).is_file() for f in files)]
    for name in OLD_MODELS:
        if (ROOT / "models" / name).is_dir():
            print(f"      removing the old model folder models\\{name}", flush=True)
            shutil.rmtree(ROOT / "models" / name)
    if not missing:
        return
    print(f"      downloading the local model ({', '.join(missing)}, about 1.2 GB)", flush=True)
    script = ("import sys\nfrom huggingface_hub import hf_hub_download\n"
              "repo, folder, *files = sys.argv[1:]\n"
              "for f in files:\n    hf_hub_download(repo, f, local_dir=folder)\n")
    for name in missing:
        repo, files = MODELS[name]
        subprocess.run([str(PYTHON), "-c", script, repo, str(ROOT / "models" / name), *files], check=True)


def find_inno_setup():
    candidates = [shutil.which("iscc")] + [
        str(Path(os.environ.get(var, "")) / "Inno Setup 6" / "ISCC.exe")
        for var in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
    return next((c for c in candidates if c and Path(c).is_file()), None)


def main(args):
    lite = "lite" in args
    if not PYTHON.is_file():
        raise SystemExit("Run setup_windows.bat first.")
    if not (ROOT / "poppler").is_dir():
        raise SystemExit("The poppler folder is missing. Run setup_windows.bat first.")
    print(f"[1/3] PyInstaller ({'lite' if lite else 'full'} edition; the full one takes several minutes)", flush=True)
    if not lite:
        fetch_models()
    subprocess.run([str(PYTHON), "-m", "pip", "install", "--disable-pip-version-check", "pyinstaller"], check=True)
    subprocess.run([str(PYTHON), "-m", "PyInstaller", *pyinstaller_args(lite)], cwd=ROOT, check=True)
    app = ROOT / "dist" / "CiteFilter" / "CiteFilter.exe"
    print(f"\n[2/3] built {app}\n      Start it once and do a test run before going on.", flush=True)

    inno = find_inno_setup()
    if not inno:
        print("\n[3/3] Inno Setup not found, so no installer was made. Install it from\n"
              "      https://jrsoftware.org/isdl.php and run build_windows.bat again.\n"
              "      Until then, the whole dist\\CiteFilter folder can be zipped and copied to another PC.")
        return
    subprocess.run([inno, str(ROOT / "windows" / "installer.iss")], check=True)
    print(f"\n[3/3] installer: {ROOT / 'dist' / 'CiteFilter-Setup.exe'}")


if __name__ == "__main__":
    try:
        main([a.lower() for a in sys.argv[1:]])
    except subprocess.CalledProcessError as err:
        raise SystemExit(f"\nA step failed: {' '.join(map(str, err.cmd))[:300]}\n"
                         "Copy the messages above and send them back.")
