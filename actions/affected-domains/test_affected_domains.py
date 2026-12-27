"""The attribution rules, exercised against a real git history in tmp_path.

The fixture repository is a miniature of the layout the product repos are moving
to: an `app/common` tree, two domains with an entrypoint each, a lazy per-domain
router loader, and a by-name registry the static walk cannot follow.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import affected_domains  # noqa: E402


def write(root, relative, text):
    """Create a file under root, parents included."""
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def git(root, *args):
    """Run a git command in the fixture repository."""
    return subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """A git repository holding the two-domain backend layout, committed once."""
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "ci@example.invalid")
    git(root, "config", "user.name", "CI")

    write(root, "backend/pyproject.toml", "[project]\nname = \"fixture\"\n")
    write(root, "backend/Dockerfile", "FROM scratch\n")
    write(root, "backend/uv.lock", "version = 1\n")
    write(root, "backend/README.md", "# fixture\n")

    write(root, "backend/app/__init__.py", "")
    write(root, "backend/app/main.py", "from app.common.composition import wiring\n")

    write(root, "backend/app/common/__init__.py", "")
    write(root, "backend/app/common/settings.py", "VALUE = 1\n")
    write(root, "backend/app/common/logging.py", "MESSAGE = 'hello'\n")
    write(root, "backend/app/common/orphan.py", "UNUSED = True\n")
    write(root, "backend/app/common/data.json", "{}\n")

    write(root, "backend/app/common/composition/__init__.py", "")
    write(
        root,
        "backend/app/common/composition/wiring.py",
        "from app.common import settings\n"
        "\n"
        "\n"
        "def alpha_routers():\n"
        "    from app.domains.alpha import router\n"
        "\n"
        "    return router\n"
        "\n"
        "\n"
        "def beta_routers():\n"
        "    from app.domains.beta import router\n"
        "\n"
        "    return router\n",
    )

    write(root, "backend/app/common/db/__init__.py", "")
    write(
        root,
        "backend/app/common/db/registry.py",
        "import importlib\n"
        "\n"
        "\n"
        "def build(name):\n"
        "    return importlib.import_module(f'app.common.db.{name}')\n",
    )
    write(root, "backend/app/common/db/users.py", "USERS = 1\n")
    write(root, "backend/app/common/db/parts.py", "PARTS = 2\n")

    write(root, "backend/app/domains/__init__.py", "")
    write(root, "backend/app/domains/alpha/__init__.py", "")
    write(
        root,
        "backend/app/domains/alpha/entrypoint.py",
        "from app.common import logging\n"
        "from app.common.composition import wiring\n"
        "from app.domains.alpha import router\n",
    )
    write(root, "backend/app/domains/alpha/router.py", "ROUTES = []\n")
    write(root, "backend/app/domains/alpha/service.py", "def serve():\n    return 1\n")
    write(root, "backend/app/domains/alpha/helpers.py", "HELPER = True\n")
    write(root, "backend/app/domains/alpha/late.py", "LATE = True\n")

    write(root, "backend/app/domains/beta/__init__.py", "")
    write(
        root,
        "backend/app/domains/beta/entrypoint.py",
        "from app.common.composition import wiring\n"
        "from app.domains.alpha import service\n"
        "from app.domains.beta import loader\n"
        "from app.domains.beta import router\n",
    )
    write(root, "backend/app/domains/beta/router.py", "ROUTES = []\n")
    write(
        root,
        "backend/app/domains/beta/loader.py",
        "def load():\n    from app.domains.alpha import late\n\n    return late\n",
    )

    write(root, "backend/tests/test_top.py", "def test_top():\n    assert True\n")
    write(root, "backend/tests/common/test_common.py", "def test_common():\n    assert True\n")
    write(
        root,
        "backend/tests/domains/alpha/test_alpha.py",
        "def test_alpha():\n    assert True\n",
    )
    write(
        root,
        "backend/tests/domains/beta/test_beta.py",
        "def test_beta():\n    assert True\n",
    )
    write(root, "backend/e2e/test_edge.py", "def test_edge():\n    assert True\n")
    write(root, "backend/scripts/seed.py", "SEED = 1\n")
    write(root, "backend/docs/design.md", "# design\n")
    write(root, "terraform/main.tf", "# empty\n")
    write(root, "frontend/index.html", "<p></p>\n")
    write(root, ".github/workflows/deploy.yml", "name: deploy\n")

    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    return root


def commit(root, changes, message="change"):
    """Apply a mapping of relative path to text, commit, and return base and head."""
    base = git(root, "rev-parse", "HEAD")
    for relative, text in changes.items():
        write(root, relative, text)
    git(root, "add", "-A")
    git(root, "commit", "-qm", message)
    return base, git(root, "rev-parse", "HEAD")


def run(root, base, head, **kwargs):
    """Invoke the action's script and return its outputs as a mapping."""
    output = root / "outputs.txt"
    output.write_text("", encoding="utf-8")
    argv = [
        "--repo-root",
        str(root),
        "--working-directory",
        kwargs.get("working_directory", "backend"),
        "--base",
        base,
        "--head",
        head,
        "--mode",
        kwargs.get("mode", "ci"),
        "--unattributed",
        kwargs.get("unattributed", "all"),
        "--extra-full-paths",
        kwargs.get("extra_full_paths", ""),
    ]
    summary = root / "summary.md"
    env = {"GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary)}
    if "event" in kwargs:
        event_name, payload = kwargs["event"]
        event_path = root.parent / "event.json"
        event_path.write_text(json.dumps(payload), encoding="utf-8")
        argv += ["--base-from-event", kwargs.get("base_from_event", "true")]
        env["GITHUB_EVENT_NAME"] = event_name
        env["GITHUB_EVENT_PATH"] = str(event_path)
    previous = {}
    for key, value in env.items():
        previous[key] = os.environ.get(key)
        os.environ[key] = value
    try:
        affected_domains.main(argv)
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    values = {}
    for line in output.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        values[key] = value
    values["_summary"] = summary.read_text(encoding="utf-8")
    return values


def test_a_domain_change_affects_only_that_domain(repo):
    """The narrowest case, and the whole point of the action."""
    base, head = commit(repo, {"backend/app/domains/alpha/router.py": "ROUTES = [1]\n"})
    result = run(repo, base, head, mode="deploy")
    assert json.loads(result["domains"]) == ["alpha"]
    assert result["all"] == "false"
    assert result["any"] == "true"


def test_a_domain_module_another_domain_imports_is_attributed_to_both(repo):
    """Beta's entrypoint imports alpha's service, so a fix there has to deploy both."""
    base, head = commit(
        repo, {"backend/app/domains/alpha/service.py": "def serve():\n    return 2\n"}
    )
    result = run(repo, base, head, mode="deploy")
    assert json.loads(result["domains"]) == ["alpha", "beta"]
    assert result["all"] == "true"


def test_a_domain_module_nobody_imports_stays_with_its_own_domain(repo):
    """An unimported helper is alpha's alone, so a fan-out here would be noise."""
    base, head = commit(repo, {"backend/app/domains/alpha/helpers.py": "HELPER = False\n"})
    result = run(repo, base, head, mode="deploy")
    assert json.loads(result["domains"]) == ["alpha"]
    assert result["all"] == "false"


def test_a_lazily_imported_cross_domain_module_follows_the_lazy_rules(repo):
    """Beta reaches alpha's `late` through a function body import inside its own tree."""
    base, head = commit(repo, {"backend/app/domains/alpha/late.py": "LATE = False\n"})
    result = run(repo, base, head, mode="deploy")
    assert json.loads(result["domains"]) == ["alpha", "beta"]


def test_a_domain_module_a_router_loader_reaches_stays_with_its_own_domain(repo):
    """A lazy `app.domains.<name>` import from shared wiring is still that domain's alone."""
    write(
        repo,
        "backend/app/domains/alpha/router.py",
        "from app.domains.alpha import helpers\n\nROUTES = []\n",
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "router")

    base, head = commit(repo, {"backend/app/domains/alpha/helpers.py": "HELPER = 1\n"})
    result = run(repo, base, head, mode="deploy")
    assert json.loads(result["domains"]) == ["alpha"]


def test_a_common_file_reaches_only_the_domains_that_import_it(repo):
    """`logging` is imported by alpha's entrypoint alone, so beta is untouched."""
    base, head = commit(repo, {"backend/app/common/logging.py": "MESSAGE = 'bye'\n"})
    result = run(repo, base, head, mode="deploy")
    assert json.loads(result["domains"]) == ["alpha"]


def test_a_common_file_every_domain_imports_affects_all(repo):
    """`settings` is reached through the shared wiring module, so both domains rebuild."""
    base, head = commit(repo, {"backend/app/common/settings.py": "VALUE = 2\n"})
    result = run(repo, base, head, mode="deploy")
    assert json.loads(result["domains"]) == ["alpha", "beta"]
    assert result["all"] == "true"


def test_the_lazy_router_loader_is_attributed_to_its_own_domain(repo):
    """Beta's router is loaded lazily from shared wiring, so it stays beta's alone."""
    base, head = commit(repo, {"backend/app/domains/beta/router.py": "ROUTES = [2]\n"})
    result = run(repo, base, head, mode="deploy")
    assert json.loads(result["domains"]) == ["beta"]


def test_a_runtime_file_forces_every_domain(repo):
    """The Dockerfile rebuilds every image, so nothing narrower is honest."""
    base, head = commit(repo, {"backend/Dockerfile": "FROM scratch\nRUN true\n"})
    result = run(repo, base, head, mode="deploy")
    assert json.loads(result["domains"]) == ["alpha", "beta"]
    assert result["all"] == "true"


def test_a_readme_in_the_working_directory_is_not_a_runtime_file(repo):
    """A README next to the Dockerfile ships in the image but changes no behaviour."""
    base, head = commit(repo, {"backend/README.md": "# fixture two\n"})
    result = run(repo, base, head, mode="deploy")
    assert json.loads(result["domains"]) == []
    assert result["all"] == "false"
    assert result["any"] == "false"


def test_a_non_python_common_file_forces_every_domain(repo):
    """The walk cannot follow a data file, so every domain has to be assumed."""
    base, head = commit(repo, {"backend/app/common/data.json": '{"a": 1}\n'})
    result = run(repo, base, head, mode="deploy")
    assert result["all"] == "true"


def test_an_unreached_app_file_follows_the_unattributed_policy(repo):
    """`orphan.py` is in no closure, so the policy decides."""
    base, head = commit(repo, {"backend/app/common/orphan.py": "UNUSED = False\n"})
    assert run(repo, base, head, mode="deploy")["all"] == "true"

    base, head = commit(repo, {"backend/app/common/orphan.py": "UNUSED = None\n"})
    narrow = run(repo, base, head, mode="deploy", unattributed="none")
    assert json.loads(narrow["domains"]) == []


def test_the_composed_app_is_unattributed(repo):
    """`app/main.py` sits outside common and domains, so it takes the policy."""
    base, head = commit(repo, {"backend/app/main.py": "# composed\n"})
    assert run(repo, base, head, mode="deploy")["all"] == "true"
    base, head = commit(repo, {"backend/app/main.py": "# composed again\n"})
    assert json.loads(run(repo, base, head, mode="deploy", unattributed="none")["domains"]) == []


def test_a_domain_test_change_is_ci_only(repo):
    """CI runs that domain's shard; a deploy has nothing to ship."""
    base, head = commit(
        repo, {"backend/tests/domains/alpha/test_alpha.py": "def test_alpha():\n    assert 1\n"}
    )
    ci = run(repo, base, head, mode="ci")
    assert json.loads(ci["domains"]) == ["alpha"]
    assert ci["shared"] == "false"

    deploy = run(repo, base, head, mode="deploy")
    assert json.loads(deploy["domains"]) == []
    assert deploy["shared"] == "false"


def test_a_cross_cutting_test_change_runs_the_shared_shard_only(repo):
    """Tests at the top of the tree are the shared shard's, not any domain's."""
    base, head = commit(repo, {"backend/tests/test_top.py": "def test_top():\n    assert 1\n"})
    ci = run(repo, base, head, mode="ci")
    assert json.loads(ci["domains"]) == []
    assert ci["shared"] == "true"
    assert run(repo, base, head, mode="deploy")["shared"] == "false"


def setup_tests(repo: Path, files: dict[str, str]) -> None:
    """Commit test tree files the next change builds on, so they are not in its diff.

    Args:
        repo: The fixture repository.
        files: Relative path to text for every file to commit.
    """
    commit(repo, files, message="test setup")


def test_the_root_conftest_runs_every_domain_shard(repo: Path) -> None:
    """Every shard loads the root conftest, so a change to it alone runs them all."""
    base, head = commit(repo, {"backend/tests/conftest.py": "import pytest\n"})
    ci = run(repo, base, head, mode="ci")
    assert json.loads(ci["domains"]) == ["alpha", "beta"]
    assert ci["all"] == "true"
    assert ci["shared"] == "true"
    assert "test-conftest" in ci["_summary"]


def test_a_test_only_change_still_deploys_nothing(repo: Path) -> None:
    """The root conftest never ships, so a deploy ignores it."""
    base, head = commit(repo, {"backend/tests/conftest.py": "import pytest\n"})
    deploy = run(repo, base, head, mode="deploy")
    assert json.loads(deploy["domains"]) == []
    assert deploy["all"] == "false"
    assert deploy["shared"] == "false"


def test_the_domains_conftest_runs_every_domain_shard(repo: Path) -> None:
    """A conftest at `tests/domains/` sits above every shard, so it runs them all."""
    base, head = commit(repo, {"backend/tests/domains/conftest.py": "import pytest\n"})
    ci = run(repo, base, head, mode="ci")
    assert json.loads(ci["domains"]) == ["alpha", "beta"]
    assert ci["all"] == "true"


def test_a_domain_test_change_stays_scoped_beside_a_root_conftest(repo: Path) -> None:
    """A shared conftest in the tree does not widen a change inside one domain."""
    setup_tests(
        repo,
        {
            "backend/tests/conftest.py": "from tests.common import factories\n",
            "backend/tests/common/factories.py": "def make():\n    return 1\n",
            "backend/tests/domains/alpha/conftest.py": "import pytest\n",
        },
    )
    base, head = commit(
        repo,
        {
            "backend/tests/domains/alpha/conftest.py": "import pytest\n\nVALUE = 1\n",
            "backend/tests/domains/alpha/test_alpha.py": "def test_alpha():\n    assert 2\n",
        },
    )
    ci = run(repo, base, head, mode="ci")
    assert json.loads(ci["domains"]) == ["alpha"]
    assert ci["all"] == "false"
    assert ci["shared"] == "false"


def test_a_support_module_one_domain_imports_runs_only_that_shard(repo: Path) -> None:
    """The test import graph narrows a helper to the shards that import it."""
    setup_tests(
        repo,
        {
            "backend/tests/common/factories.py": "def make():\n    return 1\n",
            "backend/tests/domains/alpha/test_alpha.py": (
                "from tests.common.factories import make\n"
                "\n"
                "\n"
                "def test_alpha():\n"
                "    assert make()\n"
            ),
        },
    )
    base, head = commit(
        repo, {"backend/tests/common/factories.py": "def make():\n    return 2\n"}
    )
    ci = run(repo, base, head, mode="ci")
    assert json.loads(ci["domains"]) == ["alpha"]
    assert ci["shared"] == "true"
    assert "test-support" in ci["_summary"]
    assert json.loads(run(repo, base, head, mode="deploy")["domains"]) == []


def test_a_support_module_the_root_conftest_imports_runs_every_shard(repo: Path) -> None:
    """A helper the root conftest imports is loaded by every shard."""
    setup_tests(
        repo,
        {
            "backend/tests/conftest.py": "from tests.common.factories import make\n",
            "backend/tests/common/__init__.py": "",
            "backend/tests/common/factories.py": "def make():\n    return 1\n",
        },
    )
    base, head = commit(
        repo, {"backend/tests/common/factories.py": "def make():\n    return 2\n"}
    )
    ci = run(repo, base, head, mode="ci")
    assert json.loads(ci["domains"]) == ["alpha", "beta"]
    assert ci["all"] == "true"


def test_a_pytest_plugin_the_root_conftest_lists_runs_every_shard(repo: Path) -> None:
    """A `pytest_plugins` entry is followed like an import."""
    setup_tests(
        repo,
        {
            "backend/tests/conftest.py": 'pytest_plugins = ["tests.common.fixtures"]\n',
            "backend/tests/common/fixtures.py": "import pytest\n",
        },
    )
    base, head = commit(
        repo, {"backend/tests/common/fixtures.py": "import pytest\n\nVALUE = 1\n"}
    )
    ci = run(repo, base, head, mode="ci")
    assert json.loads(ci["domains"]) == ["alpha", "beta"]


def test_a_helper_beside_the_domain_test_trees_follows_its_importers(repo: Path) -> None:
    """A module directly under `tests/domains/` belongs to the shards importing it."""
    setup_tests(
        repo,
        {
            "backend/tests/domains/helpers.py": "def headers():\n    return {}\n",
            "backend/tests/domains/beta/test_beta.py": (
                "def test_beta():\n"
                "    from tests.domains.helpers import headers\n"
                "\n"
                "    assert headers() == {}\n"
            ),
        },
    )
    base, head = commit(
        repo, {"backend/tests/domains/helpers.py": "def headers():\n    return dict()\n"}
    )
    ci = run(repo, base, head, mode="ci")
    assert json.loads(ci["domains"]) == ["beta"]
    assert ci["shared"] == "true"


def test_a_domain_test_module_another_shard_imports_runs_both(repo: Path) -> None:
    """A per-domain conftest imported across domains runs the importer's shard too."""
    setup_tests(
        repo,
        {
            "backend/tests/domains/alpha/conftest.py": "TOKEN = 'a'\n",
            "backend/tests/domains/beta/test_beta.py": (
                "from tests.domains.alpha.conftest import TOKEN\n"
                "\n"
                "\n"
                "def test_beta():\n"
                "    assert TOKEN\n"
            ),
        },
    )
    base, head = commit(repo, {"backend/tests/domains/alpha/conftest.py": "TOKEN = 'b'\n"})
    ci = run(repo, base, head, mode="ci")
    assert json.loads(ci["domains"]) == ["alpha", "beta"]
    assert "test-domain-imported" in ci["_summary"]


def test_a_test_data_file_outside_a_domain_runs_every_shard(repo: Path) -> None:
    """The walk cannot follow a data file, so any shard may read it."""
    base, head = commit(repo, {"backend/tests/common/snapshot.json": "{}\n"})
    ci = run(repo, base, head, mode="ci")
    assert json.loads(ci["domains"]) == ["alpha", "beta"]
    assert ci["all"] == "true"
    assert json.loads(run(repo, base, head, mode="deploy")["domains"]) == []


def test_a_readme_in_the_test_tree_runs_the_shared_shard_only(repo: Path) -> None:
    """Documentation under `tests/` is no test data."""
    base, head = commit(repo, {"backend/tests/README.md": "# tests\n"})
    ci = run(repo, base, head, mode="ci")
    assert json.loads(ci["domains"]) == []
    assert ci["shared"] == "true"


@pytest.mark.parametrize(
    "path", ["backend/e2e/test_edge.py", "backend/scripts/seed.py", "backend/docs/design.md"]
)
def test_the_support_trees_run_the_shared_shard_only(repo, path):
    """e2e, scripts and docs never ship, and never pick a domain."""
    base, head = commit(repo, {path: "# touched\n"})
    ci = run(repo, base, head, mode="ci")
    assert json.loads(ci["domains"]) == []
    assert ci["shared"] == "true"
    assert json.loads(run(repo, base, head, mode="deploy")["domains"]) == []


def test_a_code_change_also_runs_the_shared_shard(repo):
    """Cross-cutting tests cover the code, so a code change cannot skip them."""
    base, head = commit(repo, {"backend/app/domains/alpha/router.py": "ROUTES = [3]\n"})
    assert run(repo, base, head, mode="ci")["shared"] == "true"


def test_paths_outside_the_working_directory_are_ignored(repo):
    """A frontend edit is no business of the backend matrix."""
    base, head = commit(repo, {"frontend/index.html": "<p>hi</p>\n"})
    result = run(repo, base, head, mode="ci")
    assert json.loads(result["domains"]) == []
    assert result["shared"] == "false"


def test_extra_full_paths_force_every_domain(repo):
    """Terraform and the deploy workflow can move every function, so they force all."""
    base, head = commit(repo, {"terraform/main.tf": "# changed\n"})
    result = run(repo, base, head, mode="deploy", extra_full_paths="terraform/**\n")
    assert json.loads(result["domains"]) == ["alpha", "beta"]
    assert result["all"] == "true"

    base, head = commit(repo, {".github/workflows/deploy.yml": "name: deploy!\n"})
    forced = run(
        repo, base, head, mode="deploy", extra_full_paths=".github/workflows/deploy.yml\n"
    )
    assert forced["all"] == "true"


def test_an_unknown_base_yields_every_domain(repo):
    """An empty base means the diff cannot be trusted, so nothing is skipped."""
    head = git(repo, "rev-parse", "HEAD")
    result = run(repo, "", head, mode="deploy")
    assert json.loads(result["domains"]) == ["alpha", "beta"]
    assert result["all"] == "true"
    assert "unknown" in result["reason"] or "empty" in result["reason"]


def test_an_unresolvable_base_yields_every_domain(repo):
    """A sha that no fetch can find is unknown, not an empty diff."""
    head = git(repo, "rev-parse", "HEAD")
    result = run(repo, "0" * 40, head, mode="ci")
    assert result["all"] == "true"
    assert result["shared"] == "true"


def test_a_base_that_is_not_an_ancestor_yields_every_domain(repo):
    """A force push leaves a base off the branch, and a plain diff would under-report."""
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "-b", "side")
    write(repo, "backend/app/common/settings.py", "VALUE = 99\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "side")
    side = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    write(repo, "backend/app/domains/alpha/router.py", "ROUTES = [9]\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "main")
    head = git(repo, "rev-parse", "HEAD")

    assert base
    result = run(repo, side, head, mode="deploy")
    assert result["all"] == "true"
    assert "ancestor" in result["reason"]


def test_an_empty_diff_affects_nothing(repo):
    """Base equal to head is a known diff of zero files, not an unknown one."""
    head = git(repo, "rev-parse", "HEAD")
    result = run(repo, head, head, mode="ci")
    assert json.loads(result["domains"]) == []
    assert result["all"] == "false"
    assert result["any"] == "false"
    assert result["shared"] == "false"


def test_loaded_by_name_maps_globs_to_the_registry_importers(repo):
    """A module reached only through importlib belongs to whoever reaches the registry."""
    write(
        repo,
        "backend/pyproject.toml",
        "[project]\nname = \"fixture\"\n"
        "\n"
        "[tool.webbpulse.reachability]\n"
        "anchor = \"app.common.db.registry\"\n"
        "loaded-by-name = [\"app.common.db.*\"]\n",
    )
    write(
        repo,
        "backend/app/domains/alpha/entrypoint.py",
        "from app.common import logging\n"
        "from app.common.composition import wiring\n"
        "from app.common.db import registry\n"
        "from app.domains.alpha import router\n",
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "registry")

    base, head = commit(repo, {"backend/app/common/db/parts.py": "PARTS = 3\n"})
    result = run(repo, base, head, mode="deploy")
    assert json.loads(result["domains"]) == ["alpha"]


def test_loaded_by_name_without_an_anchor_falls_back_to_every_domain(repo):
    """With no anchor the globs cannot be narrowed, so the safe reading is all."""
    write(
        repo,
        "backend/pyproject.toml",
        "[project]\nname = \"fixture\"\n"
        "\n"
        "[tool.webbpulse.reachability]\n"
        "loaded-by-name = [\"app.common.db.*\"]\n",
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "registry")

    base, head = commit(repo, {"backend/app/common/db/users.py": "USERS = 9\n"})
    assert run(repo, base, head, mode="deploy")["all"] == "true"


def test_a_by_name_module_is_not_left_unattributed(repo):
    """Without the table the registry's modules are unreached, so the policy applies."""
    base, head = commit(repo, {"backend/app/common/db/users.py": "USERS = 4\n"})
    assert run(repo, base, head, mode="deploy", unattributed="none")["domains"] == "[]"
    base, head = commit(repo, {"backend/app/common/db/users.py": "USERS = 5\n"})
    assert run(repo, base, head, mode="deploy", unattributed="all")["all"] == "true"


def test_the_step_summary_holds_a_path_to_domains_table(repo):
    """The summary is the record of why a domain was or was not built."""
    base, head = commit(
        repo,
        {
            "backend/app/common/logging.py": "MESSAGE = 'x'\n",
            "backend/app/domains/beta/router.py": "ROUTES = [4]\n",
        },
    )
    summary = run(repo, base, head, mode="ci")["_summary"]
    assert "## Affected domains" in summary
    assert "| Changed path | Domains |" in summary
    assert "backend/app/common/logging.py" in summary
    assert "backend/app/domains/beta/router.py" in summary


def test_a_domain_needs_an_entrypoint_to_be_discovered(repo):
    """A directory under domains without an entrypoint is not a deployable domain."""
    write(repo, "backend/app/domains/gamma/__init__.py", "")
    write(repo, "backend/app/domains/gamma/router.py", "ROUTES = []\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "gamma")

    base, head = commit(repo, {"backend/app/domains/gamma/router.py": "ROUTES = [5]\n"})
    result = run(repo, base, head, mode="deploy")
    assert json.loads(result["domains"]) == []
    assert "gamma" not in result["domains"]


def test_a_type_checking_import_does_not_pull_in_a_domain(repo):
    """A TYPE_CHECKING block never runs, so it cannot widen a closure."""
    write(
        repo,
        "backend/app/common/logging.py",
        "from typing import TYPE_CHECKING\n"
        "\n"
        "if TYPE_CHECKING:\n"
        "    from app.common import orphan\n"
        "\n"
        "MESSAGE = 'hello'\n",
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "typing")

    base, head = commit(repo, {"backend/app/common/orphan.py": "UNUSED = 1\n"})
    result = run(repo, base, head, mode="deploy", unattributed="none")
    assert json.loads(result["domains"]) == []


def write_event(tmp_path, payload):
    """Write an event payload and return its path."""
    path = tmp_path / "payload.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


@pytest.mark.parametrize(
    ("event_name", "payload", "expected"),
    [
        ("pull_request", {"pull_request": {"base": {"sha": "a" * 40}}}, "a" * 40),
        ("pull_request_target", {"pull_request": {"base": {"sha": "b" * 40}}}, "b" * 40),
        ("merge_group", {"merge_group": {"base_sha": "c" * 40, "head_sha": "d" * 40}}, "c" * 40),
        ("push", {"before": "e" * 40, "after": "f" * 40}, "e" * 40),
        ("push", {"before": "0" * 40}, ""),
        ("push", {}, ""),
        ("pull_request", {"pull_request": None}, ""),
        ("merge_group", {"merge_group": "nonsense"}, ""),
        ("workflow_dispatch", {"before": "e" * 40}, ""),
    ],
)
def test_event_base_reads_each_event(tmp_path, event_name, payload, expected):
    """Each event names its base in a different place, and the zero sha is unknown."""
    assert affected_domains.event_base(event_name, write_event(tmp_path, payload)) == expected


def test_event_base_without_a_readable_payload_is_unknown(tmp_path):
    """A missing or malformed payload falls back to unknown rather than failing."""
    assert affected_domains.event_base("push", "") == ""
    assert affected_domains.event_base("push", str(tmp_path / "missing.json")) == ""
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert affected_domains.event_base("push", str(broken)) == ""
    assert affected_domains.event_base("push", write_event(tmp_path, ["list"])) == ""


def test_a_push_event_base_narrows_the_diff(repo):
    """With base-from-event, an empty base resolves to the push's before sha."""
    base, head = commit(repo, {"backend/app/domains/alpha/router.py": "ROUTES = [5]\n"})
    result = run(repo, "", head, mode="deploy", event=("push", {"before": base}))
    assert json.loads(result["domains"]) == ["alpha"]
    assert result["base"] == base


def test_a_workflow_only_push_with_the_event_base_off_runs_every_domain_and_shard(repo):
    """A push that changes only a workflow still tests everything when the base is off.

    python-ci passes base-from-event false on push, so a staging commit whose backend
    tests were all skipped can never carry a green all-checks-passed.
    """
    base, head = commit(repo, {".github/workflows/ci.yml": "on: push\n"})
    narrowed = run(repo, "", head, event=("push", {"before": base}))
    assert json.loads(narrowed["domains"]) == []
    full = run(repo, "", head, event=("push", {"before": base}), base_from_event="false")
    assert full["all"] == "true"
    assert full["shared"] == "true"
    assert json.loads(full["domains"]) == ["alpha", "beta"]
    assert full["base"] == ""


def test_a_merge_group_event_base_narrows_the_diff(repo):
    """A merge group names its base as base_sha."""
    base, head = commit(repo, {"backend/app/domains/beta/router.py": "ROUTES = [6]\n"})
    result = run(repo, "", head, mode="deploy", event=("merge_group", {"merge_group": {"base_sha": base}}))
    assert json.loads(result["domains"]) == ["beta"]
    assert result["base"] == base


def test_a_first_push_stays_unknown(repo):
    """The zero sha of a branch's first push yields every domain."""
    head = git(repo, "rev-parse", "HEAD")
    result = run(repo, "", head, mode="deploy", event=("push", {"before": "0" * 40}))
    assert result["all"] == "true"
    assert result["base"] == ""


def test_an_explicit_base_wins_over_the_event(repo):
    """A caller's base is used as given, whatever the event says."""
    base, head = commit(repo, {"backend/app/domains/alpha/router.py": "ROUTES = [7]\n"})
    result = run(repo, base, head, mode="deploy", event=("push", {"before": "0" * 40}))
    assert json.loads(result["domains"]) == ["alpha"]
    assert result["base"] == base


def test_the_event_is_ignored_unless_asked(repo):
    """The default keeps an empty base unknown, as before the input existed."""
    base, head = commit(repo, {"backend/app/domains/alpha/router.py": "ROUTES = [8]\n"})
    result = run(repo, "", head, mode="deploy", event=("push", {"before": base}), base_from_event="false")
    assert result["all"] == "true"
    assert result["base"] == ""
