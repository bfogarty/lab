import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import typer

from lab.cli import sync_imports as sync_module
from lab.cli.sync_imports import CACHE_ENTRIES, STAMP_FILE, clone_file, sync_imports


class TestCloneFile:
    @pytest.fixture
    def src(self, tmp_path: Path) -> Path:
        src = tmp_path / "src.py"
        src.write_text("generated")
        src.chmod(0o640)
        os.utime(src, (1_000_000, 1_000_000))
        return src

    def assert_copied(self, src: Path, dst: Path) -> None:
        assert dst.read_text() == "generated"
        assert dst.stat().st_mode == src.stat().st_mode
        assert dst.stat().st_mtime == src.stat().st_mtime
        assert dst.stat().st_ino != src.stat().st_ino

    def test_copies_contents_and_metadata(self, src: Path, tmp_path: Path) -> None:
        dst = tmp_path / "dst.py"

        assert clone_file(src, dst) == dst

        self.assert_copied(src, dst)

    def test_writing_the_copy_leaves_the_source(
        self, src: Path, tmp_path: Path
    ) -> None:
        dst = tmp_path / "dst.py"
        clone_file(src, dst)

        with dst.open("r+") as f:
            f.write("rewritten")

        assert src.read_text() == "generated"

    def test_overwrites_an_existing_file(self, src: Path, tmp_path: Path) -> None:
        dst = tmp_path / "dst.py"
        dst.write_text("stale")

        clone_file(src, dst)

        self.assert_copied(src, dst)

    def test_falls_back_to_copying(
        self, src: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # clonefile(2) returns -1 on failure.
        monkeypatch.setattr(sync_module, "_clonefile", lambda src, dst, flags: -1)
        dst = tmp_path / "dst.py"

        clone_file(src, dst)

        self.assert_copied(src, dst)


class TestSyncImports:
    @pytest.fixture
    def iac_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        iac_dir = tmp_path / "iac"
        iac_dir.mkdir()
        (iac_dir / "cdktf.json").write_text('{"terraformProviders": ["a/b@1"]}')
        (iac_dir / "cdk8s.yaml").write_text("imports: [k8s@1.29.0]")
        (iac_dir / "poetry.lock").write_text('[[package]]\nname = "cdktn"')
        (tmp_path / "flake.lock").write_text('{"nodes": {}}')
        monkeypatch.setattr(sync_module, "PROJECT_DIR", iac_dir)
        return iac_dir

    @pytest.fixture(autouse=True)
    def cache(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        return tmp_path / "cache" / "lab" / "imports"

    @pytest.fixture
    def run(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], Any]]:
        calls: list[tuple[list[str], Any]] = []

        def fake_run(command: list[str], cwd: Path, check: bool) -> None:
            assert check
            calls.append((command, cwd))
            # Simulate generated output.
            output = Path(command[command.index("--output") + 1])
            (output / f"{command[0]}.py").write_text("generated")

        monkeypatch.setattr(sync_module.subprocess, "run", fake_run)
        monkeypatch.setattr(sync_module.shutil, "which", lambda tool: f"/bin/{tool}")
        return calls

    @pytest.fixture
    def output(self, iac_dir: Path) -> Path:
        # Generated into the `lab.imports` package.
        return iac_dir / "lab" / "imports"

    def test_generates_into_the_package_from_the_pins(
        self, iac_dir: Path, run: list, output: Path
    ) -> None:
        sync_imports(force=False)

        assert run == [
            (["cdktn", "get", "--output", str(output)], iac_dir),
            (["cdk8s", "import", "--no-save", "--output", str(output)], iac_dir),
        ]
        assert (output / STAMP_FILE).exists()

    def test_skips_when_pins_are_unchanged(
        self, iac_dir: Path, run: list, output: Path
    ) -> None:
        sync_imports(force=False)
        run.clear()

        sync_imports(force=False)

        assert run == []

    def test_force_regenerates_everything(
        self, iac_dir: Path, run: list, output: Path
    ) -> None:
        sync_imports(force=False)
        run.clear()

        sync_imports(force=True)

        assert [command for command, _ in run] == [
            ["cdktn", "get", "--output", str(output), "--force"],
            ["cdk8s", "import", "--no-save", "--output", str(output)],
        ]

    def test_regenerates_when_a_pin_changes(
        self, iac_dir: Path, run: list, output: Path
    ) -> None:
        sync_imports(force=False)
        run.clear()

        (iac_dir / "cdktf.json").write_text('{"terraformProviders": ["a/b@2"]}')
        sync_imports(force=False)

        assert len(run) == 2

    @pytest.mark.parametrize("lockfile", ["cdk8s.yaml", "../flake.lock"])
    def test_regenerates_when_a_lockfile_changes(
        self, iac_dir: Path, run: list, output: Path, lockfile: str
    ) -> None:
        sync_imports(force=False)
        run.clear()

        (iac_dir / lockfile).write_text("updated")
        sync_imports(force=False)

        assert len(run) == 2

    def test_skips_when_only_python_libraries_change(
        self, iac_dir: Path, run: list, output: Path
    ) -> None:
        sync_imports(force=False)
        run.clear()

        # The CLIs generate against their bundled libraries, not these.
        (iac_dir / "poetry.lock").write_text('[[package]]\nname = "cdktn"\n# bumped')
        sync_imports(force=False)

        assert run == []

    def test_failed_generation_leaves_no_stamp(
        self,
        iac_dir: Path,
        run: list,
        output: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sync_imports(force=False)

        def failing_run(command: list[str], cwd: Path, check: bool) -> None:
            raise subprocess.CalledProcessError(1, command)

        monkeypatch.setattr(sync_module.subprocess, "run", failing_run)
        with pytest.raises(typer.Exit):
            sync_imports(force=True)

        assert not (output / STAMP_FILE).exists()

    def test_new_checkouts_copy_cached_imports(
        self, iac_dir: Path, run: list, output: Path
    ) -> None:
        sync_imports(force=False)
        run.clear()

        # A new checkout has no generated imports.
        shutil.rmtree(output)
        sync_imports(force=False)

        assert run == []
        assert (output / "cdktn.py").read_text() == "generated"
        assert (output / "cdk8s.py").read_text() == "generated"
        assert (output / STAMP_FILE).exists()

    def test_cached_imports_replace_stale_ones(
        self, iac_dir: Path, run: list, output: Path
    ) -> None:
        sync_imports(force=False)
        cdktf = (iac_dir / "cdktf.json").read_text()
        (iac_dir / "cdktf.json").write_text('{"terraformProviders": ["a/b@2"]}')
        sync_imports(force=False)
        (output / "stale.py").write_text("from a/b@2")
        run.clear()

        # Switch back to the first pins, which are still cached.
        (iac_dir / "cdktf.json").write_text(cdktf)
        sync_imports(force=False)

        assert run == []
        assert not (output / "stale.py").exists()

    def test_force_ignores_the_cache(
        self, iac_dir: Path, run: list, output: Path
    ) -> None:
        sync_imports(force=False)
        shutil.rmtree(output)
        run.clear()

        sync_imports(force=True)

        assert len(run) == 2

    def test_failed_generation_is_not_cached(
        self,
        iac_dir: Path,
        run: list,
        output: Path,
        cache: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def failing_run(command: list[str], cwd: Path, check: bool) -> None:
            raise subprocess.CalledProcessError(1, command)

        monkeypatch.setattr(sync_module.subprocess, "run", failing_run)
        with pytest.raises(typer.Exit):
            sync_imports(force=False)

        assert not cache.exists() or list(cache.iterdir()) == []

    def test_new_checkouts_update_the_newest_cached_imports(
        self,
        iac_dir: Path,
        run: list,
        output: Path,
        cache: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sync_imports(force=False)
        # Written by `cdktn get`.
        (output / "constraints.json").write_text('{"providers": {"a/b": "1"}}')
        sync_imports(force=True)
        run.clear()

        # Simulate a new checkout with pins that aren't cached.
        shutil.rmtree(output)
        (iac_dir / "../flake.lock").write_text("updated")
        fake_run = sync_module.subprocess.run
        constraints_seen: list[bool] = []

        def recording_run(command: list[str], cwd: Path, check: bool) -> None:
            constraints_seen.append((output / "constraints.json").exists())
            fake_run(command, cwd, check)

        monkeypatch.setattr(sync_module.subprocess, "run", recording_run)
        sync_imports(force=False)

        # cdktn must run without --force to skip unchanged providers.
        assert [command for command, _ in run] == [
            ["cdktn", "get", "--output", str(output)],
            ["cdk8s", "import", "--no-save", "--output", str(output)],
        ]
        assert constraints_seen == [True, True]
        digest = sync_module.inputs_digest(iac_dir)
        assert (output / STAMP_FILE).read_text() == digest
        assert (cache / digest).is_dir()

    def test_force_starts_from_empty_imports(
        self, iac_dir: Path, run: list, output: Path
    ) -> None:
        sync_imports(force=False)
        shutil.rmtree(output)
        (iac_dir / "../flake.lock").write_text("updated")

        sync_imports(force=True)

        assert sorted(p.name for p in output.iterdir()) == [
            STAMP_FILE,
            "cdk8s.py",
            "cdktn.py",
        ]

    @pytest.mark.parametrize("keep", [1, 2])
    def test_cache_entries_sets_how_many_are_kept(
        self, iac_dir: Path, run: list, output: Path, cache: Path, keep: int
    ) -> None:
        for version in range(keep + 2):
            (iac_dir / "../flake.lock").write_text(f"version {version}")
            sync_imports(force=False, cache_entries=keep)

        entries = [e.name for e in cache.iterdir()]
        assert len(entries) == keep
        assert sync_module.inputs_digest(iac_dir) in entries

    def test_keeps_only_recent_cache_entries(
        self, iac_dir: Path, run: list, output: Path, cache: Path
    ) -> None:
        for version in range(CACHE_ENTRIES + 2):
            (iac_dir / "../flake.lock").write_text(f"version {version}")
            sync_imports(force=False)

        entries = list(cache.iterdir())
        assert len(entries) == CACHE_ENTRIES
        assert sync_module.inputs_digest(iac_dir) in [e.name for e in entries]

    def test_requires_the_clis(
        self,
        iac_dir: Path,
        run: list,
        output: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(sync_module.shutil, "which", lambda tool: None)

        with pytest.raises(typer.Exit):
            sync_imports(force=False)

        assert run == []
