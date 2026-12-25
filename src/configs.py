# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.

from typing import Any, Mapping, TypeAlias

from ops import ConfigData

from constants import ID_TOKEN_COOKIE_LIFETIME, OAUTH_SCOPES, SESSION_REFRESH_INTERVAL
from env_vars import EnvVars

ServiceConfigs: TypeAlias = Mapping[str, Any]


class CharmConfig:
    """A class representing the data source of charm configurations."""

    def __init__(self, config: ConfigData) -> None:
        self._config = config

    def __getitem__(self, key: str) -> Any:
        return self._config.get(key)

    @property
    def oauth_scope(self) -> str:
        if self._config["enable_session_refresh"]:
            return f"{OAUTH_SCOPES} offline_access"
        return OAUTH_SCOPES

    @property
    def oauth_grant_types(self) -> list[str]:
        if self._config["enable_session_refresh"]:
            return ["authorization_code", "refresh_token"]
        return ["authorization_code"]

    def to_env_vars(self) -> EnvVars:
        env_vars = {
            "OAUTH2_PROXY_SSL_INSECURE_SKIP_VERIFY": "true" if self._config["dev"] else "false",
        }

        if self._config["enable_jwt_bearer_tokens"]:
            env_vars["OAUTH2_PROXY_SKIP_JWT_BEARER_TOKENS"] = "true"
            env_vars["OAUTH2_PROXY_BEARER_TOKEN_LOGIN_FALLBACK"] = "false"
            env_vars["OAUTH2_PROXY_EMAIL_DOMAINS"] = "*"

        if self._config["set_authorization_header"]:
            env_vars["OAUTH2_PROXY_SET_AUTHORIZATION_HEADER"] = "true"

        if self._config["enable_session_refresh"]:
            env_vars["OAUTH2_PROXY_COOKIE_REFRESH"] = SESSION_REFRESH_INTERVAL
        elif self._config["set_authorization_header"]:
            env_vars["OAUTH2_PROXY_COOKIE_EXPIRE"] = ID_TOKEN_COOKIE_LIFETIME

        return env_vars
