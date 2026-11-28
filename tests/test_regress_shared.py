from __future__ import annotations

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from agent_server.tool_request_parser import parse_tool_requests
from shared.messages import WORKER_PROMPT
from shared.policy import DEFAULT_TOOL_POLICY, PolicyViolation
from shared.schemas import ToolJobRequest, ToolLimits, ToolType
from shared.security import install_security_middleware, is_secret_key, redact_text, redact_value
from shared.tool_metadata import default_tool_metadata


def _job(tool: ToolType, **kwargs) -> ToolJobRequest:
    return ToolJobRequest(
        task_id="task_1",
        tool=tool,
        workspace_id="workspace_abc123",
        command="ls",
        network=tool == ToolType.internet,
        **kwargs,
    )


@pytest.mark.parametrize("tool", [ToolType.filesystem, ToolType.internet])
def test_explicit_generic_default_limits_are_checked_against_tool_metadata(tool: ToolType) -> None:
    job = _job(tool, limits=ToolLimits(cpus=2, memory="4g", timeout_seconds=300, output_limit_mb=20))
    with pytest.raises(PolicyViolation):
        DEFAULT_TOOL_POLICY.validate(job)


@pytest.mark.parametrize("tool", list(ToolType))
def test_omitted_limits_default_to_per_tool_metadata(tool: ToolType) -> None:
    job = _job(tool)
    assert job.limits == default_tool_metadata()[tool].limits
    DEFAULT_TOOL_POLICY.validate(job)


@pytest.mark.parametrize(
    ("tool", "requested", "expected"),
    [
        (ToolType.filesystem, {"timeout_seconds": 60}, {"cpus": 1.0, "memory": "1g", "timeout_seconds": 60}),
        (ToolType.internet, {"cpus": 1}, {"cpus": 1.0, "memory": "2g", "timeout_seconds": 180}),
    ],
)
def test_partial_limits_fall_back_to_tool_defaults(tool: ToolType, requested: dict, expected: dict) -> None:
    limits = DEFAULT_TOOL_POLICY.effective_limits(tool, ToolLimits(**requested))
    for key, value in expected.items():
        assert getattr(limits, key) == value
    DEFAULT_TOOL_POLICY.validate(_job(tool, limits=limits))


def test_empty_limits_dict_uses_tool_defaults() -> None:
    limits = DEFAULT_TOOL_POLICY.effective_limits(ToolType.filesystem, ToolLimits(**{}))
    assert limits == default_tool_metadata()[ToolType.filesystem].limits


def test_redaction_keeps_ordinary_identifiers_and_token_counters() -> None:
    command = "cat templates/skeleton_project_layout.md && ls src/pkg_resources_compat_shim"
    assert redact_text(command) == command
    for text in (
        "pytest -k skip_if_docker_unavailable_marker",
        "test rk_scheduler_requeue_on_lease passed",
        "pkg path: pkgutil_resolve_name_helper",
    ):
        assert redact_text(text) == text
    usage = {"usage": {"prompt_tokens": 12, "completion_tokens": 3, "max_tokens": 100}}
    assert redact_value(usage) == usage


def test_redaction_still_masks_real_keys_and_token_fields() -> None:
    for secret in (
        "sk-abcdefghijklmnopqrstuvwxyz",
        "sk-proj-abcdefghijklmnopqrstuvwx",
        "sk_live_abcdefghijklmnop1234",
        "AKIAABCDEFGHIJKLMNOP",
        "ghp_" + "a" * 36,
        "xoxb-1234567890-abcdef",
    ):
        assert secret not in redact_text(f"value {secret} end"), secret
    for key in (
        "token",
        "access_token",
        "cluster-token",
        "authToken",
        "token_value",
        "api_key",
        "password",
        # Plural and camelCase credential keys, including this repo's own settings names.
        "node_tokens",
        "admin_tokens",
        "operator_tokens",
        "api_tokens",
        "refresh_tokens",
        "tokens",
        "tokenValue",
        "accessTokenValue",
        "tokenId",
    ):
        assert is_secret_key(key), key
    for key in ("prompt_tokens", "completion_tokens", "total_tokens", "max_tokens", "num_tokens", "token_count"):
        assert not is_secret_key(key), key


def test_action_style_request_without_workspace_does_not_invent_one() -> None:
    requests = parse_tool_requests('{"tool": "shell", "command": "ls -la"}')
    assert requests
    args = requests[0].normalized_args()
    assert "workspace_id" not in args
    assert args["command"] == "ls -la"

    explicit = parse_tool_requests('{"tool": "shell", "command": "ls", "workspace_id": "workspace_x"}')
    assert explicit[0].normalized_args()["workspace_id"] == "workspace_x"


def test_worker_prompt_example_does_not_hardcode_default_workspace() -> None:
    assert '"workspace_id": "default"' not in WORKER_PROMPT


def test_chunked_oversize_request_body_returns_413() -> None:
    app = FastAPI()
    install_security_middleware(
        app,
        environment="development",
        cors_allow_origins="",
        max_request_body_bytes=10,
        max_response_body_bytes=10000,
    )

    @app.post("/echo")
    async def echo(request: Request) -> dict:
        body = await request.body()
        return {"len": len(body)}

    client = TestClient(app, raise_server_exceptions=False)

    def oversize():
        yield b"x" * 8
        yield b"y" * 8

    response = client.post("/echo", content=oversize())
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "REQUEST_TOO_LARGE"

    def small():
        yield b"abc"
        yield b"de"

    response = client.post("/echo", content=small())
    assert response.status_code == 200
    assert response.json() == {"len": 5}
