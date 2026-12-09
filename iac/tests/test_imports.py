import json
import tarfile
from importlib.metadata import version
from pathlib import Path

import pytest

from lab import PROJECT_DIR

IMPORTS_DIR = PROJECT_DIR / "lab" / "imports"

# Each generated package bundles a jsii assembly, whose package.json lists the
# library versions (cdktn or cdk8s, and constructs) that the CLI compiled it
# against. These come from the CLI, not from poetry.lock.
ASSEMBLIES = sorted(IMPORTS_DIR.rglob("*.jsii.tgz"))


def compiled_against(assembly: Path) -> dict[str, str]:
    with tarfile.open(assembly) as tar:
        for member in tar:
            if member.name == "package/package.json":
                file = tar.extractfile(member)
                assert file is not None
                return json.load(file)["dependencies"]
    raise AssertionError(f"{assembly} has no package.json")


def caret_series(version: str) -> tuple[str, ...]:
    """
    Returns the part of `version` that a caret (`^`) range holds fixed: the
    major version, or the minor version below 1.0. jsii libraries declare their
    dependencies with caret ranges, e.g. `cdk8s-plus-29` requires
    `cdk8s>=2.68.11,<3.0.0`.
    """
    major, minor, *_ = version.split(".")
    return (major,) if major != "0" else (major, minor)


class TestImports:
    def test_are_generated(self) -> None:
        assert ASSEMBLIES, f"no imports in {IMPORTS_DIR}; run `labcli sync-imports`"

    @pytest.mark.parametrize(
        "assembly", ASSEMBLIES, ids=lambda p: str(p.relative_to(IMPORTS_DIR))
    )
    def test_match_the_installed_libraries(self, assembly: Path) -> None:
        # The installed Python libraries run the generated code, so they must
        # be compatible with the libraries it was compiled against.
        for name, generated in compiled_against(assembly).items():
            installed = version(name)
            assert caret_series(installed) == caret_series(generated), (
                f"{assembly.name} was generated against {name} {generated}, "
                f"but {name} {installed} is installed. Keep {name} in "
                "pyproject.toml compatible with the version bundled with the "
                "CLI in flake.lock."
            )
