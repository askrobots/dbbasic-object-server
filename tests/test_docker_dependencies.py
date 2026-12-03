"""The Dockerfile's dependency layer mirrors pyproject.toml's `server` and `scheduler` extras, and
scripts/install.sh (which the one-click install runs) installs the same two.

The image runs both the server and (docker-compose.yml's object-daemon service) the daemon, and every
schedule the shipped packages declare is cron, so the daemon needs croniter: the Dockerfile installs the
`server` extra plus the `scheduler` extra. Its comment says to keep the two in sync; this is what makes
that true. Plain text parsing, no network, no Docker, and no tomllib (Python 3.10 has none).
"""
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
IMAGE_EXTRAS = ("server", "scheduler")


def _extras(pyproject_text):
    """{extra name: [requirement, ...]} from [project.optional-dependencies]."""
    table = re.search(r"^\[project\.optional-dependencies\]\s*$(.*?)(?=^\[)", pyproject_text,
                      re.MULTILINE | re.DOTALL)
    assert table, "pyproject.toml has no [project.optional-dependencies] table"
    extras = {}
    for name, body in re.findall(r"^([A-Za-z0-9_-]+)\s*=\s*\[(.*?)^\]", table.group(1),
                                 re.MULTILINE | re.DOTALL):
        lines = (line.split("#", 1)[0] for line in body.splitlines())
        extras[name] = re.findall(r'"([^"]+)"', "\n".join(lines))
    return extras


def _dockerfile_requirements(dockerfile_text):
    """The requirements the default image installs for the server and daemon: the quoted names of the one
    RUN instruction that pip-installs uvicorn (later stages, such as `tools`, add their own)."""
    joined = re.sub(r"\\\n", " ", dockerfile_text)
    runs = [line for line in joined.splitlines()
            if line.lstrip().startswith("RUN") and "pip install" in line and "uvicorn" in line]
    assert len(runs) == 1, f"expected one RUN that installs uvicorn, found {len(runs)}"
    installs = [part for part in runs[0].split("&&") if "pip install" in part and "--upgrade pip" not in part]
    assert len(installs) == 1, "expected one dependency install in that RUN"
    return re.findall(r'"([^"]+)"', installs[0])


def _wanted(pyproject_text):
    extras = _extras(pyproject_text)
    return sorted(req for name in IMAGE_EXTRAS for req in extras[name])


def test_the_image_installs_exactly_the_server_and_scheduler_extras():
    wanted = _wanted((REPO_ROOT / "pyproject.toml").read_text())
    installed = sorted(_dockerfile_requirements((REPO_ROOT / "Dockerfile").read_text()))
    assert installed == wanted
    # the parsers found something: an empty-equals-empty pass would prove nothing
    assert any(req.startswith("croniter") for req in installed)
    assert any(req.startswith("uvicorn") for req in installed)


def test_the_scheduler_extra_stays_out_of_the_server_extra_and_the_base_install():
    text = (REPO_ROOT / "pyproject.toml").read_text()
    extras = _extras(text)
    assert not any(req.startswith("croniter") for req in extras["server"])
    assert re.search(r"^dependencies\s*=\s*\[\s*\]", text, re.MULTILINE)


def test_the_comparison_fails_when_the_dockerfile_and_pyproject_disagree():
    pyproject = (REPO_ROOT / "pyproject.toml").read_text()
    dockerfile = (REPO_ROOT / "Dockerfile").read_text()
    wanted = _wanted(pyproject)

    # croniter dropped from the image (the bug this guards): the lists differ
    without = dockerfile.replace(' "croniter>=2.0"', "")
    assert without != dockerfile
    assert sorted(_dockerfile_requirements(without)) != wanted

    # a pin changed in one place only
    repinned = dockerfile.replace('"websockets>=12.0"', '"websockets>=13.0"')
    assert repinned != dockerfile
    assert sorted(_dockerfile_requirements(repinned)) != wanted

    # and the other direction: pyproject gains a requirement the image lacks
    widened = pyproject.replace('"croniter>=2.0",', '"croniter>=2.0",\n    "extra-thing>=1",')
    assert widened != pyproject
    assert _wanted(widened) != sorted(_dockerfile_requirements(dockerfile))


def test_extras_parser_ignores_comments_and_other_tables():
    sample = (
        '[project]\nname = "x"\ndependencies = []\n'
        "[project.optional-dependencies]\n"
        "# a comment with \"quoted\" words\n"
        'one = [\n    "a>=1",  # trailing "note"\n    # "commented>=9",\n    "b>=2",\n]\n'
        'two = [\n    "c>=3",\n]\n'
        '[project.urls]\nHomepage = "https://example.invalid"\n'
    )
    assert _extras(sample) == {"one": ["a>=1", "b>=2"], "two": ["c>=3"]}


def test_install_sh_installs_the_scheduler_extra_for_the_daemon_unit_it_creates():
    """install.sh writes and starts dbbasic-object-daemon.service in the same virtualenv, and the one-click
    install runs install.sh: without croniter there, that daemon can never run a cron schedule."""
    text = (REPO_ROOT / "scripts" / "install.sh").read_text()
    installs = [line for line in text.splitlines() if "pip install" in line and "-e" in line]
    assert len(installs) == 1, installs
    match = re.search(r"\[([a-z,]+)\]", installs[0])
    assert match, installs[0]
    assert set(match.group(1).split(",")) == set(IMAGE_EXTRAS)
    assert "dbbasic-object-daemon.service" in text


# The optional `tools` stage: the third-party libraries objects ported from older servers import.
TOOLS_PACKAGES = ("pillow", "pyyaml", "requests", "markdown")


def _tools_requirements(dockerfile_text):
    """The quoted requirements the `tools` stage pip-installs."""
    joined = re.sub(r"\\\n", " ", dockerfile_text)
    stage = re.search(r"^FROM\s+\S+\s+AS\s+tools\s*$(.*?)(?=^FROM\s|\Z)", joined,
                      re.MULTILINE | re.DOTALL | re.IGNORECASE)
    assert stage, "the Dockerfile has no `tools` stage"
    installs = [line for line in stage.group(1).splitlines()
                if line.lstrip().startswith("RUN") and "pip install" in line]
    return [req for line in installs for req in re.findall(r'"([^"]+)"', line)]


def test_the_tools_stage_installs_every_expected_package_exactly_pinned():
    installed = _tools_requirements((REPO_ROOT / "Dockerfile").read_text())
    names = {}
    for req in installed:
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==\d+(\.\d+)*", req)
        assert match, f"tools-stage requirement {req!r} is not pinned with =="
        names[match.group(1).lower()] = req
    assert sorted(names) == sorted(TOOLS_PACKAGES)


def test_the_tools_stage_check_fails_when_markdown_is_missing_or_unpinned():
    dockerfile = (REPO_ROOT / "Dockerfile").read_text()
    pin = next(req for req in _tools_requirements(dockerfile) if req.startswith("markdown=="))
    without = dockerfile.replace(f' "{pin}"', "")
    assert without != dockerfile
    assert not any(req.startswith("markdown") for req in _tools_requirements(without))
    # the default image stays stdlib-only plus the server extras: markdown is in the tools stage only
    assert not any(req.startswith("markdown") for req in _dockerfile_requirements(dockerfile))


def test_the_docker_doc_names_every_tools_package():
    text = (REPO_ROOT / "docs" / "docker-deployment.md").read_text()
    section = text.split("## Optional Tools Image", 1)[1].split("\n## ", 1)[0]
    for name in TOOLS_PACKAGES:
        assert f"`{name}`" in section, name
