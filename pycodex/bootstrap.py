import atexit
import os
import sys
import threading
import typing
from dataclasses import dataclass, replace
from pathlib import Path

from .model import (
    ResponsesModelClient,
    ResponsesProviderConfig,
)
from .utils import get_debug_dir
from .utils.http_headers import build_http_headers

if typing.TYPE_CHECKING:
    from responses_server import ManagedResponseServer

    from .context import ContextConfig

LOCAL_RESPONSES_SERVER_API_KEY_ENV = "PYCODEX_LOCAL_RESPONSES_SERVER_KEY"
CLI_ORIGINATOR = "codex-tui"
_SHARED_COMPAT_SERVERS: "typing.Dict[tuple, ManagedResponseServer]" = {}
_SHARED_COMPAT_SERVERS_LOCK = threading.Lock()


@dataclass(frozen=True)
class ModelBootstrapResult:
    client: "ResponsesModelClient"
    owned_server: "typing.Union[ManagedResponseServer, None]" = None

    def close(self) -> "None":
        if self.owned_server is not None:
            self.owned_server.stop()


def launch_chat_completion_compat_server(*args, **kwargs):
    from responses_server import (
        launch_chat_completion_compat_server as launch_compat_server,
    )

    return launch_compat_server(*args, **kwargs)


def _resolve_vllm_model(
    endpoint: "str",
    provider_config: "ResponsesProviderConfig",
    timeout_seconds: "float",
) -> "str":
    from responses_server import CompatServerConfig

    normalized = CompatServerConfig.from_base_url(endpoint)
    probe_config = replace(
        provider_config,
        provider_name="vllm",
        base_url=normalized.outcomming_base_url,
        api_key_env=None,
        query_params={},
        responses_lite_override=False,
    )
    probe_client = ResponsesModelClient(
        probe_config,
        timeout_seconds,
        originator=CLI_ORIGINATOR,
    )
    models = probe_client.list_models_sync()
    if not models:
        raise RuntimeError(
            "vLLM endpoint returned no models from "
            f"{normalized.outcomming_models_url()}"
        )
    return models[-1]


def configure_loguru() -> "None":
    try:
        from loguru import logger
    except ImportError:  # pragma: no cover - dependency may be absent in minimal envs
        return

    logger.remove()
    debug_dir = get_debug_dir()
    if debug_dir is not None:
        logger.add(str(debug_dir / "loguru.log"), level="DEBUG")
        return

    if os.environ.get("PYCODEX_DEBUG_STDERR", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        logger.add(sys.stderr, level="DEBUG")


def build_model(
    provider_config: "ResponsesProviderConfig",
    timeout_seconds: "float" = 120.0,
    managed_responses_base_url: "typing.Union[str, None]" = None,
    vllm_endpoint: "typing.Union[str, None]" = None,
    share_compat_server: "bool" = False,
) -> "ModelBootstrapResult":
    compat_api = provider_config.compat_api
    if vllm_endpoint is not None and compat_api not in ("none", "chat_completions"):
        raise ValueError("--vllm-endpoint cannot be combined with compat_api=" + compat_api)
    if managed_responses_base_url is not None and (
        vllm_endpoint is not None or compat_api != "none"
    ):
        raise ValueError("a managed Responses endpoint cannot be combined with compat_api or --vllm-endpoint")
    uses_local_responses_compat = (
        managed_responses_base_url is not None
        or vllm_endpoint is not None
        or compat_api != "none"
    )
    if vllm_endpoint is not None:
        provider_config = replace(
            provider_config,
            model=_resolve_vllm_model(
                vllm_endpoint,
                provider_config,
                timeout_seconds,
            ),
        )
    managed_server = None
    shared_server = None
    url, key_env = provider_config.base_url, provider_config.api_key_env
    if managed_responses_base_url is not None:
        url, key_env = (
            managed_responses_base_url,
            LOCAL_RESPONSES_SERVER_API_KEY_ENV,
        )
        os.environ.setdefault(LOCAL_RESPONSES_SERVER_API_KEY_ENV, "dummy")
    elif vllm_endpoint is not None or compat_api != "none":
        headers = build_http_headers(
            provider_config.http_headers, provider_config.env_http_headers,
        )
        if vllm_endpoint:
            managed_server = launch_chat_completion_compat_server(
                vllm_endpoint,
                model_provider="vllm",
                http_headers=headers,
            )
        elif share_compat_server:
            shared_server = _shared_compat_server(provider_config, compat_api, headers)
        else:
            managed_server = launch_chat_completion_compat_server(
                provider_config.base_url,
                provider_config.api_key_env,
                model_provider=provider_config.provider_name,
                outcomming_api=compat_api,
                http_headers=headers,
            )
        url, key_env = (
            (shared_server or managed_server).base_url,
            LOCAL_RESPONSES_SERVER_API_KEY_ENV,
        )
        os.environ.setdefault(LOCAL_RESPONSES_SERVER_API_KEY_ENV, "dummy")

    provider_config = replace(
        provider_config,
        base_url=url,
        api_key_env=key_env,
        http_headers={} if uses_local_responses_compat else provider_config.http_headers,
        env_http_headers={} if uses_local_responses_compat else provider_config.env_http_headers,
        responses_lite_override=(
            False
            if uses_local_responses_compat
            else provider_config.responses_lite_override
        ),
    )
    try:
        client = ResponsesModelClient(
            provider_config, timeout_seconds, originator=CLI_ORIGINATOR,
        )
    except BaseException:
        if managed_server is not None:
            managed_server.stop()
        raise
    return ModelBootstrapResult(client, managed_server)


def _shared_compat_server(provider_config, compat_api, headers):
    """Reuse one process-lifetime compat server per upstream endpoint."""
    key = (
        provider_config.base_url, provider_config.api_key_env,
        provider_config.provider_name, compat_api, tuple(sorted(headers.items())),
    )
    with _SHARED_COMPAT_SERVERS_LOCK:
        server = _SHARED_COMPAT_SERVERS.get(key)
        if server is None:
            server = launch_chat_completion_compat_server(
                provider_config.base_url,
                provider_config.api_key_env,
                model_provider=provider_config.provider_name,
                outcomming_api=compat_api,
                http_headers=headers,
            )
            _SHARED_COMPAT_SERVERS[key] = server
            atexit.register(server.stop)
        return server


class ProfileModelFactory:
    """Build model clients for child agents from named Codex profiles."""

    def __init__(
        self,
        config_path: "typing.Union[str, Path]",
        timeout_seconds: "float" = 120.0,
    ) -> "None":
        self.config_path = Path(config_path).expanduser()
        self.timeout_seconds = timeout_seconds

    def profiles(self) -> "typing.List[str]":
        from .utils.codex_config import list_codex_profiles

        try:
            return list_codex_profiles(self.config_path)
        except (OSError, ValueError):
            return []

    def __call__(
        self, profile: "str",
    ) -> "typing.Tuple[ResponsesModelClient, ContextConfig]":
        from .config import CodexConfig

        if profile not in self.profiles():
            raise ValueError("unknown profile: {0!r}; available: {1}".format(
                profile, ", ".join(self.profiles()) or "none",
            ))
        config = CodexConfig.from_env(
            self.config_path, profile, use_default_profile=False,
        )
        bootstrap = build_model(
            config.provider, timeout_seconds=self.timeout_seconds,
            share_compat_server=True,
        )
        return bootstrap.client, config.context
