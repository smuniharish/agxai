"""The Agent Skills are valid, self-consistent, evaluated, and their scripts and templates pass."""

from __future__ import annotations

import ast
import dataclasses
import inspect
import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path

import pytest
from pydantic import BaseModel
from skills_ref import read_properties, validate

import agxai
import agxai.observability

ROOT = Path(__file__).resolve().parents[2]
SKILLS_ROOT = ROOT / "agxai-skills" / "skills"
SKILLS = sorted(path for path in SKILLS_ROOT.iterdir() if (path / "SKILL.md").is_file())
CORE = SKILLS_ROOT / "agxai"
EXTEND = SKILLS_ROOT / "agxai-extend"
LINK = re.compile(r"\]\(([^)#<>\s]+)(?:#[^)]*)?\)")
STRICT_WARNINGS = [
    "-W",
    "error",
    "-W",
    "ignore:'asyncio.iscoroutinefunction' is deprecated:DeprecationWarning",
]
by_name = pytest.mark.parametrize("skill", SKILLS, ids=lambda path: path.name)


def run(*arguments: str, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - runs this repository's own files
        [sys.executable, *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
        check=False,
        cwd=cwd,
    )


def pytest_run(target: Path, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    # A private basetemp keeps the nested run away from the user-wide pytest temp directory.
    return run(
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        f"--basetemp={tmp_path}",
        f"--rootdir={target}",
        str(target),
        cwd=target,
    )


SIGNATURE = re.compile(r"`(?:async )?([A-Z]\w*|[a-z_]+)\(([^`()]*)\)")


@dataclasses.dataclass(frozen=True)
class Parameter:
    """One parameter of a public contract, normalized for comparison."""

    name: str
    keyword_only: bool
    optional: bool
    default: object = None


_NO_LITERAL = object()


def _documented_parameters(text: str) -> list[Parameter]:
    """Parse ``a, b=1, *, c=None`` into normalized parameters."""
    parameters: list[Parameter] = []
    after_star = False
    for item in filter(None, (part.strip() for part in text.split(","))):
        if item == "*":
            after_star = True
            continue
        name, _, default = (part.strip() for part in item.partition("="))
        name = name.split(":")[0].strip()
        try:
            value = ast.literal_eval(default) if default else None
        except (ValueError, SyntaxError):
            value = _NO_LITERAL
        parameters.append(Parameter(name, after_star, bool(default), value))
    return parameters


def _literal(value: object) -> object:
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, Mapping) and not value:
        return {}
    return _NO_LITERAL


def _actual_parameters(target: object) -> list[Parameter]:
    """The public contract of a callable or a configuration model.

    ``self``/``cls`` and the variadic ``*args, **kwargs`` of ``object.__init__``
    are not inputs; a model's inputs are its fields.
    """
    if isinstance(target, type) and issubclass(target, BaseModel):
        return [
            Parameter(
                name,
                keyword_only=True,
                optional=not field.is_required(),
                default=_literal(field.get_default(call_default_factory=True)),
            )
            for name, field in target.model_fields.items()
        ]
    if isinstance(target, type) and dataclasses.is_dataclass(target):
        result = []
        for field in dataclasses.fields(target):
            if not field.init:
                continue
            if field.default is not dataclasses.MISSING:
                default, optional = _literal(field.default), True
            elif field.default_factory is not dataclasses.MISSING:
                default, optional = _literal(field.default_factory()), True
            else:
                default, optional = None, False
            result.append(Parameter(field.name, field.kw_only is True, optional, default))
        return result
    function = target.__init__ if isinstance(target, type) else target
    assert callable(function)
    result = []
    for item in list(inspect.signature(function).parameters.values())[1:]:
        if item.kind in (item.VAR_POSITIONAL, item.VAR_KEYWORD):
            continue
        optional = item.default is not item.empty
        result.append(
            Parameter(
                item.name,
                item.kind is item.KEYWORD_ONLY,
                optional,
                _literal(item.default) if optional else None,
            )
        )
    return result


def contract_problems(name: str, documented: str, target: object) -> list[str]:
    """Every difference between a documented signature and the real one."""
    expected = {item.name: item for item in _actual_parameters(target)}
    written = {item.name: item for item in _documented_parameters(documented)}
    problems = [f"{name}: undocumented parameter {key!r}" for key in expected.keys() - written]
    problems += [
        f"{name}: documented parameter {key!r} does not exist" for key in written.keys() - expected
    ]
    for key in expected.keys() & written.keys():
        real, doc = expected[key], written[key]
        if real.keyword_only != doc.keyword_only:
            problems.append(f"{name}: {key!r} keyword-only is {real.keyword_only}")
        if real.optional != doc.optional:
            problems.append(f"{name}: {key!r} optional is {real.optional}")
        elif (
            real.optional
            and real.default is not _NO_LITERAL
            and doc.default is not _NO_LITERAL
            and (type(real.default), real.default) != (type(doc.default), doc.default)
        ):
            problems.append(f"{name}: {key!r} defaults to {real.default!r}")
    return problems


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else None]


def _public(name: str) -> object:
    return getattr(agxai, name, None) or getattr(agxai.observability, name)


def test_the_capability_contracts_match_the_code_exactly() -> None:
    text = (CORE / "references" / "API.md").read_text(encoding="utf-8")
    problems, checked = [], set()
    for row in _section(text, "## Capabilities and providers").splitlines():
        if not row.startswith("| `"):
            continue
        owner = _public(row.split("`")[1])
        for name, parameters in SIGNATURE.findall(row):
            problems += contract_problems(name, parameters, getattr(owner, name))
            checked.add(name)
    assert problems == []
    assert {"write", "emit", "evaluate", "attribute", "explain", "delete_run"} <= checked


def _built_in_providers() -> set[str]:
    capabilities = (
        agxai.ProvenanceStore,
        agxai.ObservabilityProvider,
        agxai.PolicyProvider,
        agxai.CapturePolicy,
        agxai.AttributionEngine,
        agxai.ExplanationEngine,
    )
    names = set(agxai.__all__) | set(agxai.observability.__all__)
    found = set()
    for name in names:
        value = _public(name)
        if not isinstance(value, type):
            continue
        if (issubclass(value, capabilities) and not inspect.isabstract(value)) or (
            name.endswith("Config") and name != "XAIConfig"
        ):
            found.add(name)
    return found


def test_every_built_in_provider_and_configuration_is_documented_exactly() -> None:
    text = (CORE / "references" / "API.md").read_text(encoding="utf-8")
    problems, documented = [], set()
    for row in _section(text, "## Built-in providers").splitlines():
        if not row.startswith("| `"):
            continue
        name = row.split("`")[1]
        signatures = dict(SIGNATURE.findall(row))
        assert name in signatures, f"{name} has no signature"
        problems += contract_problems(name, signatures[name], _public(name))
        documented.add(name)
    assert problems == []
    assert _built_in_providers() <= documented, _built_in_providers() - documented


@pytest.mark.parametrize(
    ("documented", "problem"),
    [
        ("*, deduplication_window=4096, client=None", "undocumented parameter 'owns_client'"),
        (
            "*, deduplication_window=4096, client=None, owns_client=False, extra=1",
            "'extra' does not exist",
        ),
        ("*, deduplication_window=4096, client=None, owns_client=True", "defaults to False"),
        ("*, deduplication_window=4096, client=None, owns_client", "optional is True"),
        ("deduplication_window=4096, client=None, owns_client=False", "keyword-only is True"),
    ],
)
def test_a_stale_or_incomplete_signature_fails_validation(documented: str, problem: str) -> None:
    problems = contract_problems(
        "LangfuseObservabilityConfig", documented, agxai.LangfuseObservabilityConfig
    )
    assert any(problem in item for item in problems), problems


def test_the_contract_comparison_normalizes_self_and_object_init() -> None:
    assert contract_problems("DefaultPolicyProvider", "", agxai.DefaultPolicyProvider) == []
    assert contract_problems("emit", "event", agxai.ObservabilityProvider.emit) == []
    assert contract_problems("StoreFilter", "application_id", agxai.StoreFilter) != []


async def test_the_api_reference_describes_shared_immutable_records() -> None:
    from agxai import EvidenceInput, StartRunRequest, XAIRuntime

    text = (CORE / "references" / "API.md").read_text(encoding="utf-8")
    recording = text[text.index("## Recording") : text.index("| Method |")]
    assert "as a copy" not in recording
    assert "no\ndefensive copy" in recording or "no defensive copy" in recording

    runtime = XAIRuntime()
    run = await runtime.start_run(StartRunRequest())
    with runtime.activate_run(run):
        evidence = await runtime.record_evidence(EvidenceInput(evidence_type="rule", summary="ok"))
    assert run.evidence[0] is evidence
    with pytest.raises(Exception):  # noqa: B017, PT011 - Pydantic's frozen-instance error
        evidence.summary = "changed"  # type: ignore[misc]
    assert evidence.model_copy(update={"summary": "changed"}).summary == "changed"
    assert run.evidence[0].summary == "ok"
    await runtime.close()


def test_both_skills_exist_and_skills_cli_discovers_them() -> None:
    assert [path.name for path in SKILLS] == ["agxai", "agxai-extend"]
    config = json.loads((ROOT / "skills.sh.json").read_text(encoding="utf-8"))
    assert [(ROOT / path).resolve() for path in config["paths"]] == [SKILLS_ROOT.resolve()]


@by_name
def test_the_skill_follows_the_agent_skills_specification(skill: Path) -> None:
    properties = read_properties(skill)

    assert validate(skill) == []
    assert properties.name == skill.name
    assert properties.license == "Apache-2.0"
    assert properties.metadata["version"] == agxai.__version__
    assert properties.description.startswith("Use this skill when")
    assert "Do not use it" in properties.description
    assert len((skill / "SKILL.md").read_text(encoding="utf-8").splitlines()) < 500


@by_name
def test_references_are_one_level_deep_linked_and_every_link_resolves(skill: Path) -> None:
    body = (skill / "SKILL.md").read_text(encoding="utf-8")
    references = sorted((skill / "references").iterdir())
    assert all(path.is_file() and path.suffix == ".md" for path in references)
    for path in references:
        assert f"](references/{path.name})" in body, f"SKILL.md never links {path.name}"
    for page in skill.rglob("*.md"):
        for target in LINK.findall(page.read_text(encoding="utf-8")):
            if "://" not in target:
                assert (page.parent / target).is_file(), f"{page.name} links to {target}"


@by_name
def test_every_bundled_script_and_asset_is_mentioned_by_the_skill(skill: Path) -> None:
    body = (skill / "SKILL.md").read_text(encoding="utf-8")
    bundled = [
        path
        for folder in ("scripts", "assets")
        if (skill / folder).is_dir()
        for path in (skill / folder).glob("*.py")
    ]
    assert bundled
    for path in bundled:
        assert f"{path.parent.name}/{path.name}" in body, f"SKILL.md never mentions {path.name}"


@by_name
def test_the_evals_are_well_formed(skill: Path) -> None:
    evals = json.loads((skill / "evals" / "evals.json").read_text(encoding="utf-8"))

    assert evals["skill_name"] == skill.name
    cases = evals["evals"]
    assert len(cases) >= 3
    assert len({case["id"] for case in cases}) == len(cases)
    for case in cases:
        assert case["prompt"].strip()
        assert case["expected_output"].strip()
        assert len(case["assertions"]) >= 3
        for file in case.get("files", []):
            assert (skill / "evals" / file).is_file(), file


@by_name
def test_the_trigger_queries_are_balanced_and_split(skill: Path) -> None:
    data = json.loads((skill / "evals" / "trigger_queries.json").read_text(encoding="utf-8"))
    queries = data["queries"]

    assert data["skill_name"] == skill.name
    assert len(queries) >= 16
    assert len({query["query"] for query in queries}) == len(queries)
    for split in ("train", "validation"):
        labels = [query["should_trigger"] for query in queries if query["split"] == split]
        assert True in labels, f"{split} has no query that should trigger"
        assert False in labels, f"{split} has no near-miss query"
    train = sum(query["split"] == "train" for query in queries)
    assert 0.5 <= train / len(queries) <= 0.7
    positives = sum(query["should_trigger"] for query in queries)
    assert 0.4 <= positives / len(queries) <= 0.6


def test_no_query_triggers_both_skills() -> None:
    def triggers(skill: Path) -> set[str]:
        data = json.loads((skill / "evals" / "trigger_queries.json").read_text(encoding="utf-8"))
        return {query["query"].lower() for query in data["queries"] if query["should_trigger"]}

    core, extend = triggers(CORE), triggers(EXTEND)
    assert not core & extend, "a query must not trigger both skills"


def test_the_setup_check_passes() -> None:
    completed = run(*STRICT_WARNINGS, str(CORE / "scripts" / "verify_setup.py"))

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "FAIL" not in completed.stdout
    assert completed.stdout.rstrip().endswith("All checks passed.")


def test_the_setup_check_reports_json() -> None:
    completed = run(*STRICT_WARNINGS, str(CORE / "scripts" / "verify_setup.py"), "--json")
    report = json.loads(completed.stdout)

    assert completed.returncode == 0, completed.stderr
    assert report["ok"] is True
    assert report["summary"] == "All checks passed."
    assert {check["status"] for check in report["checks"]} <= {"PASS", "INFO"}


def test_the_setup_check_requires_the_package_dependency_ranges() -> None:
    source = (CORE / "scripts" / "verify_setup.py").read_text(encoding="utf-8")
    checked: dict[str, tuple[tuple[int, ...], tuple[int, ...]]] = {}
    for node in ast.parse(source).body:
        if not isinstance(node, ast.Assign):
            continue
        target = node.targets[0]
        if isinstance(target, ast.Name) and target.id in {"REQUIRED", "LANGGRAPH"}:
            checked |= ast.literal_eval(node.value)
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    declared = {}
    for requirement in [*project["dependencies"], *project["optional-dependencies"]["langgraph"]]:
        match = re.fullmatch(r"([\w-]+)>=([\d.]+),<([\d.]+)", requirement)
        assert match, requirement
        name, low, high = match.groups()
        declared[name] = (
            tuple(int(part) for part in low.split(".")),
            tuple(int(part) for part in high.split(".")),
        )

    assert checked == declared


def test_the_disclosure_policy_template_passes(tmp_path: Path) -> None:
    completed = pytest_run(CORE / "assets", tmp_path)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "5 passed" in completed.stdout


def test_the_extension_templates_pass_their_tests(tmp_path: Path) -> None:
    completed = pytest_run(EXTEND / "assets", tmp_path)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    # 10 store-contract promises and 8 instrumentor checks.
    assert "18 passed" in completed.stdout


def test_the_store_check_passes_a_conforming_store() -> None:
    completed = run(
        str(EXTEND / "scripts" / "check_store.py"),
        "store_template:TableProvenanceStore",
        "--path",
        str(EXTEND / "assets"),
        "--json",
    )
    report = json.loads(completed.stdout)

    assert completed.returncode == 0, completed.stderr
    assert report["ok"] is True
    assert len(report["results"]) == 10


def test_the_store_check_names_a_broken_promise(tmp_path: Path) -> None:
    (tmp_path / "leaky.py").write_text(
        "from agxai.storage import InMemoryProvenanceStore\n\n\n"
        "class Leaky(InMemoryProvenanceStore):\n"
        "    async def delete_run(self, context):\n"
        "        await super().delete_run(context)\n"
        "        return 0\n",
        encoding="utf-8",
    )
    completed = run(
        str(EXTEND / "scripts" / "check_store.py"), "leaky:Leaky", "--path", str(tmp_path)
    )

    assert completed.returncode == 1
    assert "FAIL  test_delete_run_removes_only_that_run_and_is_idempotent" in completed.stdout
    assert completed.stdout.rstrip().endswith("1 of 10 promises broken.")


def test_the_store_check_rejects_an_unloadable_factory() -> None:
    completed = run(str(EXTEND / "scripts" / "check_store.py"), "no_such_module:Store")

    assert completed.returncode == 2
    assert "cannot load no_such_module:Store" in completed.stderr
