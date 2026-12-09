import ctypes
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer
from rich import print

from lab import PROJECT_DIR

GENERATED_PACKAGE_NAME = "lab.imports"

# If any of these files change, imports must be regenerated:
#
#   - cdk8s.yaml: kubernetes imports
#   - cdktf.json: terraform providers and modules
#   - poetry.lock: cdktn and cdk8s library versions
#   - ../flake.lock: cdktn and cdk8s CLI versions
LOCKFILES = ("cdktf.json", "cdk8s.yaml", "poetry.lock", "../flake.lock")

STAMP_FILE = ".labcli-imports-digest"

# Files that record what has been generated. They're written last, which
# ensures that a partially complete copy is not restored.
#
#   - STAMP_FILE: written by this command. Holds the digest of the lockfiles
#     that the imports were generated from, to enable skipping if the inputs
#     are unchanged.
#   - constraints.json: written by `cdktn get`. Records the versions of the
#     modules, providers, cdktn, and Terraform. `cdktn get` skips each
#     provider or module whose version is unchanged, if cdktn and Terraform
#     are also unchanged.
MARKER_FILES = (STAMP_FILE, "constraints.json")

# How many generated imports to keep in the cache. Each is about 230MB. The
# cache is keyed by the digest of the lockfiles. Keeping more than one lets
# checkouts on branches with different pins each find an exact match.
CACHE_ENTRIES = 3


@contextmanager
def missing_imports_hint() -> Generator[None]:
    """
    Wraps imports of the generated package and prints on error.
    """
    try:
        yield
    except ModuleNotFoundError as e:
        name = e.name or ""
        if name != GENERATED_PACKAGE_NAME and not name.startswith(
            f"{GENERATED_PACKAGE_NAME}."
        ):
            raise
        print(
            f"[red]The generated `{GENERATED_PACKAGE_NAME}` package is missing. "
            "Run `labcli sync-imports`.[/red]"
        )
        raise typer.Exit(1) from e


def inputs_digest(iac_dir: Path) -> str:
    """
    Hashes the files, relative to `iac_dir`, that pin import versions.
    """
    digest = hashlib.sha256()
    for name in LOCKFILES:
        digest.update(name.encode())
        digest.update((iac_dir / name).read_bytes())
    return digest.hexdigest()


def cache_dir() -> Path:
    """
    Returns the directory of cached imports, keyed by `inputs_digest`.
    """
    cache_home = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(cache_home) / "lab" / "imports"


def cached_entries(cache: Path) -> list[Path]:
    """
    Lists complete cache entries, most recently used first.
    """
    if not cache.is_dir():
        return []
    # Ignore staging directories from `store_cached`.
    entries = [p for p in cache.iterdir() if not p.name.startswith(".tmp-")]
    return sorted(entries, key=lambda path: path.stat().st_mtime, reverse=True)


# On Linux, `shutil.copy2` already clones where the filesystem supports it
# (e.g. btrfs, XFS), through copy_file_range(2). On macOS it uses fcopyfile(3),
# which can't clone. clonefile(2) clones on APFS, but the standard library
# doesn't wrap it, so it must be called through ctypes.
_clonefile: Callable[[bytes, bytes, int], int] | None = None
if sys.platform == "darwin":
    _clonefile = ctypes.CDLL(None).clonefile
    _clonefile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32)
    _clonefile.restype = ctypes.c_int


type StrPath = str | os.PathLike[str]


def clone_file(src: StrPath, dst: StrPath) -> StrPath:
    """
    Copies `src` to `dst` as a copy-on-write clone, falling back to a full copy
    if the filesystem can't clone it. (e.g. ext4, or across filesystems)

    A drop-in replacement for `shutil.copy2`, e.g. in `shutil.copytree`.
    """
    # `_clonefile` is only set on macOS. It returns 0 on success.
    if (
        _clonefile is not None
        and _clonefile(os.fsencode(src), os.fsencode(dst), 0) == 0
    ):
        return dst
    # Not on macOS, or clonefile(2) failed.
    return shutil.copy2(src, dst)


def copy_from_cache(entry: Path, output: Path) -> None:
    """
    Replaces `output` with the cached `entry`.
    """
    shutil.rmtree(output, ignore_errors=True)
    shutil.copytree(
        entry,
        output,
        ignore=shutil.ignore_patterns(*MARKER_FILES),
        copy_function=clone_file,
    )
    for name in MARKER_FILES:
        if (entry / name).exists():
            clone_file(entry / name, output / name)
    # Mark as the most recently used.
    entry.touch()


def store_cached(output: Path, entry: Path, keep: int) -> None:
    """
    Copies `output` into the cache as `entry`, then removes all but the `keep`
    most recently used entries.
    """
    entry.parent.mkdir(parents=True, exist_ok=True)
    # Stage the copy and rename it into place, which is atomic.
    staging = Path(tempfile.mkdtemp(prefix=".tmp-", dir=entry.parent))
    try:
        shutil.copytree(output, staging, dirs_exist_ok=True, copy_function=clone_file)
        shutil.rmtree(entry, ignore_errors=True)
        staging.rename(entry)
    except OSError:
        # Another run stored this entry first.
        shutil.rmtree(staging, ignore_errors=True)
        if not entry.is_dir():
            raise
    # Mark as the most recently used.
    entry.touch()

    for old in cached_entries(entry.parent)[keep:]:
        shutil.rmtree(old, ignore_errors=True)


def sync_imports(
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Regenerate even if the imports look up to date or are cached.",
        ),
    ] = False,
    cache_entries: Annotated[
        int,
        typer.Option(
            min=1,
            help="How many generated imports to keep in the cache.",
        ),
    ] = CACHE_ENTRIES,
) -> None:
    """
    Generates or updates the cdktn and cdk8s `lab.imports` package.

    Copies the imports from $XDG_CACHE_HOME/lab/imports if they were generated
    from the same pins. Copies are copy-on-write clones where the filesystem
    supports them (APFS, btrfs, XFS), so they share disk space with the cache.
    Otherwise, regenerates them, starting from the most recently cached imports
    so that `cdktn get` can skip unchanged providers.

    Regenerating requires `cdktn` and `cdk8s` on PATH.
    """
    output = PROJECT_DIR.joinpath(*GENERATED_PACKAGE_NAME.split("."))
    stamp = output / STAMP_FILE
    digest = inputs_digest(PROJECT_DIR)

    if not force and stamp.exists() and stamp.read_text() == digest:
        print(f"[green]Imports in {output} are up to date.[/green]")
        return

    cache = cache_dir()
    entry = cache / digest
    if not force and entry.is_dir():
        copy_from_cache(entry, output)
        print(f"[green]Copied cached imports from {entry} to {output}.[/green]")
        return

    for tool in ("cdktn", "cdk8s"):
        if shutil.which(tool) is None:
            print(f"[red]`{tool}` not found on PATH.[/red]")
            raise typer.Exit(1)

    # Start new checkouts from the most recently cached imports. `cdktn get`
    # skips providers that haven't changed.
    previous = cached_entries(cache)
    if not force and not output.exists() and previous:
        print(f"[green]Updating cached imports from {previous[0]}.[/green]")
        copy_from_cache(previous[0], output)

    # Remove stamp first, so failed/interrupted runs don't look up-to-date.
    output.mkdir(parents=True, exist_ok=True)
    stamp.unlink(missing_ok=True)

    commands = [
        ["cdktn", "get", "--output", str(output)] + (["--force"] if force else []),
        # cdk8s import has no --force. It regenerates every time.
        # --no-save: don't rewrite the pinned imports in cdk8s.yaml.
        ["cdk8s", "import", "--no-save", "--output", str(output)],
    ]
    for command in commands:
        try:
            subprocess.run(command, cwd=PROJECT_DIR, check=True)
        except subprocess.CalledProcessError as e:
            print(f"[red]`{' '.join(command[:2])}` failed (exit {e.returncode}).[/red]")
            raise typer.Exit(1) from e

    stamp.write_text(digest)
    print(f"[green]Generated imports in {output}.[/green]")
    store_cached(output, entry, keep=cache_entries)


def register_sync_imports_cli(app: typer.Typer) -> None:
    app.command("sync-imports")(sync_imports)
