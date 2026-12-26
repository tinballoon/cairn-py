# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tin Balloon LLC
"""The image installs from hashed locks, and from nothing else.

- ``requirements.lock`` is compiled with hashes from ``pyproject.toml``, for the image's Python
  and platform, by the command its header gives. It pins and hashes every package, holds every
  dependency within its range, and holds what each locked package requires, as far as this
  environment can read it. It holds no build tool.
- ``requirements-build.lock`` is compiled the same way from ``requirements-build.in``, which
  names what ``[build-system] requires`` names.
- The Dockerfile has two stages on one base, pinned by digest at the locks' Python, and its
  RUN and COPY lines are the ones held here, word for word. The first stage installs the build
  lock with ``--require-hashes --only-binary :all:`` (wheels only: nothing is built from a
  source archive) and builds the wheel with no index and no build isolation. The second
  installs ``requirements.lock`` the same way, then that wheel, by the
  name and version ``pyproject.toml`` gives, with ``--no-deps --no-index``, then runs
  ``pip check``. It never names the build lock, so no build tool ships.

The header's command keeps every pin the lock holds already (``uv pip compile`` reads its output
file first), so running it again moves nothing. To move one pin, run it with
``--upgrade-package NAME``; to move them all, with ``--upgrade``; then commit the lock it writes.
"""
from __future__ import annotations

import importlib.metadata
import re
import shlex
import tomllib
import warnings
from pathlib import Path

import pytest
from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "requirements.lock"
BUILD_IN = ROOT / "requirements-build.in"
BUILD_LOCK = ROOT / "requirements-build.lock"
DOCKERFILE = ROOT / "Dockerfile"
PYTHON = "3.12"
PLATFORM = "x86_64-unknown-linux-gnu"
WHEELS = "/wheels"
HEADER = "# SPDX-License-Identifier: Apache-2.0"
KEYWORDS = {"FROM", "WORKDIR", "COPY", "RUN", "LABEL", "USER", "ENV", "EXPOSE", "HEALTHCHECK", "CMD"}
"""The instructions the Dockerfile may hold. ADD, ARG, SHELL, ONBUILD and the rest would each
change what a held line does, or add a way in that no held line names."""

_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==([^\s\\;]+) \\$")
_HASH = re.compile(r"^ +--hash=sha256:([0-9a-f]{64})(?: \\)?$")
_BASE = re.compile(r"^python:(\d+\.\d+)\.(\d+)-slim@sha256:[0-9a-f]{64}$")


def locked(path: Path) -> dict[str, tuple[str, list[str]]]:
    """A lock's packages: canonical name -> (version, hashes), read as pip joins its lines. A
    pin continues onto its hashes, each but the last continuing onto the next; anything else
    refuses, so a lock pip would refuse is refused here too."""
    out: dict[str, tuple[str, list[str]]] = {}
    name, continued = "", False
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if continued:
            h = _HASH.match(line)
            assert h, f"line {n} of {path.name} continues a pin and is not a hash"
            out[name][1].append(h.group(1))
            continued = line.endswith("\\")
        elif not line.strip() or line.lstrip().startswith("#"):
            continue
        elif pin := _PIN.match(line):
            name = canonicalize_name(pin.group(1))
            assert name not in out, f"line {n} of {path.name}: {name} twice"
            out[name] = (pin.group(2), [])
            continued = True
        else:
            raise AssertionError(f"line {n} of {path.name} is not a pin that continues onto its "
                                 "hashes, nor a comment")
    assert not continued, f"{path.name} ends inside a continued line"
    return out


def _pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def instructions() -> list[tuple[str, str]]:
    """The Dockerfile's instructions as (keyword, arguments), continued lines joined and comment
    lines dropped, as Docker reads them. The first line is the licence header, so no parser
    directive comes before it and a backslash continues a line; a keyword outside KEYWORDS, or
    a here-document, refuses."""
    lines = DOCKERFILE.read_text(encoding="utf-8").splitlines()
    assert lines[:1] == [HEADER], "the Dockerfile's first line is not the licence header"
    out: list[tuple[str, str]] = []
    parts: list[str] = []
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.endswith("\\"):
            parts.append(s[:-1].strip())
            continue
        word, rest = (" ".join([*parts, s]).split(None, 1) + [""])[:2]
        parts = []
        assert word.upper() in KEYWORDS, f"the Dockerfile holds {word.upper()}"
        assert "<<" not in rest, f"a here-document in {word.upper()}"
        out.append((word.upper(), rest.strip()))
    assert not parts, "the Dockerfile ends inside a continued line"
    return out


def stages() -> list[list[tuple[str, str]]]:
    """The Dockerfile's stages, each its FROM and what follows it."""
    out: list[list[tuple[str, str]]] = []
    for word, rest in instructions():
        if word == "FROM":
            out.append([(word, rest)])
        else:
            assert out, f"{word} comes before any FROM"
            out[-1].append((word, rest))
    return out


def held(stage: list[tuple[str, str]]) -> list[tuple[str, list[str]]]:
    """The stage's RUN and COPY lines, as words."""
    return [(word, shlex.split(rest)) for word, rest in stage if word in {"RUN", "COPY"}]


def base() -> tuple[str, str]:
    """The first stage's base, and its Python version in full."""
    words = stages()[0][0][1].split()
    m = _BASE.match(words[0])
    assert m, f"the base is not python:X.Y.Z-slim pinned by digest: {words[0]}"
    return words[0], f"{m.group(1)}.{m.group(2)}"


def image_environment() -> dict[str, str]:
    """The image's environment, as markers read it."""
    return {**default_environment(), "python_version": PYTHON,
            "python_full_version": base()[1], "sys_platform": "linux",
            "platform_system": "Linux", "platform_machine": "x86_64", "os_name": "posix",
            "implementation_name": "cpython", "platform_python_implementation": "CPython"}


def wheel() -> str:
    """The wheel's file name, from pyproject.toml's name and version."""
    project = _pyproject()["project"]
    name = canonicalize_name(project["name"]).replace("-", "_")
    return f"{name}-{Version(project['version'])}-py3-none-any.whl"


def build_stage() -> list[tuple[str, list[str]]]:
    return [
        ("COPY", [BUILD_LOCK.name, "./"]),
        ("RUN", ["pip", "install", "--no-cache-dir", "--require-hashes", "--only-binary", ":all:", "-r",
                 BUILD_LOCK.name]),
        ("COPY", ["pyproject.toml", "README.md", "LICENSE", "NOTICE", "./"]),
        ("COPY", ["src", "./src"]),
        ("RUN", ["pip", "wheel", "--no-deps", "--no-build-isolation", "--no-index", "-w", WHEELS,
                 "."]),
    ]


def runtime_stage() -> list[tuple[str, list[str]]]:
    w = f"/tmp/{wheel()}"
    return [
        ("RUN", ["useradd", "--create-home", "--uid", "1000", "natms"]),
        ("COPY", [LOCK.name, "LICENSE", "NOTICE", "./"]),
        ("RUN", ["pip", "install", "--no-cache-dir", "--require-hashes", "--only-binary", ":all:", "-r",
                 LOCK.name]),
        ("COPY", ["--from=build", f"{WHEELS}/{wheel()}", "/tmp/"]),
        ("RUN", ["pip", "install", "--no-cache-dir", "--no-deps", "--no-index", w,
                 "&&", "pip", "check", "&&", "rm", w, "&&", "chown", "-R", "natms:natms", "/app"]),
    ]


LOCKS = [pytest.param(LOCK, "pyproject.toml", id="requirements.lock"),
         pytest.param(BUILD_LOCK, BUILD_IN.name, id="requirements-build.lock")]


@pytest.mark.parametrize("path", [ROOT / "README.md", DOCKERFILE], ids=["README.md", "Dockerfile"])
def test_the_text_says_a_pin_moves_only_with_upgrade_package(path):
    """``uv pip compile`` keeps the pins its output file holds, so the header's command run
    again moves none: the text names ``--upgrade-package``."""
    text = " ".join(path.read_text(encoding="utf-8").replace("#", " ").split())
    assert "--upgrade-package NAME" in text
    assert "run the command in the lock's header again and" not in text


@pytest.mark.parametrize(("lock", "source"), LOCKS)
def test_every_package_is_pinned_and_hashed(lock, source):
    packages = locked(lock)
    assert packages, f"{lock.name} holds no package"
    assert sorted(n for n, (_, hashes) in packages.items() if not hashes) == []


@pytest.mark.parametrize(("lock", "source"), LOCKS)
def test_the_header_gives_the_command_that_compiles_it(lock, source):
    """Word for word, so no flag that changes what is locked goes in unseen."""
    head = lock.read_text(encoding="utf-8").splitlines()[:3]
    line = next((x for x in head if "pip compile" in x), "")
    assert shlex.split(line.lstrip("# ")) == [
        "uv", "pip", "compile", "--generate-hashes", "--python-version", PYTHON,
        "--python-platform", PLATFORM, source, "-o", lock.name], line


def test_every_dependency_is_locked_within_its_range():
    lock = locked(LOCK)
    env = image_environment()
    for text in _pyproject()["project"]["dependencies"]:
        req = Requirement(text)
        if req.marker is not None and not req.marker.evaluate(env):
            continue
        name = canonicalize_name(req.name)
        assert name in lock, f"{req.name} is not locked"
        assert req.specifier.contains(lock[name][0], prereleases=True), (text, lock[name][0])


def _installed(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def test_the_lock_holds_what_its_packages_require():
    """From pyproject.toml's dependencies down: each package installed here at its locked
    version has its requirements read, with the extras asked of it, and each that holds in the
    image is locked within its range. A package installed at another version, or not at all,
    is not read, since its requirements may not be the locked version's: so a newer release on
    the index does not fail this. Where nothing could be read, it skips."""
    lock = locked(LOCK)
    env = image_environment()
    todo = [Requirement(x) for x in _pyproject()["project"]["dependencies"]]
    seen: set[tuple[str, str]] = set()
    reached: set[str] = set()
    unread: set[str] = set()
    while todo:
        req = todo.pop()
        if req.marker is not None and not req.marker.evaluate({**env, "extra": ""}):
            continue
        name = canonicalize_name(req.name)
        assert name in lock, f"{req} is not locked"
        assert req.specifier.contains(lock[name][0], prereleases=True), (str(req), lock[name][0])
        reached.add(name)
        if _installed(name) != lock[name][0]:
            unread.add(name)
            continue
        for extra in sorted({"", *req.extras}):
            if (name, extra) in seen:
                continue
            seen.add((name, extra))
            for line in importlib.metadata.requires(name) or []:
                added = Requirement(line)
                if added.marker is None or added.marker.evaluate({**env, "extra": extra}):
                    added.marker = None     # it holds in the image: what it names is wanted
                    todo.append(added)
    if not seen:
        pytest.skip("no locked package is installed here at its locked version")
    if not unread:  # every package was read: nothing outside the walk is locked
        assert sorted(set(lock) - reached) == [], "locked, and required by nothing the image installs"
    else:  # what an unread package requires is not known here: said, not failed
        warnings.warn(f"the lock's names were not checked against the walk: {len(unread)} packages are "
                      f"installed here at another version ({', '.join(sorted(unread))})", stacklevel=1)


def test_the_build_input_names_what_the_build_system_requires():
    named = sorted(str(Requirement(x)) for x in BUILD_IN.read_text(encoding="utf-8").splitlines()
                   if x.strip() and not x.lstrip().startswith("#"))
    wanted = sorted(str(Requirement(x)) for x in _pyproject()["build-system"]["requires"])
    assert named == wanted
    lock = locked(BUILD_LOCK)
    for text in wanted:
        req = Requirement(text)
        name = canonicalize_name(req.name)
        assert name in lock, f"{req.name} is not in {BUILD_LOCK.name}"
        assert req.specifier.contains(lock[name][0], prereleases=True), (text, lock[name][0])


def test_the_image_lock_holds_no_build_tool():
    """What requirements-build.in names is not in requirements.lock."""
    tools = {canonicalize_name(Requirement(x).name)
             for x in BUILD_IN.read_text(encoding="utf-8").splitlines()
             if x.strip() and not x.lstrip().startswith("#")}
    assert sorted(tools & set(locked(LOCK))) == []


def test_the_dockerfile_holds_only_known_instructions_and_pip_reads_no_env():
    words = {word for word, _ in instructions()}
    assert words <= KEYWORDS, words
    for word, rest in instructions():
        if word == "ENV":
            parts = shlex.split(rest)
            names = [parts[0]] if "=" not in parts[0] else [p.split("=", 1)[0] for p in parts]
            assert not [n for n in names if n.upper().startswith(("PIP_", "UV_"))], rest


def test_two_stages_start_from_one_base_pinned_by_digest_at_the_locks_python():
    froms = [stage[0][1].split() for stage in stages()]
    assert len(froms) == 2, froms
    image, full = base()
    assert froms[0] in ([image, "AS", "build"], [image, "as", "build"]), froms[0]
    assert froms[1] == [image], froms[1]
    assert full.rsplit(".", 1)[0] == PYTHON, full
    assert Version(full) in Requirement(f"x{_pyproject()['project']['requires-python']}").specifier


def test_the_build_stage_installs_its_lock_then_builds_the_wheel_offline():
    assert held(stages()[0]) == build_stage()


def test_the_runtime_stage_never_names_the_build_lock():
    named = [f"{word} {rest}" for word, rest in stages()[1]
             if "requirements-build" in rest or "hatch" in rest]
    assert named == []


def test_the_runtime_stage_installs_the_lock_then_the_wheel_then_checks():
    """Word for word: no other COPY, no mount, no other install, however spelled."""
    assert held(stages()[1]) == runtime_stage()


def test_the_wheel_is_the_one_pyproject_names():
    """A version bump that left the Dockerfile behind fails here, not in a build."""
    names = set(re.findall(r"[^\s/]+\.whl", DOCKERFILE.read_text(encoding="utf-8")))
    assert names == {wheel()}
