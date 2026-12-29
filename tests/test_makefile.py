"""The Makefile's recipes: `run` read with `make -n`, the gcloud ones run against stubs."""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(shutil.which("make") is None, reason="needs make")


def _run_recipe(*args: str, port_env: str | None = None) -> str:
    # Drop what a parent `make test` passes down, so only these args count.
    env = {
        k: v for k, v in os.environ.items() if k not in {"PORT", "MAKEFLAGS", "MFLAGS", "MAKELEVEL"}
    }
    if port_env is not None:
        env["PORT"] = port_env
    result = subprocess.run(
        ["make", "-n", "run", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=True,
    )
    return result.stdout


def test_run_serves_on_8000_by_default() -> None:
    assert '--port "8000"' in _run_recipe()


def test_run_is_reachable_only_from_this_machine_unless_asked() -> None:
    """Its passcode is public, and after a restore the log is the real one."""
    assert '--host "127.0.0.1"' in _run_recipe()
    assert '--host "0.0.0.0"' in _run_recipe("BIND=0.0.0.0")


def test_run_serves_on_the_port_given() -> None:
    assert '--port "8123"' in _run_recipe("PORT=8123")


def test_run_serves_on_a_port_from_the_environment() -> None:
    assert '--port "8124"' in _run_recipe(port_env="8124")


def test_an_empty_port_falls_back_to_8000() -> None:
    assert '--port "8000"' in _run_recipe("PORT=")
    assert '--port "8000"' in _run_recipe(port_env="")


# --- the gcloud targets ------------------------------------------------------

IMAGE = "europe-west1-docker.pkg.dev/stub-platform/ghcr/jay-withers/health/health"

OUTPUTS = {
    "project_id": "stub-project",
    "region": "europe-west1",
    "image_repository": IMAGE,
    "service_name": "health",
    "job_insight_name": "health-insight",
    "job_garmin_name": "health-garmin",
    "job_backup_name": "health-backup",
    "state_bucket": "stub-bucket",
    "insight_email_from": "Health <insights@example.com>",
    "public_url": "https://health.example.com",
    "backup_bucket": "stub-backups",
    "backup_r2_endpoint": "https://r2.example.com",
    "backup_age_recipient": "age1stub",
    "job_replicate_name": "health-replicate",
    "job_failback_name": "health-failback",
    "failover_env": (
        "REPLICA_CONTAINER_URL=https://stub.blob.example/log,REPLICA_TENANT_ID=stub-tenant,"
        "REPLICA_CLIENT_ID=stub-client,FAILOVER_URL=https://stub.example"
    ),
}
FAILOVER = dict(pair.split("=", 1) for pair in OUTPUTS["failover_env"].split(","))

# Each records its argv; none reads stdin.
STUBS = {
    "terraform": """
if "output" in sys.argv:
    if sys.argv[-1] == os.environ.get("STUB_FAIL_OUTPUT"):
        sys.exit("Error: Output not found")
    if sys.argv[-1] != os.environ.get("STUB_EMPTY_OUTPUT"):
        sys.stdout.write(OUTPUTS[sys.argv[-1]])
""",
    "uv": """
record()
with open(os.environ["STUB_UV_ENV"], "w") as f:
    names = ("GCP_PROJECT", "STATE_BUCKET", "GOOGLE_CLOUD_QUOTA_PROJECT", "FAILOVER_URL")
    names += ("REPLICA_CONTAINER_URL", "REPLICA_TENANT_ID", "REPLICA_CLIENT_ID")
    json.dump({k: os.environ[k] for k in names if k in os.environ}, f)
""",
    "gcloud": """
record()
if "describe" in sys.argv:
    print(os.environ["STUB_LIVE_IMAGE"])
""",
    # Stands in for the fetched smoke script with one that records how it was run.
    "curl": """
record()
out = sys.argv[sys.argv.index("-o") + 1]
pathlib.Path(out).write_text(
    'printf "%s\\n" "$SMOKE_HEALTH_PATH" "$SMOKE_READY_PATH" "$@" > "$STUB_SMOKE_ARGS"\\n'
)
""",
}


@pytest.fixture
def stubs(tmp_path: pathlib.Path):
    """`make` with terraform, gcloud and curl stubbed; `.calls()` is what they were run as."""
    log = tmp_path / "calls.jsonl"
    smoke_args = tmp_path / "smoke-args"
    uv_env = tmp_path / "uv-env.json"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    prelude = (
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        f"OUTPUTS = {OUTPUTS!r}\n"
        "def record():\n"
        f"    with open({str(log)!r}, 'a') as f:\n"
        "        f.write(json.dumps([pathlib.Path(sys.argv[0]).name, *sys.argv[1:]]) + '\\n')\n"
    )
    for name, body in STUBS.items():
        (bin_dir / name).write_text(prelude + body, encoding="utf-8")
        (bin_dir / name).chmod(0o755)

    class Stubs:
        smoke = smoke_args
        uv = uv_env

        def make(
            self,
            *args: str,
            live_image: str = "",
            check: bool = True,
            fail_output: str = "",
            empty_output: str = "",
        ) -> subprocess.CompletedProcess[str]:
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in {"MAKEFLAGS", "MFLAGS", "MAKELEVEL", "IMAGE_TAG", "ENV"}
            }
            env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
            env["STUB_LIVE_IMAGE"] = live_image
            env["STUB_SMOKE_ARGS"] = str(smoke_args)
            env["STUB_UV_ENV"] = str(uv_env)
            env["STUB_FAIL_OUTPUT"] = fail_output
            env["STUB_EMPTY_OUTPUT"] = empty_output
            return subprocess.run(
                ["make", "--no-print-directory", *args],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=60,
                check=check,
            )

        def calls(self) -> list[list[str]]:
            if not log.exists():
                return []
            return [json.loads(line) for line in log.read_text().splitlines()]

    return Stubs()


def _flag(call: list[str], name: str) -> str:
    return call[call.index(name) + 1]


def _env_vars(call: list[str]) -> dict[str, str]:
    pairs = _flag(call, "--update-env-vars").split(",")
    return dict(pair.split("=", 1) for pair in pairs)


def test_deploy_rolls_the_tag_onto_the_service_and_every_job(stubs) -> None:
    stubs.make("deploy", "IMAGE_TAG=v1.2.3")
    calls = stubs.calls()
    assert [c[1:5] for c in calls] == [
        ["run", "services", "update", "health"],
        ["run", "jobs", "update", "health-insight"],
        ["run", "jobs", "update", "health-garmin"],
        ["run", "jobs", "update", "health-backup"],
        ["run", "jobs", "update", "health-replicate"],
        ["run", "jobs", "update", "health-failback"],
    ]
    for call in calls:
        assert _flag(call, "--project") == "stub-project"
        assert _flag(call, "--region") == "europe-west1"
        assert _flag(call, "--image") == f"{IMAGE}:v1.2.3"
        assert _env_vars(call)["IMAGE_TAG"] == "v1.2.3"
        assert _env_vars(call)["STATE_BUCKET"] == "stub-bucket"


def test_deploy_gives_each_job_its_own_settings(stubs) -> None:
    """Terraform ignores `env` after the first apply, so a deploy is what lands a change."""
    stubs.make("deploy", "IMAGE_TAG=v1.2.3")
    env = {c[4]: _env_vars(c) for c in stubs.calls()}
    assert env["health-insight"]["INSIGHT_EMAIL_FROM"] == "Health <insights@example.com>"
    assert env["health-insight"]["PUBLIC_URL"] == "https://health.example.com"
    assert env["health-backup"]["BACKUP_BUCKET"] == "stub-backups"
    assert env["health-backup"]["BACKUP_R2_ENDPOINT"] == "https://r2.example.com"
    assert env["health-backup"]["BACKUP_AGE_RECIPIENT"] == "age1stub"
    # The bucket is what marks a job as the backup job to the selfcheck.
    assert [n for n, e in env.items() if "BACKUP_BUCKET" in e] == ["health-backup"]


def test_everything_that_can_save_the_log_is_told_who_may(stubs) -> None:
    """A process without these saves to Google even while the standby is the writer."""
    stubs.make("deploy", "IMAGE_TAG=v1.2.3")
    for call in stubs.calls():
        if call[4] != "health-backup":  # it only reads
            assert _env_vars(call).items() >= FAILOVER.items(), call[4]


def test_deploy_tells_the_service_where_people_open_it(stubs) -> None:
    """Google sign-in returns there. Terraform can't set it: it may be the service's own URL."""
    stubs.make("deploy", "IMAGE_TAG=v1.2.3")
    assert _env_vars(stubs.calls()[0])["PUBLIC_URL"] == "https://health.example.com"


@pytest.mark.parametrize("output", ["public_url", "failover_env"])
@pytest.mark.parametrize("how", ["fail_output", "empty_output"])
def test_deploy_stops_without_an_output_it_cant_go_without(stubs, how, output) -> None:
    """Deployed empty, one hides the Google button and the other skips the writer check."""
    result = stubs.make("deploy", "IMAGE_TAG=v1.2.3", check=False, **{how: output})
    assert result.returncode != 0
    assert "cd-terraform" in result.stderr
    assert stubs.calls() == []


@pytest.mark.parametrize("args", [(), ("IMAGE_TAG=latest",), ("IMAGE_TAG=main",)])
def test_deploy_refuses_a_missing_or_moving_tag(stubs, args: tuple[str, ...]) -> None:
    assert stubs.make("deploy", *args, check=False).returncode != 0
    assert stubs.calls() == []


def test_deployed_tag_prints_the_live_release(stubs) -> None:
    out = stubs.make("deployed-tag", live_image=f"{IMAGE}:v1.2.3").stdout
    assert out.strip() == "v1.2.3"


def test_deployed_tag_is_empty_on_the_placeholder(stubs) -> None:
    """The deploy workflow then has nothing to roll back to."""
    out = stubs.make(
        "deployed-tag",
        live_image="europe-west1-docker.pkg.dev/p/ghcr/jay-withers/dev-containers/placeholder:latest",
    ).stdout
    assert out.strip() == ""


def _workflow_shas() -> set[str]:
    return {
        sha
        for path in (ROOT / ".github/workflows").glob("*.yml")
        for sha in re.findall(r"jay-withers/workflows/\S+@([0-9a-f]{40})", path.read_text())
    }


def test_smoke_runs_the_cloud_run_script_the_deploy_workflow_pins(stubs) -> None:
    stubs.make("smoke", "IMAGE_TAG=v1.2.3")
    (sha,) = _workflow_shas()
    (curl,) = stubs.calls()
    assert curl[-1] == (
        f"https://raw.githubusercontent.com/jay-withers/workflows/{sha}/scripts/smoke-cloud-run.sh"
    )
    assert stubs.smoke.read_text().splitlines() == [
        "/health",
        "/ready",
        "v1.2.3",
        "stub-project",
        "europe-west1",
        IMAGE,
        "service:health",
        "job:health-insight",
        "job:health-garmin",
        "job:health-backup",
        "job:health-replicate",
        "job:health-failback",
    ]


SIGNING_IN = (
    "cd-publish",
    "cd-terraform",
    "cd-terraform-standby",
    "ci-terraform",
    "manual-terraform-unlock",
    "schedule-drift",
)


@pytest.mark.parametrize("workflow", SIGNING_IN)
def test_every_job_that_signs_in_to_a_cloud_names_its_own(workflow: str) -> None:
    """Left at its default, a shared workflow signs in to Azure, where only the standby is."""
    text = (ROOT / f".github/workflows/{workflow}.yml").read_text()
    shared = r"(?:terraform-deploy|terraform-unlock|container-apps-deploy)\.yml@"
    callers = re.split(shared, text)[1:]
    assert callers
    for settings in callers:
        cloud = re.search(r"^      cloud: (.+)$", settings, re.M)
        assert cloud, "names no cloud"
        if "inputs.root" in settings:
            assert cloud[1] == "${{ inputs.root == 'standby' && 'azure' || 'gcp' }}"
        else:
            standby = "directory: terraform/standby" in settings
            assert cloud[1] == ("azure" if standby else "gcp")


def test_the_standby_never_holds_up_googles_releases() -> None:
    """cd-publish waits for the whole cd-terraform run, so the standby can't be in it."""
    google = (ROOT / ".github/workflows/cd-terraform.yml").read_text()
    assert "directory: terraform/standby" not in google
    assert '"!terraform/standby/**"' in google


# --- the targets that run the CLI against the deployed log --------------------

LIVE = (("import", "FILE=log.xlsx"), ("show",), ("insight",), ("garmin-sync",))


@pytest.mark.parametrize("args", LIVE, ids=lambda a: a[0])
def test_a_live_target_runs_against_the_deployed_bucket(stubs, args) -> None:
    stubs.make(*args)
    env = json.loads(stubs.uv.read_text())
    assert env["GCP_PROJECT"] == "stub-project"
    assert env["STATE_BUCKET"] == "stub-bucket"
    assert env.items() >= FAILOVER.items()


@pytest.mark.parametrize("args", LIVE, ids=lambda a: a[0])
@pytest.mark.parametrize("how", ["fail_output", "empty_output"])
@pytest.mark.parametrize("output", ["project_id", "state_bucket", "failover_env"])
def test_a_live_target_never_falls_back_to_the_local_file(stubs, args, how, output) -> None:
    result = stubs.make(*args, check=False, **{how: output})
    assert result.returncode != 0
    assert stubs.calls() == []


def test_insight_bills_gemini_to_the_deployed_project(stubs) -> None:
    stubs.make("insight")
    env = json.loads(stubs.uv.read_text())
    assert env["GOOGLE_CLOUD_QUOTA_PROJECT"] == "stub-project"


def test_insight_local_calls_gemini_in_the_given_project_on_the_local_log(
    stubs, monkeypatch
) -> None:
    monkeypatch.setenv("GCP_PROJECT", "given-project")
    monkeypatch.setenv("STATE_BUCKET", "live-bucket")
    stubs.make("insight-local")
    assert json.loads(stubs.uv.read_text()) == {
        "GCP_PROJECT": "given-project",
        "STATE_BUCKET": "",
        "GOOGLE_CLOUD_QUOTA_PROJECT": "given-project",
    }


# --- the secrets -------------------------------------------------------------


def _terraform_secrets() -> set[str]:
    text = (ROOT / "terraform/locals.tf").read_text()
    block = re.search(r"secret_ids\s*=\s*toset\(\[(.*?)\]\)", text, re.DOTALL)
    assert block
    return set(re.findall(r'"([A-Z0-9-]+)"', block.group(1)))


def _secrets_the_code_reads() -> set[str]:
    from appkit.googlesignin import GOOGLE_SECRET
    from appkit.passcode import PASSCODE_SECRET

    from health import selfcheck
    from health.failover import ADMIN_TOKEN

    # These are read by the service alone, which works without the last two.
    service = {PASSCODE_SECRET, "MCP-TOKEN", GOOGLE_SECRET}
    return service | {ADMIN_TOKEN, *selfcheck.SECRETS, *selfcheck.BACKUP_SECRETS}


def test_terraform_creates_every_secret_the_code_reads() -> None:
    """A missing one reads as PermissionDenied, which raises even for an optional secret."""
    assert _terraform_secrets() == _secrets_the_code_reads()


def test_secrets_prints_a_command_for_every_secret_and_no_value(stubs) -> None:
    out = stubs.make("secrets").stdout
    named = re.findall(
        r"gcloud secrets versions add (\S+) --project stub-project --data-file=-", out
    )
    assert sorted(named) == sorted(_secrets_the_code_reads())


@pytest.mark.parametrize(
    "keep, args", [((), "failback"), (("KEEP=azure",), "failback,--keep,azure")]
)
def test_failback_runs_the_job_and_waits(stubs, keep, args) -> None:
    stubs.make("failback", *keep)
    (call,) = stubs.calls()
    assert call[1:5] == ["run", "jobs", "execute", "health-failback"]
    assert _flag(call, "--args") == args
    assert "--wait" in call


def test_failback_refuses_a_side_that_doesnt_exist(stubs) -> None:
    assert stubs.make("failback", "KEEP=aws", check=False).returncode != 0
    assert stubs.calls() == []
