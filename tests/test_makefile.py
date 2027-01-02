"""The Makefile's recipes: `run` read with `make -n`, the cloud ones run against stubs."""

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


def test_run_never_opens_the_live_log() -> None:
    """Whatever `.env` says: after a restore, edits must stay on this machine."""
    assert "STATE_BUCKET= LOG_CONTAINER_URL= " in _run_recipe()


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

TENANT = "11111111-aaaa-4aaa-8aaa-111111111111"
PRINCIPAL = "22222222-bbbb-4bbb-8bbb-222222222222"
PERSON = "33333333-cccc-4ccc-8ccc-333333333333"
STANDBY_OUTPUTS = {
    "resource_group_name": "rg-health-dev",
    "container_app_name": "ca-health-dev",
    "app_url": "https://ca-health-dev.example.com",
    "public_url": "https://standby.example.com",
    "key_vault_name": "kv-health-dev",
    "key_vault_uri": "https://kv-health-dev.example.com/",
    "log_container_url": "https://standby.blob.example/log",
    "app_client_id": "the-apps-client-id",
    "app_principal_id": PRINCIPAL,
    "environment": "dev",
    "tenant_id": TENANT,
    "microsoft_client_id": "the-microsoft-client-id",
    "microsoft_allowed_object_ids": PERSON,
    "microsoft_sign_in_key_secret": "microsoft-sign-in-key",
}

# Each records its argv; none reads stdin.
STUBS = {
    "terraform": """
if "-chdir=terraform/standby" in sys.argv:
    OUTPUTS = STANDBY_OUTPUTS
    ready = pathlib.Path(os.environ["STUB_STANDBY_READY"])
    if "init" in sys.argv:
        ready.touch()
    elif not ready.exists():
        sys.exit("Error: Backend initialization required")
elif os.environ.get("STUB_GOOGLE_DOWN"):
    sys.exit("Error: Google can't be reached")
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
    "az": """
record()
if sys.argv[1:3] == ["containerapp", "show"]:
    print(os.environ["STUB_LIVE_IMAGE"])
if os.environ.get("STUB_AZ_FAILS"):
    sys.exit("ERROR: az failed")
answers = {
    "account show --query": os.environ.get("STUB_AZ_TENANT"),
    "ad app create": "the-app",
    "ad sp create": "the-sp",
    "ad signed-in-user show": "the-owner",
}
if answer := answers.get(" ".join(sys.argv[1:4])):
    print(answer)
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
    'env | grep ^SMOKE_ > "$STUB_SMOKE_ARGS.env" || true\\n'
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
        f"STANDBY_OUTPUTS = {STANDBY_OUTPUTS!r}\n"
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
            **extra: str,
        ) -> subprocess.CompletedProcess[str]:
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in {"MAKEFLAGS", "MFLAGS", "MAKELEVEL", "IMAGE_TAG", "ENV"}
                and not k.startswith("SMOKE_")
            }
            env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
            env["STUB_LIVE_IMAGE"] = live_image
            env["STUB_SMOKE_ARGS"] = str(smoke_args)
            env["STUB_UV_ENV"] = str(uv_env)
            env["STUB_FAIL_OUTPUT"] = fail_output
            env["STUB_EMPTY_OUTPUT"] = empty_output
            env["STUB_STANDBY_READY"] = str(tmp_path / "standby-ready")
            env["STUB_AZ_TENANT"] = TENANT
            env |= extra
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

        def shell(self, script: str, **extra: str) -> subprocess.CompletedProcess[str]:
            """Run what a target printed, with az still stubbed."""
            env = os.environ | {"STUB_AZ_TENANT": TENANT, "STUB_LIVE_IMAGE": ""} | extra
            env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
            return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)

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


def _publish_job(name: str) -> str:
    text = (ROOT / ".github/workflows/cd-publish.yml").read_text()
    found = re.search(rf"^  {name}:\n((?:    .*\n|\n|  +#.*\n)+)", text, re.M)
    assert found, f"cd-publish has no {name} job"
    return found[1]


def test_the_standby_only_takes_a_release_google_is_running() -> None:
    """A release held or superseded on Google leaves its job green, so `needs` isn't enough."""
    job = _publish_job("deploy-standby")
    assert "needs: deploy\n" in job
    assert "if: needs.deploy.outputs.deployed == 'true'\n" in job


def test_the_standbys_deploy_is_its_own_and_runs_its_own_targets() -> None:
    job = _publish_job("deploy-standby")
    given = dict(re.findall(r"^      ([\w-]+): (\S+)$", job, re.M))
    assert given["cloud"] == "azure"
    assert given["app"] == "health-standby"
    assert given["wait-for-terraform"] == "cd-terraform-standby.yml"
    makefile = (ROOT / "Makefile").read_text()
    for name in ("target", "smoke-target", "live-target"):
        assert f"\n{given[name]}: ##" in makefile, name
        assert given[name].endswith("-standby")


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
            standby = re.search(r"directory: terraform/standby|app: health-standby", settings)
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
    # And this by the jobs too, all of which work without it.
    return service | {"SENTRY-DSN"} | {ADMIN_TOKEN, *selfcheck.SECRETS, *selfcheck.BACKUP_SECRETS}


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


# --- the Azure standby --------------------------------------------------------

STANDBY_IMAGE = "ghcr.io/jay-withers/health/health"


@pytest.fixture
def failover_url(tmp_path: pathlib.Path):
    """Point make at a copy of the main root's tfvars whose failover_url line is `line`."""

    def write(line: str) -> str:
        tfvars = tmp_path / "root/environments/dev.tfvars"
        tfvars.parent.mkdir(parents=True, exist_ok=True)
        tfvars.write_text(f'environment = "dev"\n{line}\nproject_id = "stub"\n')
        return f"TF_DIR={tmp_path / 'root'}"

    return write


def _set_env_vars(call: list[str]) -> dict[str, str]:
    return dict(pair.split("=", 1) for pair in call[call.index("--set-env-vars") + 1 :])


def test_deploy_standby_rolls_the_tag_and_every_setting_onto_the_app(stubs, failover_url) -> None:
    """Terraform ignores `env` after the first apply. Google may be down when this runs."""
    root = failover_url('failover_url = "https://worker.example.com"')
    stubs.make("deploy-standby", "IMAGE_TAG=v1.2.3", root, STUB_GOOGLE_DOWN="1")
    (call,) = stubs.calls()
    assert call[:3] == ["az", "containerapp", "update"]
    assert _flag(call, "--name") == "ca-health-dev"
    assert _flag(call, "--resource-group") == "rg-health-dev"
    assert _flag(call, "--image") == f"{STANDBY_IMAGE}:v1.2.3"
    assert _set_env_vars(call) == {
        "IMAGE_TAG": "v1.2.3",
        "ENVIRONMENT": "dev",
        "PUBLIC_URL": "https://standby.example.com",
        "LOG_CONTAINER_URL": "https://standby.blob.example/log",
        "KEY_VAULT_URI": "https://kv-health-dev.example.com/",
        "AZURE_CLIENT_ID": "the-apps-client-id",
        "FAILOVER_URL": "https://worker.example.com",
        "MICROSOFT_CLIENT_ID": "the-microsoft-client-id",
        "MICROSOFT_TENANT_ID": TENANT,
        "MICROSOFT_ALLOWED_OBJECT_IDS": PERSON,
        "MICROSOFT_SIGN_IN_KEY": "secretref:microsoft-sign-in-key",
    }


def test_deploy_standby_never_prints_who_may_sign_in(stubs) -> None:
    """Its log is public, and az would print the app's environment."""
    result = stubs.make("deploy-standby", "IMAGE_TAG=v1.2.3")
    assert PERSON not in result.stdout + result.stderr
    assert _flag(stubs.calls()[0], "--output") == "none"


@pytest.mark.parametrize("args", [(), ("IMAGE_TAG=latest",), ("IMAGE_TAG=main",)])
def test_deploy_standby_refuses_a_missing_or_moving_tag(stubs, args: tuple[str, ...]) -> None:
    assert stubs.make("deploy-standby", *args, check=False).returncode != 0
    assert stubs.calls() == []


@pytest.mark.parametrize("how", ["fail_output", "empty_output"])
@pytest.mark.parametrize(
    "output",
    sorted(
        STANDBY_OUTPUTS.keys()
        - {"app_url", "key_vault_name", "app_principal_id", "microsoft_client_id"}
    ),
)
def test_deploy_standby_stops_before_azure_without_a_required_output(stubs, how, output) -> None:
    result = stubs.make("deploy-standby", "IMAGE_TAG=v1.2.3", check=False, **{how: output})
    assert result.returncode != 0
    assert f"can't read {output}" in result.stderr
    assert stubs.calls() == []


def test_deploy_standby_goes_ahead_without_a_microsoft_client_id(stubs) -> None:
    """Set to nothing rather than left out, which would leave an old one in place."""
    stubs.make("deploy-standby", "IMAGE_TAG=v1.2.3", empty_output="microsoft_client_id")
    assert _set_env_vars(stubs.calls()[0])["MICROSOFT_CLIENT_ID"] == ""


def test_deploy_standby_stops_if_the_microsoft_client_id_cant_be_read(stubs) -> None:
    args = ("deploy-standby", "IMAGE_TAG=v1.2.3")
    result = stubs.make(*args, check=False, fail_output="microsoft_client_id")
    assert result.returncode != 0
    assert stubs.calls() == []


@pytest.mark.parametrize("line", ["", 'failover_url = ""', '# failover_url = "https://a.example"'])
def test_deploy_standby_goes_ahead_while_failing_over_is_off(stubs, failover_url, line) -> None:
    stubs.make("deploy-standby", "IMAGE_TAG=v1.2.3", failover_url(line))
    assert _set_env_vars(stubs.calls()[0])["FAILOVER_URL"] == ""


@pytest.mark.parametrize(
    "line",
    [
        "failover_url = var.somewhere",
        'failover_url = "https://a.example" # a note',
        'failover_url = "http://a.example"',
    ],
)
def test_deploy_standby_stops_at_a_failover_url_it_cant_read(stubs, failover_url, line) -> None:
    """Blank, it would leave the standby read-only."""
    args = ("deploy-standby", "IMAGE_TAG=v1.2.3", failover_url(line))
    result = stubs.make(*args, check=False)
    assert result.returncode != 0
    assert "failover_url" in result.stderr
    assert stubs.calls() == []


def test_deployed_tag_standby_prints_the_live_release(stubs) -> None:
    result = stubs.make("deployed-tag-standby", live_image=f"{STANDBY_IMAGE}:v1.2.3")
    assert result.stdout.strip() == "v1.2.3"


def test_deployed_tag_standby_is_empty_on_the_placeholder(stubs) -> None:
    placeholder = "ghcr.io/jay-withers/dev-containers/placeholder:latest"
    result = stubs.make("deployed-tag-standby", live_image=placeholder)
    assert result.stdout.strip() == ""


@pytest.mark.parametrize("broken", [{"fail_output": "container_app_name"}, {"STUB_AZ_FAILS": "1"}])
def test_deployed_tag_standby_fails_rather_than_looking_undeployed(stubs, broken) -> None:
    """Empty means there is nothing to roll back to."""
    assert stubs.make("deployed-tag-standby", check=False, **broken).returncode != 0


def test_smoke_standby_runs_the_container_apps_script_the_deploy_workflow_pins(stubs) -> None:
    stubs.make("smoke-standby", "IMAGE_TAG=v1.2.3", SMOKE_BROWSER="1", SMOKE_PHASE="rollback")
    (sha,) = _workflow_shas()
    (curl,) = stubs.calls()
    assert curl[-1] == (
        f"https://raw.githubusercontent.com/jay-withers/workflows/{sha}/scripts/smoke.sh"
    )
    *_, tag, group, image, target = stubs.smoke.read_text().splitlines()
    assert (tag, group, image) == ("v1.2.3", "rg-health-dev", STANDBY_IMAGE)
    assert target == "app:ca-health-dev"
    given = pathlib.Path(f"{stubs.smoke}.env").read_text().split()
    assert sorted(given) == ["SMOKE_BROWSER=1", "SMOKE_PHASE=rollback"]


@pytest.mark.parametrize("args", [(), ("IMAGE_TAG=v1.2.3",)])
def test_smoke_standby_needs_a_tag_and_the_apps_name(stubs, args) -> None:
    result = stubs.make("smoke-standby", *args, check=False, fail_output="container_app_name")
    assert result.returncode != 0
    assert stubs.calls() == []


def test_secrets_standby_prints_a_command_for_each_secret_that_keeps_it_unseen(stubs) -> None:
    printed = stubs.make("secrets-standby")
    lines = printed.stdout.splitlines()
    assert [re.search(r"--name (\S+)", line)[1] for line in lines] == [  # type: ignore[index]
        "APP-PASSCODE",
        "MCP-TOKEN",
    ]
    for line in lines:
        paste, _, store = line.partition(" | ")
        assert re.fullmatch(
            r"az keyvault secret set --vault-name kv-health-dev --name \S+"
            r" --file /dev/stdin -o none",
            store,
        )
        piped = subprocess.run(["sh", "-c", paste], input=b"typed\n", capture_output=True)
        assert piped.stdout == b"typed"
    assert "APP-PASSCODE is required" in printed.stderr
    assert "MCP-TOKEN is optional" in printed.stderr
    assert stubs.calls() == []


@pytest.mark.parametrize("how", ["fail_output", "empty_output"])
def test_secrets_standby_prints_no_command_without_a_vault(stubs, how) -> None:
    result = stubs.make("secrets-standby", check=False, **{how: "key_vault_name"})
    assert result.returncode != 0
    assert result.stdout == ""
    assert "can't read key_vault_name" in result.stderr


def test_microsoft_sign_in_prints_the_set_up_and_runs_none_of_it(stubs) -> None:
    printed = stubs.make("microsoft-sign-in")
    assert "az ad app create" in printed.stdout
    assert stubs.calls() == []
    assert "terraform/standby/terraform.tfvars" in printed.stderr.splitlines()[-2]


def test_the_printed_commands_register_both_addresses_and_trust_the_app(stubs) -> None:
    done = stubs.shell(stubs.make("microsoft-sign-in").stdout)
    assert (done.returncode, done.stdout) == (0, 'microsoft_client_id = "the-app"\n')
    calls = {" ".join(call[1:4]): call for call in stubs.calls()}
    app = calls["ad app create"]
    assert _flag(app, "--display-name") == "health-standby"
    assert _flag(app, "--sign-in-audience") == "AzureADMyOrg"
    first = app.index("--web-redirect-uris") + 1
    assert app[first : first + 3] == [
        "https://ca-health-dev.example.com/login/microsoft/callback",
        "https://health.jaywithers.uk/login/microsoft/callback",
        "--query",
    ]
    assert _flag(calls["ad sp create"], "--id") == "the-app"
    only_assigned = json.loads(_flag(calls["rest --method patch"], "--body"))
    assert only_assigned == {"appRoleAssignmentRequired": True}
    assert json.loads(_flag(calls["rest --method post"], "--body")) == {
        "principalId": "the-owner",
        "resourceId": "the-sp",
        "appRoleId": "00000000-0000-0000-0000-000000000000",
    }
    trusted = json.loads(_flag(calls["ad app federated-credential"], "--parameters"))
    assert trusted["issuer"] == f"https://login.microsoftonline.com/{TENANT}/v2.0"
    assert trusted["subject"] == PRINCIPAL
    assert trusted["audiences"] == ["api://AzureADTokenExchange"]


def test_the_printed_commands_stop_in_another_tenant(stubs) -> None:
    printed = stubs.make("microsoft-sign-in").stdout
    stopped = stubs.shell(printed, STUB_AZ_TENANT="99999999-9999-4999-8999-999999999999")
    assert "stopped" in stopped.stderr
    assert len(stubs.calls()) == 1


@pytest.mark.parametrize("how", ["fail_output", "empty_output"])
@pytest.mark.parametrize("output", ["tenant_id", "app_principal_id", "app_url"])
def test_microsoft_sign_in_prints_nothing_without_an_output(stubs, how, output) -> None:
    result = stubs.make("microsoft-sign-in", check=False, **{how: output})
    assert result.returncode != 0
    assert result.stdout == ""
    assert f"can't read {output}" in result.stderr


@pytest.mark.parametrize("bad", ["", "';id;'", "http://health.example.com"])
def test_an_address_that_could_break_out_of_the_commands_is_refused(bad: str) -> None:
    script = ROOT / "scripts/microsoft-sign-in.sh"
    result = subprocess.run(
        [script, TENANT, PRINCIPAL, "https://a.example.com", bad], capture_output=True, text=True
    )
    assert (result.returncode, result.stdout) == (2, "")


STANDBY_TARGETS = (
    ("deploy-standby", "IMAGE_TAG=v1.2.3"),
    ("deployed-tag-standby",),
    ("smoke-standby", "IMAGE_TAG=v1.2.3"),
    ("secrets-standby",),
    ("microsoft-sign-in",),
)


@pytest.mark.parametrize("args", STANDBY_TARGETS, ids=lambda a: a[0])
def test_every_standby_target_works_while_google_is_down(stubs, args) -> None:
    live = f"{STANDBY_IMAGE}:v1.2.3"
    result = stubs.make(*args, live_image=live, STUB_GOOGLE_DOWN="1")
    assert "Google can't be reached" not in result.stderr
    assert "gcloud" not in {call[0] for call in stubs.calls()}
    assert PERSON not in result.stdout + result.stderr


@pytest.mark.parametrize("output", ["container_app_name", "resource_group_name"])
@pytest.mark.parametrize("how", ["fail_output", "empty_output"])
@pytest.mark.parametrize("args", STANDBY_TARGETS[1:3], ids=lambda a: a[0])
def test_reading_the_standby_stops_before_azure_without_its_name(stubs, args, how, output) -> None:
    result = stubs.make(*args, check=False, **{how: output})
    assert result.returncode != 0
    assert f"can't read {output}" in result.stderr
    assert result.stdout == ""
    assert stubs.calls() == []


def test_a_failed_standby_deploy_fails_and_still_doesnt_say_who_may_sign_in(stubs) -> None:
    result = stubs.make("deploy-standby", "IMAGE_TAG=v1.2.3", check=False, STUB_AZ_FAILS="1")
    assert result.returncode != 0
    assert PERSON not in result.stdout + result.stderr


def test_deploy_standby_stops_for_an_environment_that_doesnt_exist(stubs) -> None:
    result = stubs.make("deploy-standby", "IMAGE_TAG=v1.2.3", "ENV=nowhere", check=False)
    assert result.returncode != 0
    assert stubs.calls() == []


@pytest.mark.parametrize("target", ["deploy-standby", "smoke-standby"])
def test_an_empty_tag_is_a_missing_one(stubs, target) -> None:
    """What a workflow passes when the step that works the tag out came back with nothing."""
    result = stubs.make(target, "IMAGE_TAG=", check=False)
    assert result.returncode != 0
    assert stubs.calls() == []
