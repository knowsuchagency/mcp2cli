"""PEP 517 backend: compile a native script, let Hatchling package it."""

import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from hatchling.build import build_sdist as build_sdist
from hatchling.builders.wheel import WheelBuilder
from packaging.tags import platform_tags

# Go 1.26's internal Darwin linker sets LC_BUILD_VERSION to macOS 12.0.
TARGETS = {
    "manylinux_2_17_x86_64": ("linux", "amd64"),
    "manylinux_2_17_aarch64": ("linux", "arm64"),
    "musllinux_1_2_x86_64": ("linux", "amd64"),
    "musllinux_1_2_aarch64": ("linux", "arm64"),
    "macosx_12_0_x86_64": ("darwin", "amd64"),
    "macosx_12_0_arm64": ("darwin", "arm64"),
    "win_amd64": ("windows", "amd64"),
    "win_arm64": ("windows", "arm64"),
}


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    platform = (config_settings or {}).get("platform")
    if platform is None:
        platform = next((tag for tag in platform_tags() if tag in TARGETS), None)
    if platform not in TARGETS:
        raise ValueError(f"Unsupported platform {platform!r}; choose one of {', '.join(TARGETS)}")

    goos, goarch = TARGETS[platform]
    builder = WheelBuilder(os.getcwd())
    with TemporaryDirectory() as work:
        binary = Path(work) / ("mcp2cli.exe" if goos == "windows" else "mcp2cli")
        subprocess.run(
            [
                "go", "build", "-mod=readonly", "-trimpath", "-buildvcs=false",
                "-ldflags", f"-s -w -X github.com/knowsuchagency/mcp2cli/v4/internal/cli.version={builder.metadata.version}",
                "-o", str(binary), ".",
            ],
            env=dict(os.environ, GOOS=goos, GOARCH=goarch, CGO_ENABLED="0", GOWORK="off"),
            check=True,
        )
        binary.chmod(0o755)
        data = builder.get_default_build_data()
        data.update(
            tag=f"py3-none-{platform}",
            pure_python=False,
            shared_scripts={str(binary): binary.name},
        )
        return Path(builder.build_standard(wheel_directory, **data)).name
