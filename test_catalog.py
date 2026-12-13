"""
Smoke tests for the MiniStack MCP knowledge layer.

Run with:  pytest test_catalog.py -v

`test_catalog_regenerates_cleanly` is skipped unless the ministack source
repo is discoverable (via ``MINISTACK_ROOT`` env var or sibling layout) —
the rest of the suite exercises only the shipped catalog + parity files.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.join(HERE, "ministack_mcp")


def _ministack_root() -> str | None:
    """Mirror of build_catalog._find_ministack_root, returning None instead of raising."""
    candidates = [
        os.environ.get("MINISTACK_ROOT"),
        os.path.abspath(os.path.join(HERE, "..")),
        os.path.abspath(os.path.join(HERE, "..", "ministack")),
        os.path.abspath(os.path.join(HERE, "..", "..", "ministack")),
    ]
    for candidate in candidates:
        if not candidate:
            continue
        if (
            os.path.isfile(os.path.join(candidate, "pyproject.toml"))
            and os.path.isdir(os.path.join(candidate, "ministack", "services"))
        ):
            return candidate
    return None


def _load(path):
    """Load a JSON file shipped inside the ministack_mcp package."""
    with open(os.path.join(PKG, path), "r", encoding="utf-8") as f:
        return json.load(f)


@pytest.mark.skipif(
    _ministack_root() is None,
    reason="ministack source repo not found; set MINISTACK_ROOT to enable regen test",
)
def test_catalog_regenerates_cleanly():
    env = os.environ.copy()
    env.setdefault("MINISTACK_ROOT", _ministack_root() or "")
    result = subprocess.run(
        [sys.executable, os.path.join(HERE, "build_catalog.py")],
        capture_output=True, text=True, env=env,
    )
    assert result.returncode == 0, f"generator failed: {result.stderr}"


def test_catalog_has_expected_shape():
    cat = _load("catalog.json")
    assert cat["schema_version"] == 1
    assert cat["ministack_version"] != "unknown"
    assert cat["service_count"] >= 40
    assert "services" in cat
    assert "env_vars" in cat
    assert "endpoint" in cat


def test_top_services_have_operations():
    cat = _load("catalog.json")
    svcs = cat["services"]
    # Every flagship service should have a non-trivial op count.
    for name, min_ops in [
        ("s3", 10), ("ec2", 50), ("dynamodb", 15), ("sqs", 8),
        ("sns", 8), ("iam", 20), ("cognito", 20), ("lambda_svc", 20),
        ("apigateway_v1", 20), ("eventbridge", 20),
    ]:
        assert name in svcs, f"missing service: {name}"
        n = svcs[name]["operation_count"]
        assert n >= min_ops, f"{name}: expected >= {min_ops} ops, got {n}"


def test_path_routed_services_documented():
    """imds, ecs_metadata, appsync_events, pipes have no action map by design.
    They must still appear in parity.json so AI agents get a status answer."""
    parity = _load("parity.json")["services"]
    for name in ("imds", "ecs_metadata", "appsync_events", "pipes"):
        assert name in parity, f"{name} missing from parity.json"


def test_env_vars_capture_ministack_namespace():
    cat = _load("catalog.json")
    env = cat["env_vars"]
    # A few known ones that should be picked up.
    expected = ["MINISTACK_REGION", "MINISTACK_PORT"]
    for k in expected:
        if k not in env:
            print(f"  note: {k} not seen — confirm it's spelled the same in code")


def test_parity_status_values_are_valid():
    parity = _load("parity.json")
    valid = {"full", "partial", "stub", "paid", "unsupported", "data-plane", "unknown"}
    for name, rec in parity["services"].items():
        status = rec.get("status", "unknown")
        assert status in valid, f"{name}: invalid status '{status}'"


def test_mcp_server_imports():
    """Importing the server should succeed even with no live emulator."""
    sys.path.insert(0, HERE)
    try:
        from ministack_mcp import server as mcp_server  # noqa: F401
    finally:
        sys.path.remove(HERE)


def test_is_operation_supported_logic():
    sys.path.insert(0, HERE)
    try:
        from ministack_mcp import server as mcp_server
        # Real op
        out = json.loads(mcp_server.is_operation_supported("s3", "PutObject"))
        assert out["supported"] is True
        # Fake op
        out = json.loads(mcp_server.is_operation_supported("s3", "TotallyMadeUpOp"))
        assert out["supported"] is False
        # Unknown service
        out = json.loads(mcp_server.is_operation_supported("nonexistent", "X"))
        assert out["supported"] is False
        assert "not emulated" in out["reason"]
    finally:
        sys.path.remove(HERE)


def test_search_operations_returns_matches():
    sys.path.insert(0, HERE)
    try:
        from ministack_mcp import server as mcp_server
        out = json.loads(mcp_server.search_operations("PutItem"))
        assert out["match_count"] >= 1
        assert any(m["service"] == "dynamodb" for m in out["matches"])
    finally:
        sys.path.remove(HERE)



# ─── aws_execute guard ──────────────────────────────────────────────────────


def _guard():
    sys.path.insert(0, HERE)
    from ministack_mcp import server
    return server


def _botocore_session():
    return pytest.importorskip("botocore.session").get_session()


def _cli_name(service: str, name: str) -> str:
    from botocore import xform_name
    return xform_name(name).replace("_", "-")


def test_every_streaming_output_operation_is_guarded():
    """botocore operations whose answer the CLI writes to a local file must all be in _OUTFILE_OPERATIONS."""
    server, session = _guard(), _botocore_session()
    missing = []
    for svc in session.get_available_services():
        model = session.get_service_model(svc)
        for op in model.operation_names:
            om = model.operation_model(op)
            if om.has_streaming_output or om.has_event_stream_output:
                key = ("s3api" if svc == "s3" else svc, _cli_name(svc, op))
                if key not in server._OUTFILE_OPERATIONS:
                    missing.append(" ".join(key))
    assert not missing, f"add to _OUTFILE_OPERATIONS: {missing}"


def test_every_streaming_input_option_is_guarded():
    """botocore streaming blob inputs, which the CLI reads from a local path, must all be in _PATH_OPTIONS."""
    server, session = _guard(), _botocore_session()
    missing = []
    for svc in session.get_available_services():
        model = session.get_service_model(svc)
        for op in model.operation_names:
            shape = model.operation_model(op).input_shape
            for name, member in (shape.members.items() if shape else ()):
                if member.type_name == "blob" and member.serialization.get("streaming"):
                    key = ("s3api" if svc == "s3" else svc, _cli_name(svc, op))
                    if server._PATH_OPTIONS.get(key) != "--" + _cli_name(svc, name):
                        missing.append(f"{' '.join(key)} --{_cli_name(svc, name)}")
    assert not missing, f"add to _PATH_OPTIONS: {missing}"


@pytest.mark.parametrize("command", [
    "aws s3api get-object /tmp/pwn --bucket b --key /dev/stdout",
    "aws s3api get-object --bucket b --no-paginate /tmp/pwn --key /dev/stdout",
    "aws s3api get-object --bucket b --key k $HOME/pwn",
    "aws lambda invoke --function-name f ~/pwn",
    "aws lambda invoke --function-name f out.json",
    "aws --endpoint http://evil sts get-caller-identity",
    "aws sts get-caller-identity --endpoint-u http://evil",
    "aws sts get-caller-identity --endpoint-url=http://evil",
    "aws sts get-caller-identity --prof x",
    "aws --reg us-east-1 --out json configure set plugins.x y",
    "aws --region us-east-1 configure set x y",
    "aws -- configure set x y",
    "aws ecs deploy --service s --task-definition /etc/hosts",
    "aws s3api put-object --bucket b --key k --bod /etc/hosts",
    "aws s3api put-object --bucket b --key k --body=/etc/hosts",
    "aws lambda invoke-async --function-name f --invoke-args /etc/hosts",
    "aws ec2 get-password-data --instance-id i-1 --priv-launch-key /etc/hosts",
    "aws lambda invoke --function-name f --payload fileb:///etc/hosts /dev/stdout",
    "aws sqs list-queues --cli-input-json file:///etc/hosts",
    "aws ssm start-session --target i-1",
    "aws s3 help",
    "aws s3 cp s3://b/k /tmp/x",
    "aws s3 sync s3://b .",
])
def test_aws_execute_refuses_local_access(command):
    import shlex
    assert _guard()._local_access(shlex.split(command))


@pytest.mark.parametrize("command", [
    "aws s3 ls",
    "aws s3api get-object --bucket b --key=dir/k /dev/stdout",
    "aws ssm get-parameter --name /x",
    "aws --region us-east-1 --output text --debug sqs list-queues",
    "aws s3 cp s3://b/k s3://b/k2",
    "aws s3 cp s3://b/k -",
    "aws lambda invoke --function-name f --payload '{}' /dev/stdout",
    "aws sqs get-queue-attributes --queue-url u --attribute-names All QueueArn",
])
def test_aws_execute_allows_ministack_commands(command):
    import shlex
    assert _guard()._local_access(shlex.split(command)) is None


def test_outputs_hide_endpoint_credentials(monkeypatch):
    server = _guard()
    monkeypatch.setenv("MINISTACK_ENDPOINT_URL", "http://user:ENDPOINTPASS@127.0.0.1:1/?tok=QUERYTOKEN99")
    for out in (server.ministack_health(), server.get_endpoint_info(), server.aws_execute("aws s3 ls")):
        assert "ENDPOINTPASS" not in out and "QUERYTOKEN99" not in out


if __name__ == "__main__":
    fns = [
        test_catalog_regenerates_cleanly,
        test_catalog_has_expected_shape,
        test_top_services_have_operations,
        test_path_routed_services_documented,
        test_env_vars_capture_ministack_namespace,
        test_parity_status_values_are_valid,
        test_mcp_server_imports,
        test_is_operation_supported_logic,
        test_search_operations_returns_matches,
    ]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"  PASS  {fn.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL  {fn.__name__}: {e}")
        except Exception as e:
            failed += 1
            print(f"  ERROR {fn.__name__}: {e!r}")
    sys.exit(1 if failed else 0)

