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


def minor(version: str) -> tuple[str, ...]:
    return tuple(version.split(".")[:2])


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
            assert minor(installed) == minor(generated), (
                f"{assembly.name} was generated against {name} {generated}, "
                f"but {name} {installed} is installed. Keep {name} in "
                "pyproject.toml on the minor version bundled with the CLI "
                "in flake.lock."
            )
