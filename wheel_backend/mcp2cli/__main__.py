"""Run this distribution's native script, even outside an activated venv."""

import os
import subprocess
import sys
from importlib.metadata import files


def main():
    name = "mcp2cli.exe" if os.name == "nt" else "mcp2cli"
    # Use the installer's recorded path, not a possibly unrelated CLI on PATH.
    for entry in files("mcp2cli") or ():
        if entry.name == name:
            binary = entry.locate()
            if os.name == "nt":
                # Windows exec does not wait for the child or forward its exit code.
                return subprocess.call([binary, *sys.argv[1:]])
            os.execv(binary, [name, *sys.argv[1:]])
    raise SystemExit(f"{name} missing from installation; reinstall mcp2cli")


if __name__ == "__main__":
    sys.exit(main())
