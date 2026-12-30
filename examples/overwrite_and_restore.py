"""A script overwrites a data file, and the original comes back. Runs without an agent, in a temporary folder.

python examples/overwrite_and_restore.py
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path


def wonbon(*args: str) -> str:
    print("$ wonbon", *args)
    out = subprocess.run([sys.executable, "-P", "-m", "wonbon", *args], capture_output=True, encoding="utf-8")
    print(out.stdout + out.stderr)
    return out.stdout


with tempfile.TemporaryDirectory() as tmp:
    os.environ["WONBON_HOME"] = str(Path(tmp, "state"))
    project = Path(tmp, "project")
    project.mkdir()
    os.chdir(project)
    data = Path("measurements.csv")
    data.write_bytes(b"subject,score\nS01,12\nS02,\nS03,15\n")

    wonbon("snapshot", "before the script")
    data.write_bytes(b"subject,score\nS01,12\nS03,15\n")  # the script drops a row
    wonbon("snapshot", "after the script")

    wonbon("log")
    wonbon("diff", "2")
    wonbon("restore", "measurements.csv", "--before", "2", "--replace")
    assert data.read_bytes() == b"subject,score\nS01,12\nS02,\nS03,15\n"
    print("The file is byte for byte as it was.")
    os.chdir(tmp)  # Windows cannot delete the current folder
