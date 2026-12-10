"""`scripts/migrate-from-azure.sh`, run against stub `az` and `gcloud`."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest
from appkit.passcode import PASSCODE_SECRET

from health import selfcheck, store

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts/migrate-from-azure.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None, reason="needs bash and jq"
)

SECRETS = (PASSCODE_SECRET, *selfcheck.SECRETS, *selfcheck.BACKUP_SECRETS)

# A trailing newline in the log is content; secrets have none.
LOG = '{"schema": 1,  "note": "50% \\\\n \'quoted\' é"}\n'
CHAT = '{"messages": []}'

# Each records its argv, and reads stdin only where the real command is given `-`.
PRELUDE = f"""#!{sys.executable}
import json, os, pathlib, sys
root = pathlib.Path(os.environ["STUB_ROOT"])
args = sys.argv[1:]
with (root / "calls.jsonl").open("a") as f:
    f.write(json.dumps([pathlib.Path(sys.argv[0]).name, *args]) + "\\n")
def flag(name):
    return args[args.index(name) + 1]
"""

AZ = """
azure = json.loads((root / "azure.json").read_text())
if args[:3] == ["storage", "blob", "exists"]:
    print("true" if flag("--name") in azure["blobs"] else "false")
elif args[:3] == ["storage", "blob", "download"]:
    assert flag("--file") == "/dev/stdout"
    content = azure["blobs"][flag("--name")]
    if azure["download_fails"]:
        sys.stdout.write(content[:5])
        sys.exit("connection reset")
    sys.stdout.buffer.write(content.encode())
elif args[:3] == ["keyvault", "secret", "list"]:
    print("\\n".join(azure["secrets"]))
elif args[:3] == ["keyvault", "secret", "show"]:
    print(json.dumps({"value": azure["secrets"][flag("--name")]}))
else:
    sys.exit(f"unexpected az {args}")
"""

GCLOUD = """
objects, secrets = root / "objects", root / "secrets"
if args[:2] == ["storage", "cat"]:
    sys.stdout.buffer.write((objects / args[2].rsplit("/", 1)[1]).read_bytes())
elif args[:3] == ["storage", "cp", "-"]:
    path = objects / args[3].rsplit("/", 1)[1]
    if "--if-generation-match=0" in args and path.exists():
        sys.exit("412 precondition failed")
    path.write_bytes(sys.stdin.buffer.read())
elif args[:3] == ["secrets", "versions", "list"]:
    if (secrets / args[3]).exists():
        print("1")
elif args[:3] == ["secrets", "versions", "access"]:
    sys.stdout.buffer.write((secrets / flag("--secret")).read_bytes())
elif args[:3] == ["secrets", "versions", "add"]:
    assert "--data-file=-" in args
    (secrets / args[3]).write_bytes(sys.stdin.buffer.read())
else:
    sys.exit(f"unexpected gcloud {args}")
"""


class Clouds:
    def __init__(self, root: pathlib.Path) -> None:
        self.root = root
        self.azure: dict = {
            "blobs": {store.BLOB_NAME: LOG, store.CHAT_BLOB_NAME: CHAT},
            "secrets": {name: f"value of {name} $x" for name in SECRETS},
            "download_fails": False,
        }
        for sub in ("bin", "objects", "secrets", "cwd", "tmp"):
            (root / sub).mkdir()
        for name, body in (("az", AZ), ("gcloud", GCLOUD)):
            (root / "bin" / name).write_text(PRELUDE + body, encoding="utf-8")
            (root / "bin" / name).chmod(0o755)

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        (self.root / "azure.json").write_text(json.dumps(self.azure), encoding="utf-8")
        env = {
            **os.environ,
            "PATH": f"{self.root / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "STUB_ROOT": str(self.root),
            "TMPDIR": str(self.root / "tmp"),
        }
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            cwd=self.root / "cwd",
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
        )

    def objects(self) -> dict[str, str]:
        return {p.name: p.read_text(encoding="utf-8") for p in (self.root / "objects").iterdir()}

    def secrets(self) -> dict[str, str]:
        return {p.name: p.read_text(encoding="utf-8") for p in (self.root / "secrets").iterdir()}

    def calls(self) -> list[list[str]]:
        lines = (self.root / "calls.jsonl").read_text().splitlines()
        return [json.loads(line) for line in lines]

    def writes(self) -> list[list[str]]:
        return [c for c in self.calls() if "cp" in c or "add" in c]


@pytest.fixture
def clouds(tmp_path: pathlib.Path) -> Clouds:
    return Clouds(tmp_path)


def test_the_log_chat_and_every_secret_are_copied_exactly(clouds):
    result = clouds.run()
    assert result.returncode == 0, result.stderr
    assert clouds.objects() == {"gymlog.json": LOG, "chat.json": CHAT}
    assert clouds.secrets() == clouds.azure["secrets"]


def test_no_value_is_on_a_command_line_in_the_output_or_on_disk(clouds):
    result = clouds.run()
    said = result.stdout + result.stderr + json.dumps(clouds.calls())
    assert "value of" not in said
    assert "quoted" not in said
    assert list((clouds.root / "cwd").iterdir()) == []
    assert list((clouds.root / "tmp").iterdir()) == []


def test_running_it_again_writes_nothing(clouds):
    clouds.run()
    before = len(clouds.writes())
    assert clouds.run().returncode == 0
    assert len(clouds.writes()) == before


def test_a_different_log_already_there_is_not_replaced(clouds):
    (clouds.root / "objects" / "gymlog.json").write_text("logged on Cloud Run")
    result = clouds.run()
    assert result.returncode != 0
    assert "--overwrite" in result.stderr
    assert clouds.objects()["gymlog.json"] == "logged on Cloud Run"


def _stale(clouds, *names: str) -> None:
    for name in names:
        where = "secrets" if name in SECRETS else "objects"
        (clouds.root / where / name).write_text("stale")


def test_overwrite_replaces_only_what_is_named(clouds):
    """Fixing one secret must not roll the live log back to Azure's copy."""
    _stale(clouds, "gymlog.json", "chat.json", "APP-PASSCODE", "RESEND-API-KEY")
    result = clouds.run("--overwrite", "APP-PASSCODE")
    assert result.returncode != 0
    assert clouds.objects()["gymlog.json"] == "stale"
    assert not any("cp" in c for c in clouds.writes())


def test_overwrite_can_be_repeated(clouds):
    names = ("gymlog.json", "chat.json", "APP-PASSCODE", "RESEND-API-KEY")
    _stale(clouds, *names)
    result = clouds.run(*(a for name in names for a in ("--overwrite", name)))
    assert result.returncode == 0, result.stderr
    assert clouds.objects() == {"gymlog.json": LOG, "chat.json": CHAT}
    assert clouds.secrets() == clouds.azure["secrets"]


@pytest.mark.parametrize("name", ["gymlog.json", "chat.json"])
def test_a_differing_document_says_what_overwriting_it_loses(clouds, name):
    _stale(clouds, name)
    result = clouds.run()
    assert f"--overwrite {name}" in result.stderr
    assert "loses" in result.stderr
    assert "Cloud Run" in result.stderr


def test_a_differing_secret_names_the_flag_for_it_alone(clouds):
    _stale(clouds, "APP-PASSCODE")
    assert "--overwrite APP-PASSCODE" in clouds.run().stderr


@pytest.mark.parametrize(
    "args", [("--overwrite",), ("--overwrite", "gymlog"), ("--overwrite", ""), ("gymlog.json",)]
)
def test_overwrite_needs_the_name_of_something_it_copies(clouds, args):
    (clouds.root / "calls.jsonl").touch()
    assert clouds.run(*args).returncode == 2
    assert clouds.calls() == []


def test_a_failed_download_uploads_nothing(clouds):
    """A cut-off stream piped straight on would be stored as the log."""
    clouds.azure["download_fails"] = True
    assert clouds.run().returncode != 0
    assert clouds.objects() == {}


def test_a_missing_log_fails(clouds):
    del clouds.azure["blobs"]["gymlog.json"]
    assert clouds.run().returncode != 0
    assert clouds.writes() == []


def test_a_chat_never_started_is_skipped(clouds):
    del clouds.azure["blobs"]["chat.json"]
    result = clouds.run()
    assert result.returncode == 0, result.stderr
    assert list(clouds.objects()) == ["gymlog.json"]


def test_a_secret_missing_from_the_vault_is_named_and_fails_after_the_rest(clouds):
    del clouds.azure["secrets"]["RESEND-API-KEY"]
    result = clouds.run()
    assert result.returncode != 0
    assert "RESEND-API-KEY" in result.stderr
    assert sorted(clouds.secrets()) == sorted(set(SECRETS) - {"RESEND-API-KEY"})


def test_the_garmin_session_is_left_behind(clouds):
    clouds.azure["blobs"]["garmin-session.json"] = "{}"
    assert clouds.run().returncode == 0
    assert "garmin-session.json" not in clouds.objects()


def test_an_unknown_argument_is_refused(clouds):
    (clouds.root / "calls.jsonl").touch()
    assert clouds.run("--force").returncode != 0
    assert clouds.calls() == []
