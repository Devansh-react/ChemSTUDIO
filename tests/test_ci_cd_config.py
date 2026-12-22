"""Local validation for CI/CD workflows, Docker config, and health probes.

These tests validate the repository configuration statically and exercise the
post-deployment health-check runner with injected responses. They do not prove
that GitHub-hosted workflow runs have passed; those runs must be observed in
GitHub Actions.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
PR_WORKFLOW = WORKFLOWS / "pr-validation.yml"
DOCKER_WORKFLOW = WORKFLOWS / "docker-validation.yml"
DEPLOY_WORKFLOW = WORKFLOWS / "deploy.yml"
DOCKERFILE = ROOT / "Dockerfile"
DOCKERIGNORE = ROOT / ".dockerignore"
ENV_DOCS_SCRIPT = ROOT / "scripts" / "validate_env_docs.py"

ACTION_PIN = re.compile(r"^[^@\s]+@(v\d+(?:\.\d+)*|[0-9a-f]{40})$")


def _load(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path} did not parse to a mapping"
    return data


def _triggers(workflow: dict):
    return workflow.get("on", workflow.get(True))


def _steps(job: dict) -> list[dict]:
    return list(job.get("steps", []))


def _job_runs(job: dict) -> str:
    return "\n".join(str(step.get("run", "")) for step in _steps(job))


def _all_runs(workflow: dict) -> str:
    return "\n".join(
        _job_runs(job) for job in workflow.get("jobs", {}).values()
    )


def _all_uses(workflow: dict) -> list[str]:
    uses: list[str] = []
    for job in workflow.get("jobs", {}).values():
        for step in _steps(job):
            if "uses" in step:
                uses.append(str(step["uses"]))
    return uses


def _step_by_name(job: dict, name_part: str) -> dict:
    matches = [
        step
        for step in _steps(job)
        if name_part.lower() in str(step.get("name", "")).lower()
    ]
    assert matches, f"No step matching {name_part!r} in job"
    return matches[0]


# ---------------------------------------------------------------------------
# Workflow YAML, triggers, permissions, and action pinning
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path", [PR_WORKFLOW, DOCKER_WORKFLOW, DEPLOY_WORKFLOW]
)
def test_workflow_yaml_is_valid_and_least_privilege(path: Path):
    workflow = _load(path)
    assert workflow["name"]
    assert workflow["permissions"] == {"contents": "read"}
    assert "write-all" not in path.read_text(encoding="utf-8")
    assert workflow.get("jobs"), "workflow must define jobs"


def test_workflow_triggers_cover_main_and_development_branch():
    pr_trigger = _triggers(_load(PR_WORKFLOW))
    assert set(pr_trigger["pull_request"]["branches"]) >= {"main", "adm"}
    assert "adm" in pr_trigger["push"]["branches"]

    docker_trigger = _triggers(_load(DOCKER_WORKFLOW))
    assert set(docker_trigger["pull_request"]["branches"]) >= {"main", "adm"}
    assert "adm" in docker_trigger["push"]["branches"]

    deploy_trigger = _triggers(_load(DEPLOY_WORKFLOW))
    assert deploy_trigger["push"]["branches"] == ["main"]
    assert "workflow_dispatch" in deploy_trigger
    dispatch = deploy_trigger["workflow_dispatch"]
    env_input = dispatch["inputs"]["environment"]
    assert env_input["type"] == "choice"
    assert set(env_input["options"]) == {"staging", "production"}


def test_third_party_actions_are_pinned_and_safe_triggers_are_absent():
    for path in (PR_WORKFLOW, DOCKER_WORKFLOW, DEPLOY_WORKFLOW):
        workflow = _load(path)
        assert "pull_request_target" not in _triggers(workflow)
        uses = _all_uses(workflow)
        assert uses, f"{path.name} should use pinned actions"
        for action in uses:
            assert ACTION_PIN.match(action), f"Unpinned action: {action}"
            assert not action.endswith("@main")
            assert not action.endswith("@master")


def test_run_scripts_do_not_interpolate_secrets_or_enable_tracing():
    for path in (PR_WORKFLOW, DOCKER_WORKFLOW, DEPLOY_WORKFLOW):
        workflow = _load(path)
        runs = _all_runs(workflow)
        assert "${{ secrets." not in runs
        assert "set -x" not in runs
        assert "printenv" not in runs
    # PR and Docker validation PR workflows must not reference secrets at all.
    for path in (PR_WORKFLOW, DOCKER_WORKFLOW):
        text = path.read_text(encoding="utf-8")
        assert "${{ secrets." not in text
        assert "${{ vars." not in text


# ---------------------------------------------------------------------------
# PR validation jobs
# ---------------------------------------------------------------------------


def test_pr_unit_job_runs_unit_suites_without_database_or_live_models():
    workflow = _load(PR_WORKFLOW)
    job = workflow["jobs"]["unit-tests"]
    assert job["name"] == "Unit Tests"
    assert "services" not in job

    runs = _job_runs(job)
    for test_file in (
        "tests/test_rdkit_tool.py",
        "tests/test_reagent_resolver.py",
        "tests/test_reaction_t5v2_adapter.py",
        "tests/test_predictor_tool.py",
        "tests/test_prediction_pipeline.py",
        "tests/test_pipeline_qa.py",
        "tests/test_llm_fallback.py",
        "tests/test_auth_helpers.py",
        "tests/test_provider_keys.py",
        "tests/test_request_protection.py",
        "tests/test_rate_limit_backends.py",
    ):
        assert test_file in runs
    assert "python -m pytest" in runs

    # Dependency-free job: env points model endpoints at nothing.
    env = workflow.get("env", {})
    assert env["REACTION_T5V2_ENDPOINT"] == ""
    assert env["MODEL_ENDPOINT"] == ""
    assert env["REQUIRE_LLM_API_KEYS"] == "0"
    assert "DATABASE_URL" not in env
    assert "test_api_integration.py" not in runs
    assert "database/test_database.py" not in runs


def test_pr_integration_job_provisions_pgvector_redis_and_isolated_test_db():
    workflow = _load(PR_WORKFLOW)
    job = workflow["jobs"]["integration-tests"]
    assert job["name"] == "Integration Tests"

    services = job["services"]
    postgres = services["postgres"]
    assert postgres["image"] == "pgvector/pgvector:pg15"
    assert "pg_isready" in postgres["options"]
    assert "--health-retries" in postgres["options"]

    redis = services["redis"]
    assert redis["image"].startswith("redis:7")
    assert "redis-cli ping" in redis["options"]

    env = job["env"]
    assert env["TEST_DATABASE_URL"].endswith("/chem_process_studio_test")
    assert env["REDIS_TEST_URL"].startswith("redis://")
    assert env["DATABASE_URL"].endswith("/chem_process_studio_ci")
    assert env["DATABASE_URL"] != env["TEST_DATABASE_URL"]
    assert "secrets." not in json.dumps(job)

    readiness = _job_runs(job)
    assert "CREATE EXTENSION IF NOT EXISTS vector" in readiness
    assert "extversion" in readiness
    assert 'endswith("_test")' in readiness
    assert "redis_client.ping()" in readiness
    assert "alembic upgrade head" in readiness
    assert "alembic check" in readiness

    for test_file in (
        "database/test_database.py",
        "tests/test_api_integration.py",
        "tests/test_model_endpoint_integration.py",
        "tests/test_prediction_pipeline.py",
        "tests/test_retrieval_ingestion.py",
        "tests/test_e2e_scenarios.py",
        "tests/test_auth.py",
        "tests/test_documents_api.py",
        "tests/test_pdf_ingestion_persistence.py",
        "tests/test_document_index_v2.py",
        "tests/test_worker_retention.py",
        "tests/test_redis_integration.py",
    ):
        assert test_file in readiness


def test_pr_health_job_checks_startup_liveness_db_and_mocked_model_health():
    workflow = _load(PR_WORKFLOW)
    job = workflow["jobs"]["api-health-tests"]
    assert job["name"] == "API Health Tests"
    assert job["services"]["postgres"]["image"] == "pgvector/pgvector:pg15"
    assert "pg_isready" in job["services"]["postgres"]["options"]

    env = job["env"]
    assert env["REACTION_T5V2_ENDPOINT"] == ""
    assert env["MODEL_ENDPOINT"] == ""
    assert env["REQUIRE_LLM_API_KEYS"] == "0"
    assert "http://" not in json.dumps(env)
    assert "https://" not in json.dumps(env)
    assert "secrets." not in json.dumps(job)

    runs = _job_runs(job)
    assert "import api.main" in runs
    assert "CREATE EXTENSION IF NOT EXISTS vector" in runs
    for token in (
        "tests/test_api_startup.py",
        "tests/test_reaction_t5v2_config_and_health.py",
        "tests/test_monitoring_health.py",
        "tests/test_model_endpoint_integration.py",
        "test_health_liveness_does_not_check_dependencies",
        "test_health_returns_503_when_database_is_unavailable",
        "test_health_reports_api_database_and_model_separately",
    ):
        assert token in runs


def test_pr_code_quality_job_checks_syntax_imports_dependencies_and_config():
    workflow = _load(PR_WORKFLOW)
    job = workflow["jobs"]["code-quality"]
    assert job["name"] == "Code Quality"
    runs = _job_runs(job)
    assert "compileall" in runs
    assert "import api.main" in runs
    assert "pip check" in runs
    assert "scripts/validate_env_docs.py" in runs
    assert "tests/test_ci_cd_config.py" in runs
    # No lint/format rules are configured in this repository, so CI must not
    # introduce arbitrary failing Ruff/Black checks.
    lowered = runs.lower()
    for tool in ("ruff", "black", "flake8", "isort"):
        assert tool not in lowered


# ---------------------------------------------------------------------------
# Docker validation
# ---------------------------------------------------------------------------


def test_docker_validation_builds_starts_and_checks_image_without_pushing():
    workflow = _load(DOCKER_WORKFLOW)
    job = workflow["jobs"]["docker-build"]
    assert job["name"] == "Backend Docker Build Validation"
    assert job["timeout-minutes"] >= 30

    runs = _job_runs(job)
    assert "docker build" in runs
    assert "--tag" in runs
    assert "pip check" in runs
    assert "import api.main" in runs
    assert "scripts/validate_env_docs.py" in runs
    assert "/health/live" in runs
    assert ".env" in runs
    assert "docker history" in runs
    assert "docker image inspect" in runs
    assert "docker push" not in runs
    assert "--push" not in runs
    assert "push: true" not in json.dumps(job)

    uses = _all_uses(workflow)
    assert not any("login-action" in use for use in uses)
    assert not any("build-push-action" in use for use in uses)

    failure_step = _step_by_name(job, "Capture container logs on failure")
    assert failure_step.get("if") == "failure()"
    upload_step = _step_by_name(job, "Upload container logs")
    assert upload_step.get("if") == "failure()"
    cleanup_step = _step_by_name(job, "Stop validation container")
    assert cleanup_step.get("if") == "always()"
    assert "docker rm -f" in cleanup_step["run"]


def test_dockerfile_and_dockerignore_are_production_safe():
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    assert "FROM python:3.12-slim" in dockerfile
    assert "COPY requirements.txt" in dockerfile
    assert "pip install --no-cache-dir -r requirements.txt" in dockerfile
    assert "--index-url https://download.pytorch.org/whl/cpu torch" in dockerfile
    assert "pip check" in dockerfile
    assert "EXPOSE 8000" in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert "/health/live" in dockerfile
    assert 'CMD ["python", "-m", "api"]' in dockerfile
    assert re.search(r"^USER chemstudio$", dockerfile, re.M)
    assert "COPY . ." not in dockerfile
    for secret_name in (
        "MISTRAL_API_KEY",
        "NEMOTRON_API_KEY",
        "DATABASE_URL",
        "POSTGRES_PASSWORD",
        "REACTION_T5V2_ENDPOINT",
    ):
        assert secret_name not in dockerfile

    ignore_lines = {
        line.strip()
        for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    for required_exclusion in (
        ".env",
        ".env.*",
        ".git",
        ".github",
        ".venv",
        "tests",
        "docs",
        "database/chroma",
        "database/uploads",
        "test-results",
    ):
        assert required_exclusion in ignore_lines
    assert not any(line.startswith("!") for line in ignore_lines)


# ---------------------------------------------------------------------------
# Deployment workflow
# ---------------------------------------------------------------------------


def test_deploy_authorization_validates_main_and_supported_environments():
    workflow = _load(DEPLOY_WORKFLOW)
    assert workflow["concurrency"]["cancel-in-progress"] is False
    authorize = workflow["jobs"]["authorize"]
    assert authorize["name"] == "Authorize Deployment"
    step = _step_by_name(authorize, "Validate target branch")
    assert "refs/heads/main" in step["run"]
    assert "staging|production" in step["run"]
    assert "GITHUB_REF" in step["run"]
    assert "GITHUB_OUTPUT" in step["run"]
    assert authorize["outputs"]["environment"] == "${{ steps.target.outputs.environment }}"

    jobs = workflow["jobs"]
    assert jobs["test"]["needs"] == "authorize"
    assert set(jobs["build-and-push"]["needs"]) == {"authorize", "test"}
    assert set(jobs["deploy"]["needs"]) == {
        "authorize",
        "test",
        "build-and-push",
    }
    assert jobs["build-and-push"]["environment"]["name"] == (
        "${{ needs.authorize.outputs.environment }}"
    )
    assert jobs["deploy"]["environment"]["name"] == (
        "${{ needs.authorize.outputs.environment }}"
    )


def test_deploy_tests_use_throwaway_isolated_services_not_production_secrets():
    workflow = _load(DEPLOY_WORKFLOW)
    job = workflow["jobs"]["test"]
    assert job["services"]["postgres"]["image"] == "pgvector/pgvector:pg15"
    assert "pg_isready" in job["services"]["postgres"]["options"]
    assert job["services"]["redis"]["image"].startswith("redis:7")
    assert job["env"]["TEST_DATABASE_URL"].endswith("/chem_process_studio_test")
    assert job["env"]["DATABASE_URL"].endswith("/chem_process_studio_ci")
    assert "secrets." not in json.dumps(job)

    runs = _job_runs(job)
    assert "CREATE EXTENSION IF NOT EXISTS vector" in runs
    assert "endswith(\"_test\")" in runs
    assert "alembic upgrade head" in runs
    assert "alembic check" in runs
    assert "python -m pytest tests database/test_database.py -q" in runs
    assert "--ignore=tests/test_golden_pdf_e2e.py" in runs
    # Opt-in live model tests never run in deployment test jobs.
    assert "--ignore=tests/live" in runs


def test_deploy_build_pushes_registry_sha_tag_using_secrets_and_vars():
    workflow = _load(DEPLOY_WORKFLOW)
    job = workflow["jobs"]["build-and-push"]

    validation = _step_by_name(job, "Validate registry configuration")
    for name in (
        "REGISTRY_HOST",
        "IMAGE_NAME",
        "REGISTRY_USERNAME",
        "REGISTRY_PASSWORD",
    ):
        assert name in validation["run"]
        assert name in validation["env"]
    assert "${{ vars.REGISTRY_HOST }}" in json.dumps(validation["env"])
    assert "${{ secrets.REGISTRY_PASSWORD }}" in json.dumps(validation["env"])

    login = _step_by_name(job, "Log in to container registry")
    assert login["uses"].startswith("docker/login-action@v")
    assert login["with"]["registry"] == "${{ vars.REGISTRY_HOST }}"
    assert login["with"]["username"] == "${{ secrets.REGISTRY_USERNAME }}"
    assert login["with"]["password"] == "${{ secrets.REGISTRY_PASSWORD }}"

    build = _step_by_name(job, "Build and push SHA-tagged image")
    assert build["uses"].startswith("docker/build-push-action@v")
    assert build["with"]["push"] is True
    assert build["with"]["tags"] == (
        "${{ vars.REGISTRY_HOST }}/${{ vars.IMAGE_NAME }}:${{ github.sha }}"
    )
    assert job["outputs"]["image"] == "${{ steps.export.outputs.image }}"

    text = DEPLOY_WORKFLOW.read_text(encoding="utf-8")
    for hardcoded in (
        "ghcr.io",
        "docker.io",
        "quay.io",
        "registry-1.docker.io",
    ):
        assert hardcoded not in text


def test_deploy_webhook_health_checks_and_failure_propagation():
    workflow = _load(DEPLOY_WORKFLOW)
    job = workflow["jobs"]["deploy"]
    assert job["environment"]["url"] == "${{ vars.DEPLOY_HEALTH_URL }}"
    assert job["env"]["TARGET_ENVIRONMENT"] == (
        "${{ needs.authorize.outputs.environment }}"
    )
    assert job["env"]["IMAGE_REF"] == (
        "${{ needs.build-and-push.outputs.image }}"
    )

    validation = _step_by_name(job, "Validate deployment target configuration")
    assert "DEPLOY_WEBHOOK_URL" in validation["run"]
    assert "DEPLOY_WEBHOOK_TOKEN" in validation["run"]
    assert "DEPLOY_HEALTH_URL" in validation["run"]
    assert "${{ secrets.DEPLOY_WEBHOOK_TOKEN }}" in json.dumps(
        validation["env"]
    )

    webhook = _step_by_name(job, "Trigger configured deployment webhook")
    assert "${{ vars.DEPLOY_WEBHOOK_URL }}" in json.dumps(webhook["env"])
    assert "${{ secrets.DEPLOY_WEBHOOK_TOKEN }}" in json.dumps(
        webhook["env"]
    )
    assert "Authorization" in webhook["run"]
    assert '"image"' in webhook["run"]
    assert '"environment"' in webhook["run"]

    health = _step_by_name(job, "Run post-deployment health checks")
    assert "scripts/post_deploy_healthcheck.py" in health["run"]
    for flag in (
        "--base-url",
        "--attempts 8",
        "--initial-delay 5",
        "--max-delay 30",
        "--backoff-factor 2",
        "--report deploy-health-report.json",
    ):
        assert flag in health["run"]
    assert "continue-on-error" not in health
    assert "|| true" not in health["run"]

    diagnostics = _step_by_name(job, "Capture deployment diagnostics on failure")
    assert diagnostics.get("if") == "failure()"
    for endpoint in ("/health/live", "/health/db", "/health"):
        assert endpoint in diagnostics["run"]
    assert "deploy-health-report.json" in diagnostics["run"]
    assert "DEPLOY_DIAGNOSTICS_URL" in diagnostics["run"]
    assert "${{ secrets.DEPLOY_DIAGNOSTICS_TOKEN }}" in json.dumps(
        diagnostics["env"]
    )

    upload = _step_by_name(job, "Upload deployment health report")
    assert upload.get("if") == "always()"
    assert upload["uses"].startswith("actions/upload-artifact@v")
    assert "deploy-health-report.json" in upload["with"]["path"]
    assert "deploy-diagnostics.log" in upload["with"]["path"]

    success = _step_by_name(job, "Report deployment success")
    assert success.get("if") == "success()"
    failure = _step_by_name(job, "Report deployment failure")
    assert failure.get("if") == "failure()"
    assert "exit 1" in failure["run"]
    assert "docs/CI_CD_SETUP.md" in failure["run"]


# ---------------------------------------------------------------------------
# Environment documentation and post-deploy health check script
# ---------------------------------------------------------------------------


def test_env_example_documents_all_settings_and_runtime_variables():
    result = subprocess.run(
        [sys.executable, str(ENV_DOCS_SCRIPT)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Environment documentation OK" in result.stdout

    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    for required in (
        "ENVIRONMENT=",
        "DATABASE_URL=",
        "MISTRAL_API_KEY=",
        "NEMOTRON_API_KEY=",
        "REQUIRE_LLM_API_KEYS=",
        "REACTION_T5V2_ENDPOINT=",
        "REDIS_URL=",
        "CHEMSTUDIO_HOST=",
        "CHEMSTUDIO_PORT=",
        "CHEMSTUDIO_UPLOAD_DIRECTORY=",
    ):
        assert required in env_example


def test_env_documentation_validator_reports_missing_variables(tmp_path):
    from scripts.validate_env_docs import validate_env_documentation

    settings = tmp_path / "settings.py"
    settings.write_text(
        "class Settings:\n    database_url: str = ''\n    api_key: str = ''\n",
        encoding="utf-8",
    )
    env_example = tmp_path / ".env.example"
    env_example.write_text("DATABASE_URL=example\n", encoding="utf-8")

    missing = validate_env_documentation(settings, env_example)
    assert "API_KEY" in missing
    assert "CHEMSTUDIO_HOST" in missing
    assert "DATABASE_URL" not in missing


def test_opt_in_live_reaction_t5v2_tests_are_gated_and_separate_from_ci():
    workflow_texts = {}
    for path in (PR_WORKFLOW, DOCKER_WORKFLOW, DEPLOY_WORKFLOW):
        text = path.read_text(encoding="utf-8")
        workflow_texts[path.name] = text
        assert "REACTION_T5V2_LIVE_TEST" not in text
        assert "tests/live/test_reaction_t5v2_live.py" not in text

    pr_workflow = _load(PR_WORKFLOW)
    for job_name in ("unit-tests", "integration-tests", "api-health-tests"):
        assert "tests/live" not in _job_runs(pr_workflow["jobs"][job_name])

    deploy_runs = _job_runs(_load(DEPLOY_WORKFLOW)["jobs"]["test"])
    assert "--ignore=tests/live" in deploy_runs

    live_source = (
        ROOT / "tests" / "live" / "test_reaction_t5v2_live.py"
    ).read_text(encoding="utf-8")
    assert "REACTION_T5V2_LIVE_TEST" in live_source
    assert "REACTION_T5V2_ENDPOINT" in live_source
    assert "pytest.mark.skipif" in live_source
    for required in (
        "test_live_reaction_t5v2_health_endpoint",
        "test_live_predict_forward_request_contract",
        "multiple_candidates",
        "test_live_predict_forward_returns_parseable_smiles",
        "test_live_timeout_failure",
        "test_live_connection_failure",
        "Chem.MolFromSmiles",
    ):
        assert required in live_source


def test_workflows_have_no_aws_static_keys_and_docs_require_github_oidc():
    for path in (PR_WORKFLOW, DOCKER_WORKFLOW, DEPLOY_WORKFLOW):
        text = path.read_text(encoding="utf-8")
        for forbidden in (
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
            "aws-access-key-id",
            "aws-secret-access-key",
        ):
            assert forbidden not in text
    docs = (ROOT / "docs" / "CI_CD_SETUP.md").read_text(encoding="utf-8")
    lowered = docs.lower()
    assert "github oidc" in lowered
    assert "instead of long-lived access keys" in lowered
    assert "id-token: write" in docs


def test_liveness_and_readiness_probe_semantics_are_configured_and_documented():
    docs = (ROOT / "docs" / "CI_CD_SETUP.md").read_text(encoding="utf-8")
    assert "**Liveness probe:** `GET /health/live`" in docs
    assert "**Readiness probe:** `GET /health`" in docs
    assert "**Do not swap them:**" in docs
    assert "| Liveness (API process) | `GET /health/live` |" in docs
    assert (
        "| Readiness (application + dependencies) | `GET /health` |" in docs
    )
    assert (
        "| Database/pgvector details (supplementary) | `GET /health/db` |"
        in docs
    )

    deploy_workflow = _load(DEPLOY_WORKFLOW)
    webhook = _step_by_name(
        deploy_workflow["jobs"]["deploy"],
        "Trigger configured deployment webhook",
    )
    assert '"liveness_path": "/health/live"' in webhook["run"]
    assert '"readiness_path": "/health"' in webhook["run"]

    readme = (ROOT / "Readme.MD").read_text(encoding="utf-8")
    assert "`GET /health/live` — API-process liveness probe" in readme
    assert "`GET /health` — application/dependency readiness probe" in readme
    assert "platform liveness probe" in readme
    assert "platform readiness probe" in readme

    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    healthcheck = [
        line
        for line in dockerfile.splitlines()
        if line.strip().startswith("CMD python")
    ]
    assert any("/health/live" in line for line in healthcheck)
    assert not any("/health/db" in line for line in healthcheck)


def test_ci_cd_setup_docs_cover_required_topics():
    docs = (ROOT / "docs" / "CI_CD_SETUP.md").read_text(encoding="utf-8")
    for required in (
        "Required Secrets",
        "Required Variables",
        "Merge protection",
        "Local tests",
        "PR Validation",
        "Docker Validation",
        "Deployment workflow",
        "Post-deployment health checks",
        "Failed deployment handling",
        "Rollback",
        "REGISTRY_HOST",
        "IMAGE_NAME",
        "REGISTRY_USERNAME",
        "REGISTRY_PASSWORD",
        "DEPLOY_WEBHOOK_URL",
        "DEPLOY_WEBHOOK_TOKEN",
        "DEPLOY_HEALTH_URL",
        "staging",
        "production",
        "Unit Tests",
        "Integration Tests",
        "API Health Tests",
        "Code Quality",
        "Backend Docker Build Validation",
        "verified until it has run on GitHub",
        "branch protection",
        "force pushes",
        "exponential backoff",
        "reaction_t5v2",
        "prediction_endpoint",
        "workflow_dispatch",
    ):
        assert required.lower() in docs.lower(), f"docs missing {required!r}"


def _json_response(status: int, payload: dict):
    from scripts.post_deploy_healthcheck import HttpResponse

    return HttpResponse(status, json.dumps(payload).encode("utf-8"))


def _healthy_routes() -> dict:
    return {
        "/health/live": _json_response(
            200, {"status": "ok", "api": "available"}
        ),
        "/health/db": _json_response(
            200, {"available": True, "pgvector_version": "0.8.0"}
        ),
        "/health": _json_response(
            200,
            {
                "status": "ok",
                "api": "available",
                "database": "available",
                "model": {
                    "configured": True,
                    "available": True,
                    "detail": None,
                },
            },
        ),
        "/openapi.json": _json_response(
            200, {"paths": {"/predict": {"post": {}}}}
        ),
    }


def _fake_fetch(routes: dict):
    calls: list[tuple[str, float]] = []

    def fetch(url: str, timeout: float):
        calls.append((url, timeout))
        path = urlsplit(url).path
        if path not in routes:
            return _json_response(404, {"detail": "not found"})
        value = routes[path]
        if isinstance(value, Exception):
            raise value
        if callable(value):
            return value()
        return value

    return fetch, calls


def test_post_deploy_healthcheck_success_on_first_attempt():
    from scripts import post_deploy_healthcheck as hc

    routes = _healthy_routes()
    fetch, calls = _fake_fetch(routes)
    sleeps: list[float] = []

    result = hc.run_health_checks(
        "https://api.example.com/",
        attempts=4,
        http_get=fetch,
        sleep=sleeps.append,
    )

    assert result.ok is True
    assert result.attempts == 1
    assert result.category is None
    assert result.delays == []
    assert sleeps == []
    assert result.base_url == "https://api.example.com"
    paths = {urlsplit(url).path for url, _ in calls}
    assert paths == {"/health/live", "/health/db", "/health", "/openapi.json"}
    checks = result.history[0]["checks"]
    assert set(checks) == {
        "liveness",
        "readiness",
        "database_readiness_details",
        "prediction_endpoint",
    }
    assert all(check["ok"] for check in checks.values())


def test_post_deploy_healthcheck_probes_liveness_then_readiness_before_db_details():
    from scripts import post_deploy_healthcheck as hc

    fetch, calls = _fake_fetch(_healthy_routes())
    result = hc.run_health_checks(
        "https://api.example.com",
        attempts=1,
        http_get=fetch,
        sleep=lambda _: None,
    )
    assert result.ok is True
    assert [urlsplit(url).path for url, _ in calls] == [
        "/health/live",
        "/health",
        "/health/db",
        "/openapi.json",
    ]

    # When /health readiness reports the model unavailable, that classified
    # failure happens before supplementary /health/db details are consulted.
    routes = _healthy_routes()
    routes["/health"] = _json_response(
        503,
        {
            "status": "degraded",
            "api": "available",
            "database": "available",
            "model": {
                "configured": True,
                "available": False,
                "detail": "Prediction model health check failed.",
            },
        },
    )
    routes["/health/db"] = _json_response(503, {"available": False})
    fetch, calls = _fake_fetch(routes)
    result = hc.run_health_checks(
        "https://api.example.com",
        attempts=1,
        http_get=fetch,
        sleep=lambda _: None,
    )
    assert result.ok is False
    assert result.category == hc.CATEGORY_MODEL
    assert [urlsplit(url).path for url, _ in calls] == [
        "/health/live",
        "/health",
    ]


def test_post_deploy_healthcheck_retries_with_bounded_exponential_backoff():
    from scripts import post_deploy_healthcheck as hc

    routes = _healthy_routes()
    # Fail liveness for the first three attempts, then become healthy.
    state = {"liveness_calls": 0}
    original_live = routes["/health/live"]

    def flaky_liveness():
        state["liveness_calls"] += 1
        if state["liveness_calls"] <= 3:
            raise hc.HttpGetError("ConnectionRefusedError: simulated outage")
        return original_live

    routes["/health/live"] = flaky_liveness
    fetch, _ = _fake_fetch(routes)
    sleeps: list[float] = []

    result = hc.run_health_checks(
        "https://api.example.com",
        attempts=5,
        initial_delay=1.0,
        max_delay=4.0,
        backoff_factor=2.0,
        http_get=fetch,
        sleep=sleeps.append,
    )

    assert result.ok is True
    assert result.attempts == 4
    assert result.delays == [1.0, 2.0, 4.0]
    assert sleeps == [1.0, 2.0, 4.0]
    assert len(result.history) == 4

    # Always failing remains bounded and caps the delay; no sleep after the
    # final attempt.
    fetch_fail, _ = _fake_fetch(
        {"/health/live": hc.HttpGetError("simulated outage")}
    )
    sleeps.clear()
    failed = hc.run_health_checks(
        "https://api.example.com",
        attempts=4,
        initial_delay=2.0,
        max_delay=10.0,
        backoff_factor=3.0,
        http_get=fetch_fail,
        sleep=sleeps.append,
    )
    assert failed.ok is False
    assert failed.attempts == 4
    assert failed.max_attempts == 4
    assert failed.category == hc.CATEGORY_APPLICATION
    assert failed.delays == [2.0, 6.0, 10.0]
    assert sleeps == [2.0, 6.0, 10.0]
    assert len(failed.history) == 4


def test_post_deploy_healthcheck_distinguishes_application_database_model_and_endpoint():
    from scripts import post_deploy_healthcheck as hc

    cases = []

    # Application unavailable: liveness transport failure.
    routes = _healthy_routes()
    routes["/health/live"] = hc.HttpGetError("connection refused")
    cases.append((routes, hc.CATEGORY_APPLICATION))

    # Database unavailable: readiness endpoint reports unavailable.
    routes = _healthy_routes()
    routes["/health/db"] = _json_response(503, {"available": False})
    cases.append((routes, hc.CATEGORY_DATABASE))

    # Database unavailable as reported by /health even if /health/db passed.
    routes = _healthy_routes()
    routes["/health"] = _json_response(
        503,
        {
            "status": "degraded",
            "api": "available",
            "database": "unavailable",
            "model": {
                "configured": True,
                "available": True,
                "detail": None,
            },
        },
    )
    cases.append((routes, hc.CATEGORY_DATABASE))

    # ReactionT5v2 unavailable (configured, health check failing).
    routes = _healthy_routes()
    routes["/health"] = _json_response(
        503,
        {
            "status": "degraded",
            "api": "available",
            "database": "available",
            "model": {
                "configured": True,
                "available": False,
                "detail": "Prediction model health check failed.",
            },
        },
    )
    cases.append((routes, hc.CATEGORY_MODEL))

    # ReactionT5v2 not configured is still reported as a model availability
    # issue rather than a generic application or database outage.
    routes = _healthy_routes()
    routes["/health"] = _json_response(
        503,
        {
            "status": "degraded",
            "api": "available",
            "database": "available",
            "model": {
                "configured": False,
                "available": False,
                "detail": "Prediction model endpoint is not configured.",
            },
        },
    )
    cases.append((routes, hc.CATEGORY_MODEL))

    # Prediction route missing from the API surface.
    routes = _healthy_routes()
    routes["/openapi.json"] = _json_response(200, {"paths": {"/health": {}}})
    cases.append((routes, hc.CATEGORY_PREDICTION_ENDPOINT))

    for routes, expected_category in cases:
        fetch, _ = _fake_fetch(routes)
        result = hc.run_health_checks(
            "https://api.example.com",
            attempts=1,
            http_get=fetch,
            sleep=lambda _: None,
        )
        assert result.ok is False
        assert result.category == expected_category
        assert result.attempts == 1
        assert result.delays == []


def test_post_deploy_healthcheck_sanitizes_urls_and_cli_report(tmp_path):
    from scripts import post_deploy_healthcheck as hc

    assert hc.sanitize_url(
        "https://user:secret@api.example.com:8443/base/?token=abc#frag"
    ) == "https://api.example.com:8443/base"
    with pytest.raises(ValueError):
        hc.sanitize_url("ftp://api.example.com")

    failing_fetch, _ = _fake_fetch(
        {"/health/live": hc.HttpGetError("connection refused")}
    )
    report_path = tmp_path / "deploy-health-report.json"
    exit_code = hc.main(
        [
            "--base-url",
            "https://user:secret@api.example.com/?token=abc",
            "--attempts",
            "2",
            "--initial-delay",
            "0",
            "--max-delay",
            "0",
            "--report",
            str(report_path),
        ],
        http_get=failing_fetch,
        sleep=lambda _: None,
    )
    assert exit_code == 1
    report_text = report_path.read_text(encoding="utf-8")
    report = json.loads(report_text)
    assert report["ok"] is False
    assert report["attempts"] == 2
    assert report["category"] == hc.CATEGORY_APPLICATION
    assert report["base_url"] == "https://api.example.com"
    assert "secret" not in report_text
    assert "token=abc" not in report_text

    healthy_fetch, _ = _fake_fetch(_healthy_routes())
    success_report = tmp_path / "deploy-health-success.json"
    assert (
        hc.main(
            [
                "--base-url",
                "https://api.example.com",
                "--attempts",
                "2",
                "--report",
                str(success_report),
            ],
            http_get=healthy_fetch,
            sleep=lambda _: None,
        )
        == 0
    )
    assert json.loads(success_report.read_text(encoding="utf-8"))["ok"] is True


def test_post_deploy_healthcheck_validates_parameters():
    from scripts import post_deploy_healthcheck as hc

    with pytest.raises(ValueError):
        hc.run_health_checks("https://api.example.com", attempts=0)
    with pytest.raises(ValueError):
        hc.run_health_checks("https://api.example.com", timeout=0)
    with pytest.raises(ValueError):
        hc.run_health_checks("https://api.example.com", backoff_factor=0.5)
