#!/usr/bin/env python3
"""Golden-file and offline behavioral tests for hacman."""

from __future__ import annotations

import difflib
import fcntl
import os
from pathlib import Path
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time


class Suite:
    """Small assertion harness that preserves the shell suite's output style."""

    def __init__(self) -> None:
        self.root = Path(__file__).resolve().parent
        build_dir = Path(os.environ.get("BUILD_DIR", self.root / "build"))
        selected = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BIN")
        self.binary = Path(selected) if selected else build_dir / "hacman"
        if not self.binary.is_absolute():
            self.binary = (Path.cwd() / self.binary).resolve()
        self.gold_mode = os.environ.get("GOLD", "check")
        self.debug = bool(os.environ.get("DEBUG"))
        self.base_env = os.environ.copy()
        self.base_env.pop("HACMAN", None)
        self.base_env.pop("HACMAN_DEBUG", None)
        # Background cleanup workers outlive the run that spawned them; keep
        # them out of every test except the ones that exercise them.
        self.base_env["HACMAN_GC"] = "0"
        self.failures = 0
        self.assertions = 0
        self.output = ""
        self.temp: Path

    def log_debug(self) -> None:
        """Report the resolved paths without enabling shell-style tracing."""
        if self.debug:
            print(f"[dbg][tests.py] ROOT_DIR={self.root}", file=sys.stderr)
            print(f"[dbg][tests.py] BIN={self.binary}", file=sys.stderr)

    def ensure_binary(self) -> None:
        """Build the default binary when no executable was supplied."""
        if not self.binary.is_file() or not os.access(self.binary, os.X_OK):
            subprocess.run([str(self.root / "build.sh")], cwd=self.root, check=True)

    def command_env(
        self,
        updates: dict[str, str] | None = None,
        remove: tuple[str, ...] = (),
    ) -> dict[str, str]:
        """Return an isolated environment for one child process."""
        env = self.base_env.copy()
        for name in remove:
            env.pop(name, None)
        if updates:
            env.update(updates)
        return env

    def run(
        self,
        argv: list[str | Path],
        *,
        env: dict[str, str] | None = None,
        stdin: str | None = None,
        stderr_to_stdout: bool = True,
        timeout: float = 15,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run a command (from the repository root by default) and capture output."""
        command = [str(arg) for arg in argv]
        if self.debug:
            print(f"[dbg][tests.py] run: {command!r}", file=sys.stderr)
        result = subprocess.run(
            command,
            cwd=cwd or self.root,
            env=env or self.base_env,
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if stderr_to_stdout else subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
        self.output = result.stdout
        return result

    def hacman(
        self,
        *args: str | Path,
        env: dict[str, str] | None = None,
        stdin: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Invoke the selected hacman binary."""
        return self.run([self.binary, *args], env=env, stdin=stdin)

    @staticmethod
    def indent(text: str) -> str:
        """Format captured child output beneath a failure message."""
        return "".join(f"    | {line}\n" for line in text.rstrip("\n").split("\n"))

    def fail(self, message: str, details: str = "") -> None:
        """Record a failure while allowing independent assertions to continue."""
        self.failures += 1
        print(f"[test] FAILED: {message}", file=sys.stderr)
        if details:
            print(self.indent(details), end="", file=sys.stderr)

    def ok(self, name: str) -> None:
        """Print one successful assertion in the established test format."""
        print(f"[test] ok: {name}")

    def check(self, name: str, condition: bool, details: str = "") -> bool:
        """Count and report one boolean assertion."""
        self.assertions += 1
        if condition:
            self.ok(name)
            return True
        self.fail(name, details)
        return False

    def expect(
        self,
        name: str,
        status: int,
        argv: list[str | Path],
        *,
        env: dict[str, str] | None = None,
        stdin: str | None = None,
    ) -> bool:
        """Run a command, retain its output, and assert its exit status."""
        result = self.run(argv, env=env, stdin=stdin)
        return self.check(
            name,
            result.returncode == status,
            f"exit code {result.returncode}, expected {status}\n{result.stdout}",
        )

    def expect_hacman(
        self,
        name: str,
        status: int,
        *args: str | Path,
        env: dict[str, str] | None = None,
        stdin: str | None = None,
    ) -> bool:
        """Assert the exit status of the selected hacman binary."""
        return self.expect(name, status, [self.binary, *args], env=env, stdin=stdin)

    def contains(self, name: str, needle: str) -> bool:
        """Assert that the most recently captured output contains text."""
        return self.check(
            name,
            needle in self.output,
            f"output does not contain {needle!r}\n{self.output}",
        )

    def missing(self, name: str, needle: str) -> bool:
        """Assert that the most recently captured output omits text."""
        return self.check(
            name,
            needle not in self.output,
            f"output unexpectedly contains {needle!r}\n{self.output}",
        )

    @staticmethod
    def write(path: Path, content: str, executable: bool = False) -> None:
        """Create a UTF-8 fixture, optionally marking it executable."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        if executable:
            path.chmod(0o755)

    @staticmethod
    def line_count(path: Path) -> int:
        """Count text lines in a small test artifact."""
        return len(path.read_text(encoding="utf-8").splitlines())

    def plan(self, path: Path) -> subprocess.CompletedProcess[str]:
        """Produce a reproducible plan under the golden-test environment."""
        env = self.command_env(
            {"HOME": "/home/hacman-test"},
            ("XDG_CACHE_HOME", "HACMAN_CACHE", "HACMAN_TEST_UNSET"),
        )
        try:
            argument: Path = path.relative_to(self.root)
        except ValueError:
            argument = path
        return self.hacman("--plan", argument, env=env)

    def normalize_plan(self, output: str) -> str:
        """Replace cache identifiers that depend on the file bytes, path or version."""
        output = output.replace(str(self.root), "<root>")
        output = re.sub(r"\bp-[0-9a-f]{16}", "p-<source-path-hash>", output)
        output = re.sub(r"\bc-[0-9a-f]{16}", "c-<identity-hash>", output)
        output = re.sub(
            r"^cache-identity: siml:[0-9a-f]{16} hacman:\S+$",
            "cache-identity: siml:<hash> hacman:<version>",
            output,
            flags=re.MULTILINE,
        )
        return output.rstrip("\n") + "\n"

    def golden_tests(self) -> bool:
        """Compare every parser fixture with its deterministic plan."""
        for siml in sorted((self.root / "tests").glob("*.siml")):
            gold = siml.with_suffix(".gold")
            wanted = 1 if siml.name.startswith("xfail_") else 0
            result = self.plan(siml)
            got = self.normalize_plan(result.stdout)

            if self.gold_mode == "update":
                gold.write_text(got, encoding="utf-8")
                print(f"[test] updated: {gold.relative_to(self.root)}")
                continue

            relative = siml.relative_to(self.root)
            self.assertions += 1
            if result.returncode != wanted:
                self.fail(
                    f"{relative}: exit code {result.returncode}, expected {wanted}",
                    got,
                )
                continue
            if not gold.exists():
                self.fail(
                    f"{relative}: no golden file at {gold.relative_to(self.root)}"
                )
                continue
            expected = gold.read_text(encoding="utf-8")
            if got != expected:
                diff = "".join(
                    difflib.unified_diff(
                        expected.splitlines(keepends=True),
                        got.splitlines(keepends=True),
                        fromfile=str(gold.relative_to(self.root)),
                        tofile="actual",
                    )
                )
                self.fail(
                    f"{relative}: plan differs from {gold.relative_to(self.root)}", diff
                )
            else:
                self.ok(str(relative))
        return self.gold_mode == "update"

    @staticmethod
    def merge_snapshot(path: Path) -> bool:
        """Identify untracked conflict snapshots left beside real examples."""
        return bool(
            re.search(r"_(?:BASE|LOCAL|REMOTE|BACKUP)_[0-9]+\.siml$", path.name)
        )

    def example_plans(self) -> None:
        """Ensure each shipped example resolves without performing work."""
        unsandboxed = []
        for siml in sorted((self.root / "examples").glob("*.siml")):
            if self.merge_snapshot(siml):
                continue
            result = self.plan(siml)
            relative = siml.relative_to(self.root)
            self.check(f"{relative} plans", result.returncode == 0, result.stdout)
            if "sandboxed: true\n" not in result.stdout:
                unsandboxed.append(str(relative))
        self.check(
            "all shipped examples use the default sandbox",
            not unsandboxed,
            "\n".join(unsandboxed),
        )

    def input_tests(self) -> None:
        """Cover environment options, stdin, and cache-path selection."""
        hacman_path = self.temp / "hacman-path"
        hacman_path.mkdir()
        (hacman_path / "hacman").symlink_to(self.binary)
        env = self.command_env(
            {
                "PATH": f"{hacman_path}:{self.base_env.get('PATH', '')}",
                "HACMAN": "--help",
            }
        )
        self.expect(
            "HACMAN passes --help through an executable project",
            0,
            [self.root / "examples/hello-c.siml"],
            env=env,
        )
        self.contains("HACMAN help prints usage", "usage: hacman [OPTIONS] FILE")
        for variable in (
            "HACMAN_CACHE",
            "HACMAN_DEBUG",
            "HACMAN_GC",
            "HACMAN_KEEP_TEMP",
            "HACMAN_NAME",
            "HACMAN_WORKDIR",
            "HACMAN_URL",
            "HACMAN_CHECK",
            "HACMAN_VERSION",
            "HACMAN_PREVIOUS",
            "HACMAN_RESPONSE",
            "HACMAN_CC",
            "HACMAN_STATIC",
            "HACMAN_GLIBC",
        ):
            self.contains(f"help lists {variable}", variable)

        env = self.command_env({"HACMAN": '--plan --cache "/tmp/hacman env cache"'})
        self.expect_hacman(
            "HACMAN accepts multiple and quoted options",
            0,
            "tests/minimal.siml",
            env=env,
        )
        self.contains(
            "quoted HACMAN value stays one argument",
            "cache-file: /tmp/hacman env cache/",
        )

        env = self.command_env({"HACMAN": "--plan --cache /tmp/hacman-env-cache"})
        self.expect_hacman(
            "command-line option overrides HACMAN value",
            0,
            "--cache",
            "/tmp/hacman-cli-cache",
            "tests/minimal.siml",
            env=env,
        )
        self.contains("command-line cache wins", "cache-file: /tmp/hacman-cli-cache/")
        self.missing("environment cache loses", "/tmp/hacman-env-cache/")

        env = self.command_env({"HACMAN": '--cache "unterminated'})
        self.expect_hacman(
            "unterminated HACMAN quote is rejected", 1, "tests/minimal.siml", env=env
        )
        self.contains(
            "unterminated HACMAN quote is explained",
            "HACMAN contains an unterminated quote",
        )

        env = self.command_env({"HACMAN": "--verbose not-an-option"})
        self.expect_hacman(
            "HACMAN positional argument is rejected", 1, "tests/minimal.siml", env=env
        )
        self.contains("HACMAN is options-only", "HACMAN may contain options only")

        self.expect_hacman(
            "stdin input via -", 0, "--plan", "-", stdin="url: https://example.com/x\n"
        )
        self.contains("stdin project is planned", "url: https://example.com/x")
        self.expect_hacman(
            "a missing file argument is a usage error",
            1,
            "--plan",
            stdin="url: https://example.com/x\n",
        )
        self.contains("missing file argument is explained", "no project file given")

        env = self.command_env(
            {"HOME": "/home/cache-test", "XDG_CACHE_HOME": "/tmp/xdg-cache"}
        )
        self.expect_hacman(
            "default cache stays below HOME", 0, "--plan", "tests/minimal.siml", env=env
        )
        self.contains(
            "default cache uses ~/.cache/hacman",
            "cache-file: /home/cache-test/.cache/hacman/",
        )
        self.missing("XDG cache path is ignored", "/tmp/xdg-cache")

        # Empty settings retain their defaults, and similarly prefixed names
        # must never be mistaken for the four cached startup variables.
        env = self.command_env(
            {
                "HACMAN": "",
                "HACMAN_DEBUG": "",
                "HACMAN_CACHE": "",
                "HOME": "/home/environment-scan",
                "HACMAN_OPTIONS": "--no-such-option",
                "HACMAN_DEBUGGER": "invalid",
                "HACMAN_CACHE_BACKUP": "/tmp/wrong-cache",
                "HOME_BACKUP": "/home/wrong-home",
            }
        )
        self.expect_hacman(
            "environment scan distinguishes empty settings and name prefixes",
            0,
            "--plan",
            "tests/command_bin_path.siml",
            env=env,
        )
        self.contains(
            "empty cache setting falls back to HOME",
            "cache-file: /home/environment-scan/.cache/hacman/",
        )
        self.contains(
            "{{HOME}} expansion reuses the exact HOME value",
            "bin-path: /home/environment-scan/.cargo/bin/cargo",
        )

        env = self.command_env(
            {"HACMAN_CACHE": "/tmp/selected-cache"}, remove=("HOME",)
        )
        self.expect_hacman(
            "environment cache override does not need HOME",
            0,
            "--plan",
            "tests/minimal.siml",
            env=env,
        )
        self.contains(
            "environment cache override is selected", "cache-file: /tmp/selected-cache/"
        )

        # A subprocess environment dict cannot represent duplicate names.
        # execve a raw vector to verify getenv's first-match behavior, including
        # empty first values that must not be replaced by later duplicates.
        raw_environment = """
import ctypes, os, sys
values = [b'HACMAN=--plan', b'HACMAN=--no-such-option',
          b'HACMAN_DEBUG=', b'HACMAN_DEBUG=invalid',
          b'HACMAN_CACHE=', b'HACMAN_CACHE=/tmp/wrong-cache',
          b'HOME=/home/first-match', b'HOME=/home/wrong-home']
values += [os.fsencode(k + '=' + v) for k, v in os.environ.items()
           if k not in ('HACMAN', 'HACMAN_DEBUG', 'HACMAN_CACHE', 'HOME')]
vector = lambda items: (ctypes.c_char_p * (len(items) + 1))(*items, None)
args = vector([os.fsencode(arg) for arg in sys.argv[1:]])
ctypes.CDLL(None, use_errno=True).execve(args[0], args, vector(values))
raise OSError(ctypes.get_errno(), 'execve failed')
"""
        self.expect(
            "duplicate startup variables retain their first value",
            0,
            [
                sys.executable,
                "-c",
                raw_environment,
                self.binary,
                "tests/command_bin_path.siml",
            ],
        )
        self.contains(
            "first empty cache value still uses the first HOME",
            "cache-file: /home/first-match/.cache/hacman/",
        )
        self.contains(
            "first HOME is used for expansion",
            "bin-path: /home/first-match/.cargo/bin/cargo",
        )

        env = self.command_env(remove=("HOME", "HACMAN_CACHE"))
        self.expect_hacman(
            "missing HOME without a cache override is an error",
            1,
            "--plan",
            "tests/minimal.siml",
            env=env,
        )
        self.contains(
            "missing HOME explains cache overrides",
            "HOME is not set; use --cache or HACMAN_CACHE",
        )

    def self_hash_tests(self) -> None:
        """The version ends in the binary's own digest, stamped after linking."""
        version = self.hacman("--version").stdout.strip()
        match = re.fullmatch(r"hacman \S+\+([0-9a-f]{16})", version)
        self.check("version carries a 16-digit self digest", match is not None, version)
        if match is None:
            return
        digest = match.group(1)
        self.check("version digest is stamped", digest != "0" * 16, version)

        # The stamp tool and the unstamped link output only exist next to a
        # Meson-built binary; a binary passed in from elsewhere skips these.
        stamp = self.binary.parent / "hm-stamp"
        unstamped = self.binary.parent / "hacman-unstamped"
        if not stamp.is_file():
            print("[test] SKIP self-hash checks: no hm-stamp beside the binary")
            return

        result = self.run([stamp, "--check", self.binary])
        self.check(
            "stored digest matches the binary",
            result.returncode == 0 and result.stdout.strip() == digest,
            result.stdout,
        )
        tampered = self.temp / "hacman-tampered"
        tampered.write_bytes(self.binary.read_bytes() + b"\0")
        self.check(
            "a modified binary fails the digest check",
            self.run([stamp, "--check", tampered]).returncode == 1,
        )
        self.check(
            "an already stamped binary is not stamped again",
            self.run([stamp, self.binary, self.temp / "restamped"]).returncode == 1,
        )
        if unstamped.is_file():
            # The stamp step is a pure function of the linked file.
            again = self.temp / "hacman-stamped-again"
            result = self.run([stamp, unstamped, again])
            self.check(
                "stamping the link output again reproduces the binary",
                result.returncode == 0
                and again.read_bytes() == self.binary.read_bytes()
                and os.access(again, os.X_OK),
                result.stdout,
            )

    def repro_build(
        self, name: str, src: Path, out: Path, umask: int, env: dict[str, str]
    ) -> bool:
        """Build `src` into `out` with build.sh; report the log on failure."""
        result = subprocess.run(
            [str(src / "build.sh")],
            cwd=src,
            env={**env, "BUILD_DIR": str(out)},
            umask=umask,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )
        return self.check(
            f"reproducible build {name} succeeds", result.returncode == 0, result.stdout
        )

    def repro_tests(self) -> None:
        """Two differently set up builds of the working tree must be identical.

        Both copies are built with build.sh, the same toolchain and the same
        configuration; they differ in source path and depth, a build directory
        inside vs. outside the tree, a Git checkout with its own commit vs. a
        plain copy, umask, TZ and locale. CFLAGS, CPPFLAGS and LDFLAGS are
        removed for both: Meson honours them on purpose, so they are
        configuration rather than noise. The tested binary itself plays no
        part: this checks the source tree. REPRO=0 skips it, since it takes two
        full builds."""
        if os.environ.get("REPRO") == "0":
            print("[test] SKIP reproducible build: REPRO=0")
            return
        # Tracked plus untracked, non-ignored files, so uncommitted changes
        # are covered. Without Git (a source archive) there is no file list.
        listing = subprocess.run(
            ["git", "-C", str(self.root), "ls-files", "-z"]
            + ["--cached", "--others", "--exclude-standard"],
            capture_output=True,
            check=False,
        )
        if listing.returncode != 0:
            print("[test] SKIP reproducible build: not a Git checkout")
            return
        paths = [
            path
            for path in listing.stdout.decode().split("\0")
            # Tracked files deleted in the working tree are not part of it.
            if path and os.path.lexists(self.root / path)
        ]

        def copy_tree(dest: Path) -> None:
            for path in paths:
                target = dest / path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(self.root / path, target, follow_symlinks=False)

        # Kept on failure, so the two builds can be compared with diffoscope.
        work = Path(tempfile.mkdtemp(prefix="hacman-repro-"))
        # Configuration Meson honours; both builds drop it (see docstring).
        flags = ("CFLAGS", "CPPFLAGS", "LDFLAGS")

        # Build A: a Git checkout with a commit of its own, build dir inside.
        src_a = work / "a" / "src"
        out_a = src_a / "build"
        copy_tree(src_a)
        git = ["git", "-C", str(src_a), "-c", "user.name=repro"]
        git += ["-c", "user.email=repro@invalid"]
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "snapshot"]):
            subprocess.run(git + args, check=True)
        env_a = self.command_env({"TZ": "UTC", "LC_ALL": "C"}, flags)
        built = self.repro_build("A", src_a, out_a, 0o022, env_a)

        # Build B: no Git, a longer path, build dir outside the tree, and the
        # opposite environment.
        src_b = work / "b" / "a-much" / "longer" / "source-path"
        out_b = work / "b" / "out-of-tree-build"
        copy_tree(src_b)
        env_b = self.command_env(
            {"TZ": "Pacific/Kiritimati", "LC_ALL": "C.UTF-8"}, flags
        )
        built = self.repro_build("B", src_b, out_b, 0o077, env_b) and built

        identical = False
        if built:
            for name, out in (("A", out_a), ("B", out_b)):
                result = self.run([out / "hm-stamp", "--check", out / "hacman"])
                self.check(
                    f"reproducible build {name} has a valid self digest",
                    result.returncode == 0,
                    result.stdout,
                )
            first = (out_a / "hacman").read_bytes()
            second = (out_b / "hacman").read_bytes()
            identical = first == second
            # Name the first differing offsets to start an investigation.
            offsets = [
                f"0x{i:x}" for i, (x, y) in enumerate(zip(first, second)) if x != y
            ][:10]
            self.check(
                "reproducible builds are identical",
                identical,
                f"sizes {len(first)} and {len(second)}, first differences at "
                f"{', '.join(offsets) or 'the end'}\nkept in {work}",
            )
        if identical:
            shutil.rmtree(work)
        else:
            print(f"[test] reproducible build trees kept in {work}", file=sys.stderr)

    def cache_version_tests(self) -> None:
        """Reject successful setup state recorded by another hacman version."""
        version = self.hacman("--version").stdout.strip().removeprefix("hacman ")
        suffix = f" hacman:{version}"
        payload = self.temp / "cache-version-payload"
        self.write(payload, "unchanged payload\n")
        projects = {
            "command": "command: :\nschedule: 1d\n",
            "embedded": "command: :\nfiles:\n  input: |\n    unchanged input\n",
            "url": f"url: {payload.as_uri()}\ncheck: hash\nschedule: 1d\ninstall: :\n",
        }
        for kind, content in projects.items():
            project = self.temp / f"cache-version-{kind}.siml"
            cache = self.temp / f"cache-version-{kind}"
            self.write(project, content)
            self.expect_hacman(
                f"{kind} versioned setup succeeds", 0, "--cache", cache, project
            )
            record = next(
                path
                for path in cache.iterdir()
                if path.is_file() and path.suffix != ".lock"
            )
            identity, state = record.read_text(encoding="utf-8").split("\n", 1)
            self.check(
                f"{kind} identity includes the running version",
                identity.endswith(suffix),
            )
            self.expect_hacman(
                f"{kind} current version reuses setup",
                0,
                "-c",
                "--cache",
                cache,
                project,
            )

            # Embedded projects keep their record path across upgrades. Model
            # an older writer without changing any project or upstream input.
            old_identity = (
                identity.removesuffix(suffix) + " hacman:previous-test-version"
            )
            self.write(record, old_identity + "\n" + state)
            self.expect_hacman(
                f"{kind} previous version requires setup",
                10,
                "-c",
                "--cache",
                cache,
                project,
            )
            self.expect_hacman(
                f"{kind} rebuild after version change succeeds",
                0,
                "--cache",
                cache,
                project,
            )
            self.check(
                f"{kind} rebuild records the current version",
                record.read_text(encoding="utf-8").split("\n", 1)[0] == identity,
            )

            # The identity covers every byte of the file, so even an edit that
            # changes no field (a comment) invalidates setup.
            self.check(
                f"{kind} identity is a digest of the file plus the version",
                re.fullmatch(r"#hacman-cache 2 siml:[0-9a-f]{16} hacman:\S+", identity)
                is not None,
                identity,
            )
            self.write(project, content + "# a comment changes no field\n")
            self.expect_hacman(
                f"{kind} comment-only edit requires setup",
                10,
                "-c",
                "--cache",
                cache,
                project,
            )

    def trace_tests(self) -> None:
        """Verify setup output policy and shell tracing from both option sources."""
        command = self.temp / "trace-command.siml"
        self.write(
            command,
            """name: trace-command
command: printf 'command-out\\n'; printf 'command-err\\n' >&2
schedule: always
""",
        )
        quiet = self.run(
            [self.binary, "--cache", self.temp / "cache-trace-quiet", command],
            stderr_to_stdout=False,
        )
        self.check("quiet command succeeds", quiet.returncode == 0)
        self.check(
            "successful command output is hidden",
            "command-out" not in quiet.stdout and "command-err" not in quiet.stderr,
            f"stdout:\n{quiet.stdout}\nstderr:\n{quiet.stderr}",
        )

        trace_env = self.command_env({"HACMAN": "-x"})
        self.expect_hacman(
            "HACMAN=-x traces a command",
            0,
            "--cache",
            self.temp / "cache-trace-env",
            command,
            env=trace_env,
        )
        self.contains("command trace is live", "+ printf command-out")
        self.contains("traced command stdout is live", "command-out")
        self.contains("traced command stderr is prefixed", "hacman: command-err")

        debug_env = self.command_env({"HACMAN_DEBUG": "1"})
        self.expect_hacman(
            "HACMAN_DEBUG=1 traces a command",
            0,
            "--cache",
            self.temp / "cache-debug-env",
            command,
            env=debug_env,
        )
        self.contains(
            "debug mode reports the command decision", "run      trace-command"
        )
        self.contains("debug mode shell-traces the command", "+ printf command-out")
        self.contains("debug mode streams command stdout", "command-out")
        self.contains(
            "debug mode streams prefixed command stderr", "hacman: command-err"
        )

        invalid_debug_env = self.command_env({"HACMAN_DEBUG": "yes"})
        self.expect_hacman(
            "an invalid HACMAN_DEBUG value is rejected",
            1,
            "--help",
            env=invalid_debug_env,
        )
        self.contains(
            "the HACMAN_DEBUG value error is explained",
            "HACMAN_DEBUG must be 0 or 1",
        )

        stream_dir = self.temp / "debug-stream"
        stream_dir.mkdir()
        stream_project = stream_dir / "stream.siml"
        self.write(
            stream_project,
            """name: debug-stream
command: printf 'debug-start\\n'; : > "$DEBUG_STREAM_DIR/started"; while [ ! -e "$DEBUG_STREAM_DIR/release" ]; do sleep 0.01; done; printf 'debug-end\\n'
sandbox-write-dirs: [{{DEBUG_STREAM_DIR}}]
schedule: always
""",
        )
        stream_env = self.command_env(
            {"HACMAN_DEBUG": "1", "DEBUG_STREAM_DIR": str(stream_dir)}
        )
        process = subprocess.Popen(
            [
                str(self.binary),
                "--cache",
                str(self.temp / "cache-debug-stream"),
                str(stream_project),
            ],
            cwd=self.root,
            env=stream_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        live_output = b""
        try:
            started = stream_dir / "started"
            deadline = time.monotonic() + 5
            while (
                not started.exists()
                and process.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)

            while b"debug-start\n" not in live_output and time.monotonic() < deadline:
                if process.stdout is None:
                    break
                ready, _, _ = select.select([process.stdout], [], [], 0.1)
                if ready:
                    live_output += os.read(process.stdout.fileno(), 4096)

            self.check(
                "HACMAN_DEBUG streams setup output before completion",
                b"debug-start\n" in live_output and process.poll() is None,
                live_output.decode(errors="replace"),
            )
        finally:
            (stream_dir / "release").touch()
            remaining = process.communicate(timeout=10)[0]
        self.check("the streamed debug command succeeds", process.returncode == 0)
        self.check(
            "debug output continues through command completion",
            b"debug-end\n" in live_output + remaining,
            (live_output + remaining).decode(errors="replace"),
        )

        payload = self.temp / "trace-payload"
        payload.write_text("payload\n", encoding="utf-8")
        install = self.temp / "trace-install.siml"
        self.write(
            install,
            f"""name: trace-install
url: {payload.as_uri()}
check: hash
schedule: always
install: printf 'install-out\\n'; printf 'install-err\\n' >&2
""",
        )
        self.expect_hacman(
            "quiet install succeeds",
            0,
            "--cache",
            self.temp / "cache-install-quiet",
            install,
        )
        self.missing("successful install stdout is hidden", "install-out")
        self.missing("successful install stderr is hidden", "install-err")
        self.expect_hacman(
            "CLI -x traces an install",
            0,
            "-x",
            "--cache",
            self.temp / "cache-install-trace",
            install,
        )
        self.contains("install trace is live", "+ printf install-out")
        self.contains("traced install stdout is live", "install-out")
        self.contains("traced install stderr is prefixed", "hacman: install-err")

        failing = self.temp / "trace-failing.siml"
        self.write(
            failing,
            """name: trace-failing
command: printf 'failure-out\\n'; printf 'failure-err\\n' >&2; exit 9
schedule: always
""",
        )
        failed = self.run(
            [self.binary, "--cache", self.temp / "cache-trace-failing", failing],
            stderr_to_stdout=False,
        )
        self.check("failing captured command exits 2", failed.returncode == 2)
        self.check(
            "failed setup stdout is replayed to stderr",
            "failure-out" not in failed.stdout and "hacman: failure-out" in failed.stderr,
            f"stdout:\n{failed.stdout}\nstderr:\n{failed.stderr}",
        )
        self.check(
            "failed setup stderr is replayed to stderr",
            "failure-err" not in failed.stdout and "hacman: failure-err" in failed.stderr,
            f"stdout:\n{failed.stdout}\nstderr:\n{failed.stderr}",
        )

    def unpack_tests(self) -> None:
        """Extract sources without setup side effects or unsafe target writes."""
        cache = self.temp / "unpack-cache"
        env = self.command_env({"HACMAN_CACHE": str(cache)})
        target = self.temp / "unpack" / "nested" / "kocha"
        if self.expect_hacman(
            "unpack creates target parents for the Koca example",
            0,
            "--unpack",
            "examples/koca.siml",
            f"{target}/",
            env=env,
        ):
            self.check(
                "Koca extraction contains its source and command script",
                {path.name for path in target.iterdir()} == {"update-koca.sh", "command.sh"},
            )
            self.check(
                "Koca command is an executable shell script",
                (target / "command.sh").read_text().splitlines()[1:] == ["sh update-koca.sh"]
                and os.access(target / "command.sh", os.X_OK),
            )
            self.check(
                "Koca embedded script keeps its shebang and indentation",
                (target / "update-koca.sh").read_text().startswith("#!/bin/sh\nset -eu\n\n")
                and '  x86_64|amd64) release_arch=x64 ;;' in (target / "update-koca.sh").read_text(),
            )
        self.check("unpack does not create a cache", not cache.exists())

        # Runtime-only paths and environment values must not gate extraction.
        marker = self.temp / "unpack-must-not-run"
        source = self.temp / "unpack-source.siml"
        self.write(
            source,
            f"""command: touch '{marker}'
bin-path: {{{{HACMAN_UNPACK_UNSET}}}}/program
sandbox-write-dirs:
  - {{{{HACMAN_UNPACK_UNSET}}}}
files:
  nested/message.txt: |
    first
      indented

    last $SHELL {{{{HACMAN_UNPACK_UNSET}}}}
""",
        )
        env = self.command_env(
            {"HACMAN_CACHE": str(cache)}, ("HOME", "HACMAN_UNPACK_UNSET")
        )
        extracted = self.temp / "unpack-content"
        if self.expect_hacman(
            "unpack leaves runtime environment templates unresolved",
            0,
            "--unpack",
            source,
            extracted,
            env=env,
        ):
            self.check(
                "unpack preserves nested file contents and shell variables",
                (extracted / "nested/message.txt").read_text()
                == "first\n  indented\n\nlast $SHELL {{HACMAN_UNPACK_UNSET}}\n",
            )
        self.check("unpack does not run the command or bin-path", not marker.exists())

        result = self.run(
            [self.binary, "--unpack", "-", "unpack relative/child/"],
            stdin="command: echo plain\n",
            env=env,
            cwd=self.temp,
        )
        self.check(
            "unpack accepts a relative target for a plain command",
            result.returncode == 0
            and (self.temp / "unpack relative/child/command.sh").is_file(),
            result.stdout,
        )

        for label, install, expected in (
            ("inline", "install: echo inline\n", ["echo inline"]),
            (
                "block",
                "install: |\n  echo first\n    echo indented\n",
                ["echo first", "  echo indented"],
            ),
            ("shebang", "install: |\n  #!/bin/sh\n  echo kept\n", ["echo kept"]),
        ):
            output_dir = self.temp / f"unpack-install-{label}"
            if self.expect_hacman(
                f"unpack extracts {label} install from stdin",
                0,
                "--unpack",
                "-",
                output_dir,
                stdin="url: https://example.invalid/no-network\n" + install,
                env=env,
            ):
                script = output_dir / "install.sh"
                lines = script.read_text().splitlines()
                self.check(
                    f"{label} install has the expected executable script contents",
                    lines[0].startswith("#!")
                    and lines[1:] == expected
                    and os.access(script, os.X_OK),
                )

        # Refusal must leave an existing file and every symlink target intact.
        self.expect_hacman(
            "unpack refuses existing output files", 2, "--unpack", source, extracted, env=env
        )
        self.check(
            "existing output file remains unchanged",
            (extracted / "nested/message.txt").is_file()
            and (extracted / "nested/message.txt").read_text().startswith("first\n  indented\n"),
        )
        outside = self.temp / "unpack-outside"
        outside.mkdir()
        outside_file = outside / "message.txt"
        self.write(outside_file, "untouched\n")
        for label in ("directory", "file"):
            output_dir = self.temp / f"unpack-symlink-{label}"
            output_dir.mkdir()
            if label == "directory":
                (output_dir / "nested").symlink_to(outside, target_is_directory=True)
            else:
                (output_dir / "nested").mkdir()
                (output_dir / "nested/message.txt").symlink_to(outside_file)
            self.expect_hacman(
                f"unpack refuses a {label} symlink", 2, "--unpack", source, output_dir, env=env
            )
            self.check(
                f"{label} symlink target is untouched", outside_file.read_text() == "untouched\n"
            )

        for path, status in (("command.sh", 2), ("command.sh/child", 2), ("../escape", 1)):
            output_dir = self.temp / f"unpack-collision-{status}-{len(path)}"
            self.expect_hacman(
                f"unpack rejects conflicting or unsafe embedded path {path}",
                status,
                "--unpack",
                "-",
                output_dir,
                stdin=f"command: :\nfiles:\n  {path}: |\n    content\n",
                env=env,
            )
            self.check(f"invalid path {path} creates no target", not output_dir.exists())

        # Argument mistakes and conflicting modes must fail before any write.
        invalid_target = self.temp / "unpack-invalid-target"
        for args in (
            ("--unpack",),
            ("--unpack", str(source)),
            ("--unpack", str(source), str(invalid_target), "extra"),
            ("--unpack", str(source), ""),
            ("--unpack", "--plan", str(source), str(invalid_target)),
            ("--unpack", "--dry-run", str(source), str(invalid_target)),
        ):
            self.expect_hacman(f"unpack rejects invalid arguments {args!r}", 1, *args, env=env)
        self.check("invalid unpack arguments create no target", not invalid_target.exists())
        self.check("all unpack operations leave the cache absent", not cache.exists())

    def embedded_tests(self) -> None:
        """Exercise embedded files, scheduled rebuilds, and serialization."""
        embedded_cache = self.temp / "cache-embedded"
        self.expect_hacman(
            "embedded files stay untouched in dry-run",
            10,
            "--dry-run",
            "--force",
            "--cache",
            embedded_cache,
            "tests/embedded_files.siml",
        )
        workdirs = (
            list(embedded_cache.glob("*.work")) if embedded_cache.exists() else []
        )
        self.check("dry-run creates no embedded files", not workdirs)
        self.expect_hacman(
            "embedded files exist before command execution",
            0,
            "--force",
            "--cache",
            embedded_cache,
            "tests/embedded_files.siml",
        )
        self.missing("successful embedded command output is hidden", "embedded-ready")

        embedded_bin = self.temp / "embedded-bin.siml"
        self.write(
            embedded_bin,
            """name: embedded-bin
command: mkdir -p build && cp runner build/prog && chmod +x build/prog
bin-path: build/prog
schedule: never
files:
  runner: |
    #!/bin/sh
    echo "embedded-prog"
    for arg in "$@"; do echo "arg:$arg"; done
""",
        )
        self.expect_hacman(
            "embedded relative bin-path runs",
            0,
            "--force",
            "--cache",
            self.temp / "cache-embedded-bin",
            embedded_bin,
            "--help",
            "two words",
        )
        self.contains("embedded program completed", "embedded-prog")
        self.contains(
            "embedded program receives option-looking arguments", "arg:--help"
        )
        self.contains("embedded program preserves argument boundaries", "arg:two words")
        self.expect_hacman(
            "cached embedded handoff forwards arguments",
            0,
            "--cache",
            self.temp / "cache-embedded-bin",
            embedded_bin,
            "--help",
            "two words",
        )
        self.contains("cached handoff preserves option-looking arguments", "arg:--help")
        self.contains("cached handoff preserves argument boundaries", "arg:two words")

        embedded_cached = self.temp / "embedded-cached.siml"
        self.write(
            embedded_cached,
            """name: embedded-cached
command: echo built >> build.log && chmod +x runner
bin-path: runner
files:
  runner: |
    #!/bin/sh
    echo cached-v1
""",
        )
        cached_dir = self.temp / "cache-embedded-cached"
        self.expect_hacman(
            "embedded cached build runs initially",
            0,
            "--cache",
            cached_dir,
            embedded_cached,
        )
        self.contains("initial embedded executable runs", "cached-v1")
        self.expect_hacman(
            "unchanged embedded build is reused",
            0,
            "-v",
            "--cache",
            cached_dir,
            embedded_cached,
        )
        self.contains("embedded cache hit is explained", "embedded inputs unchanged")
        self.contains("cached embedded executable runs", "cached-v1")
        # Canonical identity must survive different spellings of the source;
        # aliases must reuse the existing workspace rather than compile again.
        file_alias = self.temp / "embedded-file-alias.siml"
        file_alias.symlink_to(embedded_cached)
        directory_alias = self.temp / "embedded-directory-alias"
        directory_alias.symlink_to(self.temp, target_is_directory=True)
        dot_parent = self.temp / "embedded-dot-parent"
        dot_parent.mkdir()
        aliases = {
            "relative": Path(os.path.relpath(embedded_cached, self.root)),
            "file symlink": file_alias,
            "directory symlink": directory_alias / embedded_cached.name,
            "parent component": dot_parent / ".." / embedded_cached.name,
            "dot component": f"{self.temp}/./{embedded_cached.name}",
            "repeated separator": f"{self.temp}//{embedded_cached.name}",
        }
        for label, alias in aliases.items():
            self.expect_hacman(
                f"embedded {label} source reuses cache",
                0,
                "-v",
                "--cache",
                cached_dir,
                alias,
            )
            self.contains(
                f"embedded {label} source is unchanged", "embedded inputs unchanged"
            )
        workdir = next(cached_dir.glob("*.work"))
        readonly_tree = workdir / "readonly-tree"
        readonly_nested = readonly_tree / "nested"
        readonly_nested.mkdir(parents=True)
        readonly_marker = readonly_nested / "marker"
        readonly_marker.write_text("remove me\n", encoding="utf-8")
        readonly_marker.chmod(0o444)
        # Match Go's module cache, which removes owner write permission from
        # downloaded module directories before hacman later clears the tree.
        readonly_nested.chmod(0o555)
        readonly_tree.chmod(0o555)
        build_logs = list(cached_dir.glob("*.work/build.log"))
        self.check(
            "unchanged embedded command ran only once",
            len(build_logs) == 1 and self.line_count(build_logs[0]) == 1,
        )

        # Reusing a source identity must still repair a missing handoff binary.
        (workdir / "runner").unlink()
        self.expect_hacman(
            "missing embedded executable triggers setup",
            0,
            "--cache",
            cached_dir,
            embedded_cached,
        )
        self.contains("missing embedded executable was restored", "cached-v1")
        self.check(
            "missing embedded executable rebuilt once",
            self.line_count(workdir / "build.log") == 2,
        )

        # A failed speculative exec must repair missing execute permission,
        # but bad program formats and absent interpreters must stay exec errors.
        runner = workdir / "runner"
        runner.chmod(0o644)
        self.expect_hacman(
            "nonexecutable cached program triggers setup",
            0,
            "--cache",
            cached_dir,
            embedded_cached,
        )
        self.contains("nonexecutable cached program was repaired", "cached-v1")
        self.check(
            "nonexecutable cached program rebuilt once",
            self.line_count(workdir / "build.log") == 3,
        )
        saved_runner = runner.read_bytes()
        for label, content in (
            ("invalid format", b"this is not an executable\n"),
            ("missing interpreter", b"#!/no-such-hacman-interpreter\n"),
        ):
            runner.write_bytes(content)
            self.expect_hacman(
                f"cached program with {label} reports exec failure",
                127,
                "--cache",
                cached_dir,
                embedded_cached,
            )
            self.contains(f"cached {label} diagnostic", "cannot execute")
            self.check(
                f"cached {label} does not rerun setup",
                self.line_count(workdir / "build.log") == 3,
            )
        runner.write_bytes(saved_runner)

        # The complete-record shortcut must still accept an EOF-terminated
        # final line, which requires continuing after the first short read.
        record = next(
            path
            for path in cached_dir.glob("p-*")
            if path.is_file() and not path.name.endswith(".lock")
        )
        saved_record = record.read_bytes()
        record.write_bytes(saved_record[:-1])
        self.expect_hacman(
            "embedded cache record without final LF is reused",
            0,
            "-v",
            "--cache",
            cached_dir,
            embedded_cached,
        )
        self.contains(
            "EOF-terminated cache record is unchanged", "embedded inputs unchanged"
        )
        record.write_bytes(saved_record)

        embedded_scheduled = self.temp / "embedded-scheduled.siml"
        self.write(
            embedded_scheduled,
            """name: embedded-scheduled
command: echo checked >> checks.log && cp runner program && chmod +x program
bin-path: program
schedule: always
files:
  runner: |
    #!/bin/sh
    echo scheduled-program
""",
        )
        scheduled_cache = self.temp / "cache-embedded-scheduled"
        self.expect_hacman(
            "scheduled embedded command runs initially",
            0,
            "--cache",
            scheduled_cache,
            embedded_scheduled,
        )
        self.contains("scheduled embedded executable runs", "scheduled-program")
        self.expect_hacman(
            "scheduled embedded command runs again",
            0,
            "--cache",
            scheduled_cache,
            embedded_scheduled,
        )
        check_logs = list(scheduled_cache.glob("*.work/checks.log"))
        self.check(
            "explicit schedule reran embedded command",
            len(check_logs) == 1 and self.line_count(check_logs[0]) == 2,
        )

        self.concurrent_embedded_test()

        (workdir / "stale-output").touch()
        embedded_cached.write_text(
            embedded_cached.read_text(encoding="utf-8").replace(
                "cached-v1", "cached-v2"
            ),
            encoding="utf-8",
        )
        self.expect_hacman(
            "changed embedded input builds again",
            0,
            "--cache",
            cached_dir,
            embedded_cached,
        )
        self.contains("changed embedded executable runs", "cached-v2")
        changed_dirs = list(cached_dir.glob("*.work"))
        self.check(
            "changed embedded input reused its work directory",
            changed_dirs == [workdir],
        )
        self.check(
            "changed embedded input cleared stale build outputs",
            not (workdir / "stale-output").exists()
            and (workdir / "build.log").read_text(encoding="utf-8").strip() == "built",
        )
        self.check(
            "changed embedded input removed read-only stale directories",
            not readonly_tree.exists(),
        )

        embedded_copy = self.temp / "embedded-copy.siml"
        shutil.copyfile(embedded_cached, embedded_copy)
        self.expect_hacman(
            "copied embedded input builds separately",
            0,
            "--cache",
            cached_dir,
            embedded_copy,
        )
        self.check(
            "source paths select separate work directories",
            len(list(cached_dir.glob("*.work"))) == 2,
        )

    def concurrent_embedded_test(self) -> None:
        """Prove that concurrent due shims wait and share one updater."""
        started = self.temp / "update-started"
        release = self.temp / "update-release"
        project = self.temp / "embedded-concurrent.siml"
        self.write(
            project,
            f"""name: embedded-concurrent
sandboxed: false
command: echo update >> update.log && touch "{started}" && while [ ! -e "{release}" ]; do sleep 0.01; done && cp runner program && chmod +x program
bin-path: program
schedule: 1h
files:
  runner: |
    #!/bin/sh
    echo concurrent-program
""",
        )
        cache = self.temp / "cache-embedded-concurrent"
        processes: list[subprocess.Popen[str]] = []
        outputs: list[Path] = []
        handles = []

        def launch(index: int) -> None:
            output = self.temp / f"concurrent-{index}.out"
            handle = output.open("w", encoding="utf-8")
            process = subprocess.Popen(
                [str(self.binary), "--cache", str(cache), str(project)],
                cwd=self.root,
                env=self.base_env,
                stdout=handle,
                stderr=subprocess.STDOUT,
                text=True,
            )
            outputs.append(output)
            handles.append(handle)
            processes.append(process)

        try:
            launch(0)
            deadline = time.monotonic() + 5
            while (
                not started.exists()
                and processes[0].poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            for index in range(1, 8):
                launch(index)
            time.sleep(0.1)
            self.check(
                "concurrent invocations wait for updater",
                started.exists()
                and all(process.poll() is None for process in processes),
            )
            release.touch()
            statuses = [process.wait(timeout=10) for process in processes]
            self.check(
                "concurrent invocations exec after update",
                statuses == [0] * len(processes),
                "\n".join(path.read_text(encoding="utf-8") for path in outputs),
            )
            update_logs = list(cache.glob("*.work/update.log"))
            self.check(
                "concurrent invocations ran one updater",
                len(update_logs) == 1 and self.line_count(update_logs[0]) == 1,
            )
        finally:
            release.touch(exist_ok=True)
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.wait()
            for handle in handles:
                handle.close()

    def sandbox_tests(self) -> None:
        """Verify default confinement and the explicit opt-out for both runners."""
        outside = self.temp / "sandbox-command-outside"
        readable = self.temp / "sandbox-readable"
        readable.write_text("host input\n", encoding="utf-8")
        protected = self.temp / "sandbox-protected"
        protected.write_text("unchanged\n", encoding="utf-8")
        allowed = self.temp / "sandbox-allowed"
        allowed.mkdir()
        env = self.command_env(
            {
                "SANDBOX_ALLOWED": str(allowed),
                "SANDBOX_OUTSIDE": str(outside),
                "SANDBOX_PROTECTED": str(protected),
                "SANDBOX_READABLE": str(readable),
                "TMPDIR": str(self.temp),
            }
        )
        cache = self.temp / "cache-sandbox-command"
        project = self.temp / "sandbox-command.siml"
        self.write(
            project,
            """name: sandbox-command
command: cat "$SANDBOX_READABLE" > "$TMPDIR/read-copy" && printf allowed > "$SANDBOX_ALLOWED/output" && printf changed > "$SANDBOX_PROTECTED"; printf blocked > "$SANDBOX_OUTSIDE"
sandbox-write-dirs: [{{SANDBOX_ALLOWED}}]
schedule: always
""",
        )
        self.expect_hacman(
            "sandboxed command rejects an external write",
            2,
            "--cache",
            cache,
            project,
            env=env,
        )
        workdir = next(cache.glob("*.work"))
        self.check(
            "sandboxed command can read the host",
            (workdir / "read-copy").read_text(encoding="utf-8") == "host input\n",
        )
        self.check("sandboxed command cannot write to the host", not outside.exists())
        self.check(
            "sandboxed command can write to an explicitly allowed directory",
            (allowed / "output").read_text(encoding="utf-8") == "allowed",
        )
        self.check(
            "sandboxed command cannot replace host contents",
            protected.read_text(encoding="utf-8") == "unchanged\n",
        )

        dev_null = self.temp / "sandbox-dev-null.siml"
        self.write(
            dev_null,
            """name: sandbox-dev-null
command: printf discarded > /dev/null
schedule: always
""",
        )
        self.expect_hacman(
            "sandboxed command can write to /dev/null",
            0,
            "--cache",
            self.temp / "cache-sandbox-dev-null",
            dev_null,
        )

        project.write_text(
            project.read_text(encoding="utf-8")
            .replace(
                "name: sandbox-command\n", "name: sandbox-command\nsandboxed: false\n"
            )
            .replace("sandbox-write-dirs: [{{SANDBOX_ALLOWED}}]\n", ""),
            encoding="utf-8",
        )
        self.expect_hacman(
            "sandboxed false lets a command write outside its cache",
            0,
            "--cache",
            cache,
            project,
            env=env,
        )
        self.check(
            "unsandboxed command external write is visible",
            outside.read_text(encoding="utf-8") == "blocked",
        )

        outside.unlink()
        payload = self.temp / "sandbox-payload"
        payload.write_text("response body\n", encoding="utf-8")
        script_cache = self.temp / "cache-sandbox-script"
        script = self.temp / "sandbox-script.siml"
        script_env = self.command_env(
            {"SANDBOX_OUTSIDE": str(outside), "TMPDIR": str(self.temp)}
        )
        self.write(
            script,
            f"""name: sandbox-script
url: {payload.as_uri()}
check: hash
schedule: always
install: |
  pwd > install-cwd
  cat "$HACMAN_RESPONSE" > "$TMPDIR/response-copy"
  printf blocked > "$SANDBOX_OUTSIDE"
""",
        )
        self.expect_hacman(
            "sandboxed install script rejects an external write",
            2,
            "--cache",
            script_cache,
            script,
            env=script_env,
        )
        script_workdir = next(script_cache.glob("*.work"))
        self.check(
            "sandboxed install script writes in its cache workdir",
            (script_workdir / "response-copy").read_text(encoding="utf-8")
            == "response body\n",
        )
        self.check(
            "sandboxed install script cannot write to the host", not outside.exists()
        )

        script.write_text(
            script.read_text(encoding="utf-8").replace(
                "name: sandbox-script\n", "name: sandbox-script\nsandboxed: false\n"
            ),
            encoding="utf-8",
        )
        (script_workdir / "install-cwd").unlink()
        self.expect_hacman(
            "sandboxed false lets an install script write outside its cache",
            0,
            "--cache",
            script_cache,
            script,
            env=script_env,
        )
        self.check(
            "unsandboxed install-script external write is visible",
            outside.read_text(encoding="utf-8") == "blocked",
        )
        # Dropping the sandbox must not move the script into the caller's
        # current directory: it still starts in its cache work directory.
        install_cwd = script_workdir / "install-cwd"
        self.check(
            "unsandboxed install script runs in its cache work directory",
            install_cwd.exists()
            and install_cwd.read_text(encoding="utf-8").strip() == str(script_workdir),
        )

        cached_program = self.temp / "sandbox-cached-bin.siml"
        self.write(
            cached_program,
            f"""name: sandbox-cached-bin
url: {payload.as_uri()}
check: hash
schedule: weekly
bin-path: cached-tool
install: |
  # Counted beside the work directory, which every install empties first.
  echo installed >> "$HACMAN_CACHE/installs.log"
  cat > cached-tool <<'SCRIPT'
  #!/bin/sh
  printf 'cached:%s\\n' "$1"
  SCRIPT
  chmod 755 cached-tool
""",
        )
        self.expect_hacman(
            "sandboxed URL project builds and execs a relative bin-path",
            0,
            "--cache",
            self.temp / "cache-sandbox-cached-bin",
            cached_program,
            "argument",
        )
        self.contains(
            "relative bin-path resolves inside the sandbox workdir",
            "cached:argument",
        )
        cached_workdir = next((self.temp / "cache-sandbox-cached-bin").glob("*.work"))
        (cached_workdir / "cached-tool").unlink()
        self.expect_hacman(
            "missing cached relative bin-path triggers setup before schedule",
            0,
            "--cache",
            self.temp / "cache-sandbox-cached-bin",
            cached_program,
            "rebuilt",
        )
        self.check(
            "missing cached relative bin-path was rebuilt",
            self.line_count(cached_workdir.parent / "installs.log") == 2
            and (cached_workdir / "cached-tool").exists(),
        )

        redirect = self.temp / "sandbox-symlink-target"
        redirect.mkdir()
        redirect_cache = self.temp / "cache-sandbox-symlink"
        redirect_project = self.temp / "sandbox-symlink.siml"
        self.write(
            redirect_project,
            """name: sandbox-symlink
command: printf escaped > "$TMPDIR/escaped"
schedule: always
""",
        )
        plan = self.hacman("--plan", "--cache", redirect_cache, redirect_project)
        match = re.search(r"^sandbox-write-dir: (.+)$", plan.stdout, re.MULTILINE)
        redirected_workdir = Path(match.group(1)) if match else Path()
        redirect_cache.mkdir()
        if match:
            redirected_workdir.symlink_to(redirect, target_is_directory=True)
        # Without a record the work directory is reset first: the symlink
        # itself is removed rather than followed into its target.
        self.expect_hacman(
            "an unrecorded symlinked workdir is replaced",
            0,
            "--cache",
            redirect_cache,
            redirect_project,
        )
        self.check(
            "the reset removed the symlink without touching its target",
            match is not None
            and not redirected_workdir.is_symlink()
            and redirected_workdir.is_dir()
            and redirect.is_dir()
            and not (redirect / "escaped").exists(),
        )
        # With a valid record nothing is reset, so the sandbox itself must
        # refuse a work directory that was swapped for a symlink.
        if match:
            shutil.rmtree(redirected_workdir)
            redirected_workdir.symlink_to(redirect, target_is_directory=True)
        self.expect_hacman(
            "sandbox rejects a symlinked writable workdir",
            2,
            "--cache",
            redirect_cache,
            redirect_project,
        )
        self.check(
            "symlinked workdir cannot redirect sandbox writes",
            match is not None and not (redirect / "escaped").exists(),
        )

    def nested_tests(self) -> None:
        """Verify hacman keeps working when a setup step runs hacman again."""
        relative_project = self.temp / "nested-relative-cache.siml"
        self.write(
            relative_project,
            """name: nested-relative-cache
command: printf ok > "$TMPDIR/relative-cache"
schedule: always
""",
        )
        result = self.run(
            [self.binary, "--cache", "cache-relative", relative_project],
            env=self.command_env(remove=("HACMAN_CACHE",)),
            cwd=self.temp,
        )
        self.check(
            "relative cache dir works for a sandboxed setup",
            result.returncode == 0,
            f"exit code {result.returncode}\n{result.stdout}",
        )
        self.check(
            "relative cache dir is anchored at the starting cwd",
            any((self.temp / "cache-relative").glob("*.work/relative-cache")),
        )

        # A sandboxed outer setup runs an inner hacman. Inside the sandbox
        # only $TMPDIR (the outer work directory) and the cache are writable,
        # so the inner run must put its setup-output capture there.
        nested_cache = self.temp / "cache-nested"
        nested_env = self.command_env(remove=("HACMAN_CACHE",))
        inner = self.temp / "nested-inner.siml"
        self.write(
            inner,
            """name: nested-inner
command: echo inner-stdout; echo inner-stderr >&2; exit "${NESTED_INNER_EXIT:-0}"
schedule: always
""",
        )
        outer = self.temp / "nested-outer.siml"
        self.write(
            outer,
            f"""name: nested-outer
command: '{self.binary}' --cache '{nested_cache}' '{inner}'
schedule: always
""",
        )
        self.expect_hacman(
            "nested hacman setup succeeds inside a sandboxed setup",
            0,
            "--cache",
            nested_cache,
            outer,
            env=nested_env,
        )
        self.missing("nested setup-output capture is writable", "capture")
        self.expect_hacman(
            "failing nested hacman setup fails the outer setup",
            2,
            "--cache",
            nested_cache,
            outer,
            env=self.command_env({"NESTED_INNER_EXIT": "3"}, ("HACMAN_CACHE",)),
        )
        self.contains("nested failure replays inner stdout", "inner-stdout")
        self.contains("nested failure replays inner stderr", "inner-stderr")
        self.contains(
            "nested failure names the inner project",
            "nested-inner: command failed with exit code 3",
        )

        # Started with --cache, the outer sandbox only allows that cache. An
        # inner hacman without --cache must not fall back to $HOME's cache.
        cache_home = self.temp / "nested-cache-home"
        cache_home.mkdir()
        bare_outer = self.temp / "nested-outer-bare.siml"
        self.write(
            bare_outer,
            f"""name: nested-outer-bare
command: '{self.binary}' '{inner}'
schedule: always
""",
        )
        self.expect_hacman(
            "nested hacman inherits the sandboxed --cache",
            0,
            "--cache",
            nested_cache,
            bare_outer,
            env=self.command_env({"HOME": str(cache_home)}, ("HACMAN_CACHE",)),
        )
        self.check(
            "nested hacman did not use the default cache",
            not (cache_home / ".cache").exists(),
        )

        # A setup that re-enters its own project, directly or through another
        # project, must fail instead of waiting on its own update lock.
        cycle_self = self.temp / "nested-self.siml"
        cycle_a = self.temp / "nested-cycle-a.siml"
        cycle_b = self.temp / "nested-cycle-b.siml"
        for this, other in (
            (cycle_self, cycle_self),
            (cycle_a, cycle_b),
            (cycle_b, cycle_a),
        ):
            self.write(
                this,
                f"""name: {this.stem}
command: '{self.binary}' --cache '{nested_cache}' '{other}'
schedule: always
""",
            )
        for name, project in (
            ("self-recursive setup", cycle_self),
            ("cyclic setup", cycle_a),
        ):
            try:
                self.expect_hacman(
                    f"{name} fails instead of deadlocking",
                    2,
                    "--cache",
                    nested_cache,
                    project,
                    env=nested_env,
                )
            except subprocess.TimeoutExpired:
                self.check(f"{name} fails instead of deadlocking", False, "timed out")
                continue
            self.contains(
                f"{name} reports the re-entered lock", "refusing to wait for it"
            )

        # An inherited $TMPDIR may name a directory that no longer exists;
        # temporary files then fall back to /tmp instead of failing setup.
        stale_env = self.command_env(
            {"TMPDIR": str(self.temp / "removed-tmpdir")}, ("HACMAN_CACHE",)
        )
        payload = self.temp / "nested-stale-payload"
        payload.write_text("stale\n", encoding="utf-8")
        stale_url = self.temp / "nested-stale-tmpdir-url.siml"
        self.write(
            stale_url,
            f"""name: stale-tmpdir-url
url: {payload.as_uri()}
check: hash
schedule: always
sandboxed: false
install: |
  test -s "$HACMAN_RESPONSE"
""",
        )
        self.expect_hacman(
            "url project installs under a stale TMPDIR",
            0,
            "--cache",
            self.temp / "cache-stale-tmpdir",
            stale_url,
            env=stale_env,
        )
        stale_command = self.temp / "nested-stale-tmpdir-command.siml"
        self.write(
            stale_command,
            """name: stale-tmpdir-command
command: true
schedule: always
sandboxed: false
""",
        )
        self.expect_hacman(
            "command project runs under a stale TMPDIR",
            0,
            "--cache",
            self.temp / "cache-stale-tmpdir",
            stale_command,
            env=stale_env,
        )

        # Setup variables of an outer project must not leak into a nested
        # project they do not describe.
        report = self.temp / "nested-env-report"
        env_inner = self.temp / "nested-env-inner.siml"
        self.write(
            env_inner,
            f"""name: nested-env-inner
command: env | grep '^HACMAN_' | sort > '{report}'
schedule: always
sandboxed: false
""",
        )
        env_outer = self.temp / "nested-env-outer.siml"
        self.write(
            env_outer,
            f"""name: nested-env-outer
url: {payload.as_uri()}
check: hash
schedule: always
sandboxed: false
install: |
  '{self.binary}' --cache '{nested_cache}' '{env_inner}'
""",
        )
        self.expect_hacman(
            "nested command inside an install script runs",
            0,
            "--cache",
            nested_cache,
            env_outer,
            env=nested_env,
        )
        leaked = report.read_text(encoding="utf-8") if report.exists() else ""
        self.check(
            "nested command sees its own HACMAN_NAME",
            "HACMAN_NAME=nested-env-inner\n" in leaked,
            leaked,
        )
        self.check(
            "nested command does not inherit url-project variables",
            not re.search(
                r"^HACMAN_(URL|CHECK|VERSION|PREVIOUS|RESPONSE)=", leaked, re.M
            ),
            leaked,
        )

    def signal_tests(self) -> None:
        """Verify that terminating hacman mid-setup also stops the setup."""
        signal_tmp = self.temp / "signal-tmp"
        signal_tmp.mkdir()
        log = self.temp / "signal-log"
        payload = self.temp / "signal-payload"
        payload.write_text("signal\n", encoding="utf-8")
        project = self.temp / "signal-install.siml"
        self.write(
            project,
            f"""name: signal-install
url: {payload.as_uri()}
check: hash
sandboxed: false
install: |
  trap 'echo trapped >> "{log}"; exit 1' TERM
  echo started >> "{log}"
  sleep 1 & wait
  echo finished >> "{log}"
""",
        )
        env = self.command_env(
            {"TMPDIR": str(signal_tmp)}, ("HACMAN_CACHE", "HACMAN_KEEP_TEMP")
        )
        proc = subprocess.Popen(
            [str(self.binary), "--cache", str(self.temp / "cache-signal"), project],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 10
        while not log.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        proc.send_signal(signal.SIGTERM)
        status = proc.wait(timeout=15)
        # Give an unsupervised setup the chance to finish, as it used to.
        time.sleep(1.5)
        lines = log.read_text(encoding="utf-8").split() if log.exists() else []
        self.check(
            "SIGTERM during setup terminates hacman with SIGTERM",
            status == -signal.SIGTERM,
            f"status {status}",
        )
        self.check(
            "SIGTERM during setup is forwarded to the setup exactly once",
            lines == ["started", "trapped"],
            f"log {lines}",
        )
        self.check(
            "interrupted setup leaves no temporary files",
            not any(signal_tmp.iterdir()),
            str(sorted(signal_tmp.iterdir())),
        )
        self.check(
            "interrupted setup is not recorded",
            not any(
                path.is_file() and "." not in path.name
                for path in (self.temp / "cache-signal").iterdir()
            ),
        )

    def url_pipeline_tests(self) -> tuple[Path, Path]:
        """Exercise URL checks, schedules, modes, and failures."""
        payload = self.temp / "payload.txt"
        payload.write_text("version 1.0.0\n", encoding="utf-8")
        cache = self.temp / "cache"
        project = self.temp / "hash.siml"
        self.write(
            project,
            f"""name: demo
url: {payload.as_uri()}
check: hash
schedule: always
install: |
  set -eu
  echo "install name=$HACMAN_NAME prev=${{HACMAN_PREVIOUS:-none}}" >> install.log
  if [ -n "${{HACMAN_RESPONSE:-}}" ]; then
    echo "body=$(cat "$HACMAN_RESPONSE")" >> install.log
  fi
""",
        )
        self.expect_hacman("first run installs", 0, "--cache", cache, project)
        self.contains("first run reports new", "new      demo")
        install_log = next(cache.glob("*.work/install.log"))
        install_output = install_log.read_text(encoding="utf-8")
        self.check(
            "install script ran", "install name=demo prev=none" in install_output
        )
        self.check("response file is passed", "body=version 1.0.0" in install_output)
        # Leftovers of an interrupted install, e.g. a half-extracted archive.
        stale = install_log.parent / "stale-staging"
        stale.mkdir()
        (stale / "partial").write_text("partial\n", encoding="utf-8")
        self.expect_hacman("unchanged run is quiet", 0, "--cache", cache, project)
        self.missing("no install on unchanged", "install name=demo")
        self.expect_hacman(
            "unchanged run is verbose on demand", 0, "-v", "--cache", cache, project
        )
        self.contains("verbose reports ok", "ok       demo")
        self.check(
            "an unchanged check keeps the work directory",
            stale.is_dir() and install_log.exists(),
        )
        payload.write_text("version 1.0.1\n", encoding="utf-8")
        self.expect_hacman("changed run installs again", 0, "--cache", cache, project)
        self.contains("change is reported with both marks", "changed  demo")
        install_output = install_log.read_text(encoding="utf-8")
        install_lines = [
            line
            for line in install_output.splitlines()
            if line.startswith("install name=")
        ]
        self.check(
            "previous mark reaches the script",
            len(install_lines) == 1
            and install_lines[0] != "install name=demo prev=none"
            and "body=version 1.0.1" in install_output,
            install_output,
        )
        self.check(
            "a changed install starts in an emptied work directory",
            not stale.exists() and "body=version 1.0.0" not in install_output,
        )

        self.schedule_tests(payload)
        self.version_tests()
        self.mode_tests(payload, cache, project)
        self.failure_tests(payload)
        self.plan_script_test(payload)
        return payload, cache

    def schedule_tests(self, payload: Path) -> None:
        """Verify interval and never schedules."""
        schedule = self.temp / "sched.siml"
        self.write(
            schedule,
            f"""name: scheduled
url: {payload.as_uri()}
check: hash
schedule: 6h
install: echo "installed"
""",
        )
        cache = self.temp / "cache-sched"
        self.expect_hacman("scheduled first run checks", 0, "--cache", cache, schedule)
        self.contains("scheduled first run is a change", "new      scheduled")
        payload.write_text("version 1.0.2\n", encoding="utf-8")
        self.expect_hacman(
            "schedule suppresses the next check", 0, "-v", "--cache", cache, schedule
        )
        self.contains("skip mentions the wait", "skip     scheduled (next run in")
        self.missing("no install while skipped", "installed")
        self.expect_hacman(
            "--force ignores the schedule", 0, "-f", "--cache", cache, schedule
        )
        self.missing("successful forced install output is hidden", "installed")

        never = self.temp / "never.siml"
        self.write(
            never,
            f"""name: manual
url: {payload.as_uri()}
check: hash
schedule: never
install: echo "installed"
""",
        )
        never_cache = self.temp / "cache-never"
        self.expect_hacman(
            "schedule: never does nothing", 0, "-v", "--cache", never_cache, never
        )
        self.contains("never is reported as such", "skip     manual (schedule: never)")
        self.expect_hacman(
            "schedule: never yields to --force", 0, "-f", "--cache", never_cache, never
        )
        self.missing("successful manual install output is hidden", "installed")

    def version_tests(self) -> None:
        """Verify successful and failed version extraction."""
        release = self.temp / "release.json"
        release.write_text(
            '{"tag_name": "14.1.1", "name": "ripgrep 14.1.1"}\n', encoding="utf-8"
        )
        version = self.temp / "version.siml"
        version_cache = self.temp / "cache-version"
        self.write(
            version,
            f"""name: versioned
url: {release.as_uri()}
check: version
version-prefix: "tag_name": "
version-suffix: "
schedule: always
install: printf '%s\\n' "$HACMAN_VERSION" > observed-version
""",
        )
        self.expect_hacman("version extraction", 0, "--cache", version_cache, version)
        observed = list(version_cache.glob("*.work/observed-version"))
        self.check(
            "version is extracted between the anchors",
            len(observed) == 1
            and observed[0].read_text(encoding="utf-8") == "14.1.1\n",
        )

        bad = self.temp / "badversion.siml"
        self.write(
            bad,
            f"""name: versioned
url: {release.as_uri()}
check: version
version-prefix: nothing-like-this
schedule: always
install: echo "unreachable"
""",
        )
        self.expect_hacman(
            "missing version-prefix fails the check",
            2,
            "--cache",
            self.temp / "cache-bad",
            bad,
        )
        self.contains("missing prefix is explained", "version-prefix not found")

    def mode_tests(self, payload: Path, cache: Path, project: Path) -> None:
        """Ensure inspection and adoption modes do not install unexpectedly."""
        payload.write_text("version 2.0.0\n", encoding="utf-8")
        self.expect_hacman(
            "--check-only reports changes as exit 10",
            10,
            "-c",
            "--cache",
            cache,
            project,
        )
        self.missing("--check-only does not install", "install name=demo")
        self.expect_hacman(
            "--dry-run also reports exit 10", 10, "-n", "--cache", cache, project
        )
        self.expect_hacman(
            "--adopt records without installing", 0, "-a", "--cache", cache, project
        )
        self.missing("--adopt does not install", "install name=demo")
        self.expect_hacman(
            "adopted state is now unchanged", 0, "-v", "--cache", cache, project
        )
        self.contains("adopted project reads as ok", "ok       demo")

    def failure_tests(self, payload: Path) -> None:
        """Ensure failed checks, installs, and commands remain retryable."""
        failing = self.temp / "fail.siml"
        self.write(
            failing,
            f"""name: failing
url: {payload.as_uri()}
check: hash
schedule: 6h
install: |
  echo "about to fail"
  exit 3
""",
        )
        cache = self.temp / "cache-fail"
        self.expect_hacman("failing install exits 2", 2, "--cache", cache, failing)
        self.contains("failure names the exit code", "exit code 3")
        self.expect_hacman(
            "failed install is retried immediately", 2, "--cache", cache, failing
        )
        self.contains("retry runs the script again", "about to fail")

        missing = self.temp / "missing.siml"
        self.write(
            missing,
            f"""name: gone
url: {(self.temp / 'does-not-exist').as_uri()}
check: hash
schedule: always
install: echo "unreachable"
""",
        )
        self.expect_hacman(
            "unreachable url exits 2",
            2,
            "--cache",
            self.temp / "cache-missing",
            missing,
        )
        self.contains("unreachable url is reported", "request failed")

    def plan_script_test(self, payload: Path) -> None:
        """Compare the planned install block with the generated script."""
        project = self.temp / "indent.siml"
        self.write(
            project,
            f"""name: indented
url: {payload.as_uri()}
check: hash
schedule: always
install: |
  for i in 1 2; do
    if [ "$i" = 2 ]; then
      echo "nested $i"
    fi
  done
""",
        )
        cache = self.temp / "cache-indent"
        self.expect_hacman(
            "indentation inside the block is preserved",
            0,
            "-x",
            "--cache",
            cache,
            project,
        )
        self.contains("nested shell block ran", "nested 2")

        plan = self.hacman("--plan", project).stdout
        marker = "install: |\n"
        planned = plan.split(marker, 1)[1] if marker in plan else ""
        planned = "".join(
            line[2:] if line.startswith("  ") else line
            for line in planned.splitlines(keepends=True)
        )
        shutil.rmtree(cache)
        env = self.command_env({"HACMAN_KEEP_TEMP": "1"})
        result = self.hacman("--cache", cache, project, env=env)
        match = re.search(r"^hacman: indented: kept (.+)$", result.stdout, re.MULTILINE)
        kept = Path(match.group(1)) if match else None
        actual = ""
        if kept and kept.exists():
            lines = kept.read_text(encoding="utf-8").splitlines(keepends=True)
            actual = "".join(lines[1:])
        self.check(
            "the plan matches the generated script", bool(kept) and actual == planned
        )
        if kept:
            kept.unlink(missing_ok=True)

    def slot_tests(self) -> None:
        """Name every slot after its project file, never after its contents."""
        cache = self.temp / "cache-slots"
        payload = self.temp / "slot-payload"
        self.write(payload, "v1\n")
        project = self.temp / "slot-url.siml"
        content = (
            f"url: {payload.as_uri()}\ncheck: hash\nschedule: always\ninstall: :\n"
        )
        self.write(project, content)
        self.expect_hacman("a url project sets up", 0, "--cache", cache, project)
        records = [
            p for p in cache.iterdir() if re.fullmatch(r"p-[0-9a-f]{16}", p.name)
        ]
        self.check(
            "a project file gets one p- record", len(records) == 1, repr(records)
        )
        lines = records[0].read_text(encoding="utf-8").split("\n")
        self.check(
            "the record names its canonical source file",
            lines[0].startswith("#hacman-cache 2 ")
            and lines[2] == f"source\t{project.resolve()}",
            repr(lines),
        )

        # An edit changes the identity but not the name: the same slot is
        # invalidated and reused instead of a second one being created.
        self.write(project, content + "# edited\n")
        self.expect_hacman(
            "an edited project sets up again", 0, "--cache", cache, project
        )
        self.check(
            "an edit reuses the slot",
            sorted(p.name for p in cache.iterdir() if not p.name.startswith("gc."))
            == sorted(records[0].name + s for s in ("", ".lock", ".work")),
            repr(sorted(p.name for p in cache.iterdir())),
        )

        # A byte-identical copy at another path is a separate project.
        copy = self.temp / "slot-url-copy.siml"
        copy.write_bytes(project.read_bytes())
        self.expect_hacman("a copy sets up on its own", 0, "--cache", cache, copy)
        self.check(
            "a byte-identical copy gets its own slot",
            len(list(cache.glob("p-*.work"))) == 2,
        )

        # A pipe has no path, so its slot is named after its contents.
        pipe_cache = self.temp / "cache-slots-pipe"
        result = self.run(
            [
                "bash",
                "-c",
                f'"$0" --cache "$1" <(cat "$2")',
                self.binary,
                pipe_cache,
                project,
            ]
        )
        self.check(
            "a project read from a pipe gets a content-addressed slot",
            result.returncode == 0
            and [p.name[:2] for p in pipe_cache.glob("*.work")] == ["c-"],
            result.stdout,
        )
        record = next(
            p
            for p in pipe_cache.iterdir()
            if p.name.startswith("c-") and "." not in p.name
        )
        self.check(
            "a content-addressed record has no source path",
            record.read_text(encoding="utf-8").split("\n")[2] == "source\t-",
        )

    def lock_tests(self) -> None:
        """A waiter whose lock file is deleted must lock the current file."""
        cache = self.temp / "cache-lock"
        started = self.temp / "lock-started"
        release = self.temp / "lock-release"
        project = self.temp / "lock.siml"
        self.write(
            project,
            f"""sandboxed: false
command: touch "{started}"; while [ ! -e "{release}" ]; do sleep 0.05; done
schedule: always
""",
        )
        release.touch()
        self.expect_hacman("the lock project runs", 0, "--cache", cache, project)
        started.unlink()
        release.unlink()
        lock = next(cache.glob("p-*.lock"))

        # A helper that is not hacman's ancestor holds the lock, lets hacman
        # block on it, then deletes the file while holding it and releases
        # it, as the cleanup does. (An ancestor holding it would trip the
        # re-entrancy check instead.)
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import fcntl, os, sys\n"
                "fd = os.open(sys.argv[1], os.O_RDWR)\n"
                "fcntl.lockf(fd, fcntl.LOCK_EX)\n"
                "print('locked', flush=True)\n"
                "sys.stdin.readline()\n"
                "os.unlink(sys.argv[1])\n"
                "os.close(fd)\n",
                lock,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert holder.stdin is not None and holder.stdout is not None
        holder.stdout.readline()
        waiter = subprocess.Popen(
            [self.binary, "--cache", cache, project],
            env=self.base_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.5)
        holder.stdin.write("\n")
        holder.stdin.flush()
        holder.wait(timeout=10)
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        locked_current = False
        if lock.exists():
            probe = os.open(lock, os.O_RDWR)
            try:
                fcntl.lockf(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                locked_current = True
            os.close(probe)
        release.touch()
        self.check(
            "a waiter on a deleted lock file holds the current lock file",
            started.exists() and locked_current,
        )
        self.check("the waiter finishes its setup", waiter.wait(timeout=10) == 0)

    def gc_worker_pids(self) -> list[int]:
        """Return hacman processes still running from the tested binary."""
        pids = []
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                if os.readlink(entry / "exe") == str(self.binary.resolve()):
                    pids.append(int(entry.name))
            except OSError:
                continue
        return pids

    def wait_for(self, condition, timeout: float = 10) -> bool:
        """Poll `condition` until it holds or `timeout` seconds pass."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.02)
        return bool(condition())

    def trash_tests(self) -> None:
        """An invalidated work directory is emptied at once, removed later."""
        cache = self.temp / "cache-trash"
        project = self.temp / "trash.siml"
        # A read-only directory below the work directory, as Go creates them,
        # must not stop the removal.
        content = (
            "sandboxed: false\n"
            "command: mkdir -p ro && echo x >ro/f && chmod 555 ro\n"
            "schedule: always\n"
        )
        self.write(project, content)
        gc_env = self.command_env({"HACMAN_GC": "1"})
        self.expect_hacman("the trash project sets up", 0, "--cache", cache, project)
        # A fresh stamp keeps the daily full pass, which starts gc.log afresh,
        # out of these runs.
        (cache / "gc.stamp").touch()

        def trash() -> list[Path]:
            return sorted(cache.glob("p-*.trash-*"))

        # Each edit changes the identity, so the next run discards the work
        # directory before it sets up again.
        self.write(project, content + "# 1\n")
        self.expect_hacman(
            "an invalidated project sets up again",
            0,
            "--cache",
            cache,
            project,
            env=gc_env,
        )
        self.check(
            "the background worker removes the discarded work directory",
            self.wait_for(lambda: not trash()),
            repr(trash()),
        )
        log = cache / "gc.log"
        self.check(
            "the worker logs what it removed",
            log.exists() and "(trash)" in log.read_text(encoding="utf-8"),
        )
        self.check(
            "the new work directory has the fresh setup",
            len(list(cache.glob("p-*.work/ro/f"))) == 1,
        )

        log.unlink()
        self.write(project, content + "# 2\n")
        self.expect_hacman(
            "HACMAN_GC=0 still sets up an invalidated project",
            0,
            "--cache",
            cache,
            project,
        )
        self.check(
            "HACMAN_GC=0 removes the discarded work directory in the foreground",
            not trash() and not log.exists(),
            repr(trash()),
        )

        # Hold gc.lock from a helper so the worker blocks: hacman, and a
        # caller reading its output through a pipe, must finish anyway.
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import fcntl, os, sys\n"
                "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
                "fcntl.lockf(fd, fcntl.LOCK_EX)\n"
                "print('locked', flush=True)\n"
                "sys.stdin.readline()\n",
                cache / "gc.lock",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert holder.stdin is not None and holder.stdout is not None
        holder.stdout.readline()
        self.write(project, content + "# 3\n")
        before = set(self.gc_worker_pids())
        started = time.monotonic()
        result = self.run(
            [
                "bash",
                "-c",
                '"$0" --cache "$1" "$2"; wait',
                self.binary,
                cache,
                project,
            ],
            env=gc_env,
        )
        self.check(
            "a blocked worker does not hold up the caller's pipe or wait",
            result.returncode == 0 and time.monotonic() - started < 5,
            result.stdout,
        )
        self.check("the trash waits for the busy worker", len(trash()) == 1)
        workers = [p for p in self.gc_worker_pids() if p not in before]
        details = []
        for pid in workers:
            proc = Path(f"/proc/{pid}")
            try:
                # Fields after the command name: [3] session, [16] nice.
                fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
                fds = [os.readlink(fd) for fd in (proc / "fd").iterdir()]
            except OSError:
                continue
            details.append((fields[3], fields[16], fds))
        self.check(
            "the worker runs detached in its own session at nice 19",
            len(details) == 1
            and int(details[0][0]) != os.getsid(0)
            and details[0][1] == "19"
            and not any(fd.startswith("pipe:") for fd in details[0][2]),
            repr(details),
        )
        holder.stdin.write("\n")
        holder.stdin.flush()
        holder.wait(timeout=10)
        self.check(
            "the worker removes the trash once the lock is free",
            self.wait_for(lambda: not trash()),
            repr(trash()),
        )

        self.expect_hacman(
            "an invalid HACMAN_GC value is rejected",
            1,
            "--help",
            env=self.command_env({"HACMAN_GC": "yes"}),
        )
        self.contains(
            "the HACMAN_GC value error is explained", "HACMAN_GC must be 0 or 1"
        )

    def gc_slot(self, cache: Path, name: str, content: str = "") -> tuple[Path, str]:
        """Set up a command project and return its file and slot key."""
        project = self.temp / "gc-projects" / f"{name}.siml"
        self.write(
            project,
            content or "sandboxed: false\ncommand: echo x >out\nschedule: 6h\n",
        )
        result = self.hacman("--cache", cache, project)
        assert result.returncode == 0, result.stdout
        for record in cache.glob("p-*"):
            if "." in record.name:
                continue
            if f"source\t{project.resolve()}\n" in record.read_text(encoding="utf-8"):
                return project, record.name
        raise AssertionError(f"no slot for {project}")

    @staticmethod
    def slot_entries(cache: Path, key: str) -> list[str]:
        """Return every entry that belongs to slot `key`."""
        return sorted(
            p.name
            for p in cache.iterdir()
            if p.name == key or p.name.startswith(key + ".")
        )

    @staticmethod
    def age_missing(cache: Path, key: str, days: float) -> None:
        """Pretend slot `key`'s source has been missing for `days` days."""
        since = int(time.time() - days * 86400)
        (cache / "gc.state").write_text(
            f"#hacman-gc-state 1\n{key}\t{since}\n", encoding="utf-8"
        )

    def gc(self, cache: Path, *args: str, env: dict[str, str] | None = None):
        """Run a foreground cleanup pass."""
        return self.hacman("--gc", "--cache", cache, *args, env=env)

    def gc_tests(self) -> None:
        """Exercise the full cleanup pass, its trigger, and its safety rules."""
        hexkey = "0123456789abcdef"

        # Slots of older hacman versions go; nothing hacman did not create is
        # ever touched.
        cache = self.temp / "gc-legacy"
        cache.mkdir()
        (cache / f"url-{hexkey}").write_text("#hacman-cache 1 x\n")
        (cache / f"cmd-{hexkey}.work" / "ro").mkdir(parents=True)
        (cache / f"cmd-{hexkey}.work" / "ro" / "f").write_text("x")
        (cache / f"cmd-{hexkey}.work" / "ro").chmod(0o555)
        (cache / f"cmd-{hexkey}.lock").touch()
        unrelated = ["notes.txt", "p-xyz", f"p-{hexkey}.bak", f"p-{hexkey[:-1]}"]
        for name in unrelated:
            (cache / name).write_text("mine")
        self.check("--gc runs", self.gc(cache).returncode == 0, self.output)
        self.check(
            "--gc removes slots of older hacman versions",
            not list(cache.glob("url-*")) and not list(cache.glob("cmd-*")),
            repr(sorted(p.name for p in cache.iterdir())),
        )
        self.check(
            "--gc leaves entries it did not create alone",
            all((cache / name).exists() for name in unrelated),
        )
        self.contains("--gc reports its removals", f"removed cmd-{hexkey}")

        # A missing source is kept for a grace period that gc.state carries
        # from pass to pass.
        cache = self.temp / "gc-missing"
        project, key = self.gc_slot(cache, "missing")
        _, kept_key = self.gc_slot(cache, "present")
        project.unlink()
        self.gc(cache)
        state = (cache / "gc.state").read_text(encoding="utf-8")
        self.check(
            "a freshly missing source keeps its slot",
            self.slot_entries(cache, key) == [key, key + ".lock", key + ".work"],
        )
        self.contains("the pass reports the missing source", f"kept {key}: source")
        self.check(
            "gc.state remembers when the source went missing",
            key in state and kept_key not in state,
            state,
        )
        self.gc(cache)
        self.check(
            "the missing-since time survives the next pass",
            (cache / "gc.state").read_text(encoding="utf-8") == state,
        )
        project.write_text("sandboxed: false\ncommand: echo x >out\nschedule: 6h\n")
        self.gc(cache)
        self.check(
            "a source that reappears is forgotten by gc.state",
            key not in (cache / "gc.state").read_text(encoding="utf-8"),
        )
        project.unlink()
        self.age_missing(cache, key, 6.9)
        self.gc(cache)
        self.check(
            "a source missing for 6.9 days keeps its slot", (cache / key).exists()
        )
        self.age_missing(cache, key, 7.1)
        self.gc(cache)
        self.check(
            "a source missing for over 7 days loses its slot",
            self.slot_entries(cache, key) == [],
            repr(self.slot_entries(cache, key)),
        )
        self.check("a present source keeps its slot", (cache / kept_key).exists())

        # Unreadable is not missing.
        if os.geteuid() != 0:
            cache = self.temp / "gc-unreadable"
            project, key = self.gc_slot(cache, "hidden/project")
            self.age_missing(cache, key, 30)
            project.parent.chmod(0)
            try:
                self.gc(cache)
            finally:
                project.parent.chmod(0o755)
            self.check(
                "a source that cannot be checked keeps its slot",
                (cache / key).exists() and f"kept {key}: cannot check" in self.output,
                self.output,
            )

        # Content-addressed slots expire when unused; a cache hit is a use.
        cache = self.temp / "gc-stdin"
        stdin_project = "sandboxed: false\ncommand: echo x >out\nschedule: 6h\n"
        self.expect_hacman(
            "a stdin project sets up", 0, "--cache", cache, "-", stdin=stdin_project
        )
        record = next(p for p in cache.glob("c-*") if "." not in p.name)
        old = time.time() - 29 * 86400
        os.utime(record, (old, old))
        self.gc(cache)
        self.check("a c- slot used 29 days ago is kept", record.exists())
        self.expect_hacman(
            "a stdin project hits", 0, "--cache", cache, "-", stdin=stdin_project
        )
        self.check(
            "a cache hit marks the c- slot as used",
            record.stat().st_mtime > time.time() - 60,
        )
        old = time.time() - 31 * 86400
        os.utime(record, (old, old))
        self.gc(cache)
        self.check(
            "a c- slot unused for 31 days is removed",
            self.slot_entries(cache, record.name) == [],
            repr(sorted(p.name for p in cache.iterdir())),
        )

        # A slot whose lock is held is in use and kept.
        cache = self.temp / "gc-held"
        project, key = self.gc_slot(cache, "held")
        project.unlink()
        self.age_missing(cache, key, 8)
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import fcntl, os, sys\n"
                "fd = os.open(sys.argv[1], os.O_RDWR)\n"
                "fcntl.lockf(fd, fcntl.LOCK_EX)\n"
                "print('locked', flush=True)\n"
                "sys.stdin.readline()\n",
                cache / f"{key}.lock",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert holder.stdin is not None and holder.stdout is not None
        holder.stdout.readline()
        self.gc(cache)
        holder.stdin.write("\n")
        holder.stdin.flush()
        holder.wait(timeout=10)
        self.check(
            "a slot whose lock is held is kept",
            (cache / key).exists() and f"kept {key}: in use" in self.output,
            self.output,
        )
        self.gc(cache)
        self.check("the slot goes once its lock is free", not (cache / key).exists())

        # Killing the pass at any point leaves a state the next pass finishes.
        for step in range(1, 6):
            cache = self.temp / f"gc-kill-{step}"
            project, key = self.gc_slot(cache, f"kill-{step}")
            project.unlink()
            self.age_missing(cache, key, 8)
            killed = self.gc(
                cache, env=self.command_env({"HACMAN_GC_TEST_KILL_AFTER": str(step)})
            )
            self.gc(cache)
            self.check(
                f"a pass killed at point {step} converges on the next pass",
                killed.returncode == -signal.SIGKILL
                and self.slot_entries(cache, key) == [],
                f"{killed.returncode} {self.slot_entries(cache, key)}",
            )

        # Symlinks are removed as entries, never followed.
        cache = self.temp / "gc-symlinks"
        cache.mkdir()
        outside = self.temp / "gc-outside"
        outside.mkdir()
        (outside / "keep").write_text("x")
        (cache / f"p-{hexkey}.work").symlink_to(outside)
        (cache / f"p-{'1' * 16}").symlink_to(outside / "keep")
        self.gc(cache)
        self.check(
            "symlinked work directories and records are unlinked",
            not list(cache.glob("p-*")),
            repr(sorted(p.name for p in cache.iterdir())),
        )
        self.check("symlink targets are kept", (outside / "keep").exists())

        # --dry-run reports exactly what the real pass removes and changes
        # nothing.
        cache = self.temp / "gc-dry"
        project, gone = self.gc_slot(cache, "dry-gone")
        project.unlink()
        self.age_missing(cache, gone, 8)
        self.gc_slot(cache, "dry-kept")
        (cache / f"url-{hexkey}").write_text("#hacman-cache 1 x\n")
        (cache / f"p-{hexkey}.trash-{hexkey}").mkdir()
        old_tmp = cache / f"p-{hexkey}.tmp.123"
        new_tmp = cache / f"p-{hexkey}.tmp.456"
        old_tmp.touch()
        new_tmp.touch()
        old = time.time() - 7200
        os.utime(old_tmp, (old, old))

        def listing() -> list[tuple[str, float]]:
            return sorted((p.name, p.lstat().st_mtime) for p in cache.iterdir())

        before = listing()
        dry = self.gc(cache, "--dry-run")
        would = set(re.findall(r"^would remove (\S+)", dry.stdout, re.MULTILINE))
        self.check("a dry run changes nothing", listing() == before, repr(listing()))
        real = self.gc(cache)
        removed = set(re.findall(r"^removed (\S+)", real.stdout, re.MULTILINE))
        self.check(
            "a dry run reports what the real pass removes",
            would == removed
            and removed
            == {gone, f"url-{hexkey}", f"p-{hexkey}.trash-{hexkey}", old_tmp.name},
            f"{sorted(would)}\n{sorted(removed)}",
        )
        self.check("a recent temporary file is kept", new_tmp.exists())

        self.expect_hacman(
            "--gc takes no FILE", 1, "--gc", "--cache", cache, self.temp / "x.siml"
        )
        self.expect_hacman(
            "HACMAN cannot contain --gc",
            1,
            "--help",
            env=self.command_env({"HACMAN": "--gc"}),
        )

        # The trigger: a normal run starts a pass when gc.stamp is due;
        # inspection modes, nested runs and HACMAN_GC=0 never do.
        cache = self.temp / "gc-trigger"
        project, key = self.gc_slot(cache, "trigger")
        stamp = cache / "gc.stamp"
        gc_env = self.command_env({"HACMAN_GC": "1"})
        quiet = [
            ("--plan", gc_env),
            ("--check-only", gc_env),
            ("--dry-run", gc_env),
            ("-v", self.command_env({"HACMAN_GC": "1", "HACMAN_NAME": "outer"})),
            ("-v", self.base_env),
        ]
        for option, env in quiet:
            self.hacman("--cache", cache, option, project, env=env)
        time.sleep(0.3)
        self.check(
            "inspection modes, nested runs and HACMAN_GC=0 start no pass",
            not stamp.exists(),
        )
        self.hacman("--cache", cache, project, env=gc_env)
        self.check(
            "a normal run starts a pass when none ran yet",
            self.wait_for(
                lambda: (cache / "gc.log").exists()
                and "full pass" in (cache / "gc.log").read_text(encoding="utf-8")
            ),
        )
        self.wait_for(lambda: stamp.exists())
        (cache / "gc.log").unlink()
        self.hacman("--cache", cache, project, env=gc_env)
        time.sleep(0.3)
        self.check("a fresh stamp starts no pass", not (cache / "gc.log").exists())
        old = time.time() - 25 * 3600
        os.utime(stamp, (old, old))
        self.hacman("--cache", cache, project, env=gc_env)
        self.check(
            "a day-old stamp starts the next pass",
            self.wait_for(lambda: (cache / "gc.log").exists())
            and self.wait_for(lambda: stamp.stat().st_mtime > time.time() - 60),
        )

    def command_tests(self) -> None:
        """Exercise scheduled commands, identities, workdirs, and failures."""
        cache = self.temp / "cache-cmd"
        marker = self.temp / "ran.log"
        marker.write_text("", encoding="utf-8")
        env = self.command_env({"TMPDIR_FOR_TEST": str(self.temp)})
        first = self.temp / "cmd-a.siml"
        self.write(
            first,
            f"""name: first-file
sandboxed: false
command: echo "ran in $(pwd)" >>"{marker}"
schedule: 6h
""",
        )
        second = self.temp / "cmd-b.siml"
        second.write_text(
            first.read_text(encoding="utf-8").replace(
                "name: first-file", "name: second-file"
            ),
            encoding="utf-8",
        )
        self.expect_hacman(
            "command project runs", 0, "--cache", cache, "-v", first, env=env
        )
        self.contains("verbose announces the run", "run      first-file")
        workdirs = list(cache.glob("p-*.work"))
        self.check(
            "the command ran in its cache work directory",
            self.line_count(marker) == 1
            and len(workdirs) == 1
            and f"ran in {workdirs[0]}\n" == marker.read_text(encoding="utf-8"),
        )
        self.expect_hacman(
            "command respects its schedule", 0, "--cache", cache, "-v", first, env=env
        )
        self.contains(
            "second invocation is skipped", "skip     first-file (next run in"
        )
        # The identity is the whole file, so a copy that differs only in its
        # name is a different project: it runs on its own and has its own
        # record and work directory.
        self.expect_hacman(
            "a renamed copy of the file is a different project",
            0,
            "--cache",
            cache,
            "-v",
            second,
            env=env,
        )
        self.contains("the renamed copy runs", "run      second-file")
        self.check("the renamed copy ran the command", self.line_count(marker) == 2)
        records = [
            path
            for path in cache.rglob("*")
            if path.is_file() and path.suffix != ".lock"
        ]
        self.check(
            "each file has its own cache record",
            len(records) == 2,
            "\n".join(map(str, records)),
        )
        second_workdirs = [
            path for path in cache.glob("p-*.work") if path not in workdirs
        ]

        self.expect_hacman(
            "--force runs a scheduled command again",
            0,
            "-f",
            "--cache",
            cache,
            first,
            env=env,
        )
        self.check(
            "--force ran the command again", self.line_count(marker) == 3
        )

        # The record and work directory belong to the file's bytes, so any
        # other file gets its own schedule and its own work directory.
        third = self.temp / "cmd-c.siml"
        third.write_text(
            first.read_text(encoding="utf-8").replace(
                f'>>"{marker}"', f'>>"{marker}"; true'
            ),
            encoding="utf-8",
        )
        self.expect_hacman(
            "a different command is a different record",
            0,
            "--cache",
            cache,
            third,
            env=env,
        )
        other_workdirs = [
            path
            for path in cache.glob("p-*.work")
            if path not in workdirs + second_workdirs
        ]
        marker_lines = marker.read_text(encoding="utf-8").splitlines()
        self.check(
            "the other command ran on its own schedule in its own work directory",
            self.line_count(marker) == 4
            and len(other_workdirs) == 1
            and marker_lines[-1] == f"ran in {other_workdirs[0]}",
        )

        # A due rerun keeps the work directory so commands can reuse state
        # they downloaded before; only a missing or non-matching record
        # starts it over empty.
        kept = workdirs[0] / "kept-state"
        kept.write_text("state\n", encoding="utf-8")
        self.expect_hacman(
            "a due command reruns", 0, "-f", "--cache", cache, first, env=env
        )
        self.check(
            "a due rerun keeps the command's work directory",
            self.line_count(marker) == 5 and kept.exists(),
        )
        (cache / workdirs[0].name.removesuffix(".work")).unlink()
        self.expect_hacman(
            "a command without a record runs again", 0, "--cache", cache, first, env=env
        )
        self.check(
            "a missing record empties the command's work directory",
            self.line_count(marker) == 6 and workdirs[0].is_dir() and not kept.exists(),
        )

        failed_marker = self.temp / "ran.log.fail"
        failed_marker.write_text("", encoding="utf-8")
        failing = self.temp / "cmd-fail.siml"
        self.write(
            failing,
            f"""name: failing-command
sandboxed: false
command: echo attempt >>"{failed_marker}"; exit 7
schedule: 6h
""",
        )
        self.expect_hacman(
            "a failing command exits 2", 2, "--cache", cache, failing, env=env
        )
        self.contains("the exit code is reported", "command failed with exit code 7")
        self.expect_hacman(
            "a failing command is retried at once",
            2,
            "--cache",
            cache,
            failing,
            env=env,
        )
        self.check(
            "the failed run was not recorded", self.line_count(failed_marker) == 2
        )
        self.expect_hacman(
            "--check-only reports a due command as exit 10",
            10,
            "-c",
            "--cache",
            cache,
            failing,
            env=env,
        )
        self.contains("due command is named", "due      failing-command")
        self.expect_hacman(
            "--adopt records a command without running it",
            0,
            "-a",
            "--cache",
            cache,
            failing,
            env=env,
        )
        self.check(
            "--adopt did not run the command", self.line_count(failed_marker) == 2
        )
        self.expect_hacman(
            "an adopted command is now on its schedule",
            0,
            "-v",
            "--cache",
            cache,
            failing,
            env=env,
        )
        self.contains(
            "adopted command is skipped", "skip     failing-command (next run in"
        )

        fake_home = self.temp / "fake-home"
        fake_home.mkdir()
        home_marker = self.temp / "ran.log.home"
        at_home = self.temp / "cmd-home.siml"
        self.write(
            at_home,
            f"""name: at-home
sandboxed: false
command: pwd >"{home_marker}"
schedule: always
""",
        )
        home_env = env.copy()
        home_env["HOME"] = str(fake_home)
        self.expect_hacman(
            "an unsandboxed command project runs",
            0,
            "--cache",
            cache,
            at_home,
            env=home_env,
        )
        ran_in = Path(home_marker.read_text(encoding="utf-8").strip())
        self.check(
            "an unsandboxed command still runs in its cache work directory",
            ran_in != fake_home
            and ran_in.parent == cache
            and ran_in.name.startswith("p-")
            and ran_in.name.endswith(".work"),
        )

    def shim_tests(self) -> None:
        """Verify handoff, argument boundaries, output, and exit statuses."""
        cache = self.temp / "cache-shim"
        bin_dir = self.temp / "bin"
        bin_dir.mkdir()
        setup_log = self.temp / "setup.log"
        setup_log.write_text("", encoding="utf-8")
        program = bin_dir / "prog"
        self.write(
            program,
            """#!/bin/sh
echo "prog-ran"
for arg in "$@"; do echo "arg:$arg"; done
""",
            executable=True,
        )
        env = self.command_env({"TMPDIR_FOR_TEST": str(self.temp)})
        shim = self.temp / "shim.siml"
        self.write(
            shim,
            f"""name: shimmed
sandboxed: false
command: echo setup >>"{setup_log}"
bin-path: {program}
schedule: 6h
""",
        )
        self.expect_hacman(
            "the shim sets up and then execs",
            0,
            "-v",
            "--cache",
            cache,
            shim,
            "--flag",
            "two words",
            env=env,
        )
        self.contains("the setup ran", "run      shimmed")
        self.contains("the program ran", "prog-ran")
        self.contains("an option-looking argument is forwarded", "arg:--flag")
        self.contains("argument boundaries survive", "arg:two words")
        self.check("the setup ran once", self.line_count(setup_log) == 1)

        self.expect_hacman(
            "a project that is not due still execs",
            0,
            "--cache",
            cache,
            shim,
            "again",
            env=env,
        )
        self.contains("the program ran again", "prog-ran")
        self.contains("its argument came through", "arg:again")
        self.check("the skipped setup did not run", self.line_count(setup_log) == 1)

        self.expect_hacman(
            "options after FILE belong to the program",
            0,
            "--cache",
            cache,
            shim,
            "--plan",
            "-v",
            env=env,
        )
        self.contains("--plan after FILE was forwarded", "arg:--plan")
        self.missing("--plan after FILE did not print a plan", "cache-identity:")

        result = self.run(
            [self.binary, "-v", "--cache", cache, shim, "x"],
            env=env,
            stderr_to_stdout=False,
        )
        self.check(
            "status output stays off the program's stdout",
            result.stdout == "prog-ran\narg:x\n",
        )

        stderr_program = bin_dir / "stderr-prog"
        self.write(
            stderr_program,
            """#!/bin/sh
printf 'first problem\nsecond problem\nlast problem' >&2
printf 'program output\n'
""",
            executable=True,
        )
        stderr_shim = self.temp / "stderr-shim.siml"
        self.write(
            stderr_shim,
            f"""name: stderr-shim
sandboxed: false
command: :
bin-path: {stderr_program}
schedule: always
""",
        )
        # Capture stderr separately so this checks the exact line-oriented
        # status prefix while proving the handed-off program is untouched.
        stderr_result = self.run(
            [self.binary, "-v", "--cache", self.temp / "cache-stderr", stderr_shim],
            env=env,
            stderr_to_stdout=False,
        )
        self.check(
            "hacman status is prefixed and program stderr is untouched",
            stderr_result.stderr
            == "hacman: run      stderr-shim\nfirst problem\n"
            "second problem\nlast problem",
            f"stdout:\n{stderr_result.stdout}stderr:\n{stderr_result.stderr}",
        )
        self.check("program stdout remains unchanged", stderr_result.stdout == "program output\n")

        fail_program = bin_dir / "failprog"
        self.write(fail_program, "#!/bin/sh\nexit 3\n", executable=True)
        shim_fail = self.temp / "shim-fail.siml"
        shim_fail.write_text(
            re.sub(
                r"^bin-path: .*$",
                f"bin-path: {fail_program}",
                shim.read_text(encoding="utf-8"),
                flags=re.MULTILINE,
            ),
            encoding="utf-8",
        )
        self.expect_hacman(
            "the program's exit status is passed through",
            3,
            "--cache",
            cache,
            shim_fail,
            env=env,
        )

        absent = bin_dir / "absent"
        shim_absent = self.temp / "shim-absent.siml"
        shim_absent.write_text(
            re.sub(
                r"^bin-path: .*$",
                f"bin-path: {absent}",
                shim.read_text(encoding="utf-8"),
                flags=re.MULTILINE,
            ),
            encoding="utf-8",
        )
        self.expect_hacman(
            "a missing program exits 127", 127, "--cache", cache, shim_absent, env=env
        )
        self.contains("the missing program is named", "cannot execute")

        bad_setup = self.temp / "shim-badsetup.siml"
        self.write(
            bad_setup,
            f"""name: bad-setup
sandboxed: false
command: exit 5
bin-path: {program}
schedule: always
""",
        )
        self.expect_hacman(
            "a failed setup does not exec", 2, "--cache", cache, bad_setup, env=env
        )
        self.missing("the program was not started", "prog-ran")

        self.expect_hacman(
            "arguments without a bin-path are an error",
            1,
            "--cache",
            cache,
            self.temp / "cmd-a.siml",
            "surplus",
            env=env,
        )
        self.contains("the missing bin-path is explained", "need a 'bin-path'")
        self.expect_hacman(
            "--plan does not exec", 0, "--cache", cache, "--plan", shim, env=env
        )
        self.missing("--plan did not start the program", "prog-ran")
        self.contains("--plan describes the hand-over", "exec: bin-path")
        self.bin_map_tests()

    def bin_map_tests(self) -> None:
        """Verify that a bin-path mapping lets symlinked names select programs."""
        cache = self.temp / "cache-bin-map"
        multi = self.temp / "multi"
        (multi / "other").mkdir(parents=True)
        setup_log = self.temp / "bin-map-setup.log"
        setup_log.write_text("", encoding="utf-8")
        impl = multi / "impl.siml"
        # The setup provides foo and bar but deliberately not qux, which is
        # listed anyway to check that a listed but missing program keeps
        # triggering the setup, like every missing cache-relative bin-path.
        self.write(
            impl,
            f"""#!/usr/bin/env -S {self.binary} --cache {cache}
name: multi-call
command: echo setup >>"{setup_log}"; for t in foo bar; do printf '#!/bin/sh\\necho "%s:$*"\\n' "$t" > "$t"; chmod 755 "$t"; done
sandbox-write-dirs: [{self.temp}]
bin-path:
  foo: foo
  bar: bar
  qux: qux
schedule: weekly
""",
            executable=True,
        )
        for name in ("foo", "bar", "bar.siml", "qux", "baz"):
            (multi / name).symlink_to("impl.siml")
        # A symlink that keeps the target's name counts as the file itself.
        (multi / "other" / "impl.siml").symlink_to("../impl.siml")
        env = self.command_env()

        def calls(name: str, argv: list[str | Path], output: str) -> None:
            """Run one invocation and require the selected program's output."""
            self.expect(f"{name} runs", 0, argv, env=env)
            self.check(
                f"{name} selects its program", self.output == output, self.output
            )

        calls("a listed name", [multi / "foo", "1"], "foo:1\n")
        calls("another listed name", [multi / "bar", "2"], "bar:2\n")
        self.check("both names share one setup", self.line_count(setup_log) == 1)
        records = sorted(p.name for p in cache.glob("p-*") if p.suffix == "")
        self.check("both names share one record", len(records) == 1, repr(records))
        calls("a .siml suffix", [multi / "bar.siml", "s"], "bar:s\n")
        calls("the file itself", [impl, "d"], "foo:d\n")
        calls("a same-named symlink", [multi / "other" / "impl.siml", "o"], "foo:o\n")

        # A name resolved via PATH arrives as an absolute path, while a
        # relative FILE keeps its directory; only the last component counts.
        path_env = self.command_env({"PATH": f"{multi}{os.pathsep}{env['PATH']}"})
        self.expect("a name found via PATH runs", 0, ["bar", "p"], env=path_env)
        self.check(
            "the PATH lookup selected bar", self.output == "bar:p\n", self.output
        )
        result = self.run(
            [self.binary, "--cache", cache, "multi/bar", "r"], env=env, cwd=self.temp
        )
        self.check(
            "a relative FILE selects by its last component",
            result.returncode == 0 and result.stdout == "bar:r\n",
            result.stdout,
        )
        relative_default = self.run(
            [self.binary, "--cache", cache, "multi/impl.siml", "r"],
            env=env,
            cwd=self.temp,
        )
        self.check(
            "a relative FILE under its own name runs the default",
            relative_default.returncode == 0 and relative_default.stdout == "foo:r\n",
            relative_default.stdout,
        )
        self.expect_hacman(
            "standard input runs the default",
            0,
            "--cache",
            cache,
            "-",
            "i",
            env=env,
            stdin=impl.read_text(encoding="utf-8"),
        )
        self.check("standard input selected foo", self.output == "foo:i\n", self.output)
        # Standard input has no path, so it gets a content-addressed slot of
        # its own and sets up once there; the named files kept theirs.
        self.check(
            "standard input sets up in its own slot", self.line_count(setup_log) == 2
        )

        self.expect("an unlisted name is rejected", 1, [multi / "baz"], env=env)
        self.contains("the allowed names are listed", "'baz' is not one of")
        self.contains("the list names every entry", "foo, bar, qux")
        self.check("the rejected name ran no setup", self.line_count(setup_log) == 2)

        # Removing the work directory must still be repaired automatically.
        for workdir in cache.glob("p-*.work"):
            shutil.rmtree(workdir)
        calls("a removed work directory", [multi / "foo", "w"], "foo:w\n")
        self.check("the removal reran the setup", self.line_count(setup_log) == 3)

        self.expect("a listed but missing program", 127, [multi / "qux"], env=env)
        self.expect("it stays missing", 127, [multi / "qux"], env=env)
        self.check(
            "a listed but missing program reruns the setup each time",
            self.line_count(setup_log) == 5,
        )

    def execute(self) -> int:
        """Run the complete suite and return its process exit status."""
        self.log_debug()
        self.ensure_binary()
        os.chdir(self.root)
        if self.golden_tests():
            return 0
        self.example_plans()
        self.repro_tests()

        if shutil.which("curl") is None:
            print(
                "[test] SKIP behavioural tests: curl is not installed", file=sys.stderr
            )
            print(f"[test] ran {self.assertions} assertions")
            return 1 if self.failures else 0

        with tempfile.TemporaryDirectory() as directory:
            self.temp = Path(directory)
            # Scripts kept after deliberately failing setups would otherwise
            # pile up in the real /tmp on every run.
            self.base_env["TMPDIR"] = directory
            self.self_hash_tests()
            self.input_tests()
            self.cache_version_tests()
            self.trace_tests()
            self.unpack_tests()
            self.embedded_tests()
            self.sandbox_tests()
            self.nested_tests()
            self.signal_tests()
            self.url_pipeline_tests()
            self.slot_tests()
            self.lock_tests()
            self.trash_tests()
            self.gc_tests()
            self.command_tests()
            self.shim_tests()

        print(f"[test] ran {self.assertions} assertions")
        if not self.failures:
            print("[test] all passed")
        return 1 if self.failures else 0


def main() -> int:
    """Entrypoint kept separate for straightforward traceback behavior."""
    return Suite().execute()


if __name__ == "__main__":
    raise SystemExit(main())
