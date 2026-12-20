"""The simulated cloud behind ``--simulate``, shared with the test suite.

It implements the provider contract with local folders and local processes. It imports no
Google library, opens no connection, and ISOLATES NOTHING. Its timings say nothing about
Google Cloud.
"""

from __future__ import annotations

from importlib import resources
from pathlib import Path

from ..config import Config, LocalFile, Policy
from ..errors import InvalidInput
from ..provider import Provider

EXAMPLE = "example:"
EXAMPLES = ("split", "fail", "slow")

# Made-up names only. Nothing here can name a real project, and no configuration is read.
PROJECT = "simulated-project"
CONFIG = Config(
    project=PROJECT,
    region="us-central1",
    bucket="simulated-bucket",
    worker_identity=f"worker@{PROJECT}.iam.gserviceaccount.com",
    submitter_identity=f"submitter@{PROJECT}.iam.gserviceaccount.com",
    image="python:3.12-slim@sha256:" + "0" * 64,
    policy=Policy(),
    simulated=True,
)


def example(name: str) -> LocalFile:
    """A built-in script, named as ``example:NAME`` on the command line."""
    short = name.removeprefix(EXAMPLE)
    if short not in EXAMPLES:
        raise InvalidInput(
            "unknown_example",
            f"there is no example {short[:40]!r}; use one of: "
            + ", ".join(EXAMPLE + item for item in EXAMPLES),
        )
    folder = resources.files(__package__).joinpath("examples")
    return LocalFile(f"{short}.py", folder.joinpath(f"{short}.py").read_bytes())


def connect(folder: Path) -> Provider:
    from .cloud import FakeCloud

    return FakeCloud(folder, mode="spawn", tidy=True, made_up_secrets=True)
