"""Caddy listener selection must preserve the installer's default behavior."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest


pytestmark = pytest.mark.skipif(
    os.name == "nt" or not shutil.which("bash"), reason="Ubuntu installer shell helpers"
)
SOURCE = (Path(__file__).parents[1] / "deploy/mira-server/install.sh").read_text(encoding="utf-8")


def function(name):
    return re.search(rf"^{name}\(\) {{\n.*?^}}", SOURCE, re.M | re.S).group(0)


@pytest.mark.parametrize("address,valid", [
    ("10.0.0.42", True), ("127.0.0.1", True), ("0.0.0.0", True),
    ("256.1.2.3", False), ("10.0.0", False), ("01.2.3.4", False),
    ("localhost", False), ("10.0.0.1:443", False), ("10.0.0.1\nbind 0.0.0.0", False),
])
def test_bind_address_validation(address, valid):
    result = subprocess.run(
        ["bash", "-eu", "-c", function("valid_bind_ip") + '\nvalid_bind_ip "$1"', "test", address],
        capture_output=True, text=True,
    )
    assert (result.returncode == 0) is valid, result.stderr


@pytest.mark.parametrize("mode", ["lan", "public"])
@pytest.mark.parametrize("address", ["", "10.0.0.42"])
def test_caddy_binding_is_explicit_and_optional(mode, address):
    result = subprocess.run(
        ["bash", "-eu", "-c", function("render_caddy_site") + "\nrender_caddy_site"],
        env={**os.environ, "S_mode": mode, "S_ip": "10.0.0.42",
             "S_domain": "mira.example.test", "S_bind_ip": address},
        capture_output=True, text=True, check=True,
    )
    lines = result.stdout.splitlines()
    assert [line.strip() for line in lines if line.strip().startswith("bind ")] == (
        [f"bind {address}"] if address else []
    )
    assert ("\ttls internal" in lines) == (mode == "lan")
    assert "\treverse_proxy 127.0.0.1:8740 {" in lines
