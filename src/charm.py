#!/usr/bin/env python3
# Copyright 2025 Canonical Ltd.
# See LICENSE file for licensing details.

"""Charm the application."""

import logging

from charmlibs.interfaces.auth_proxy import (
    AuthProxyConfigChangedEvent,
    AuthProxyConfigRemovedEvent,
    AuthProxyProvider,
)
from charmlibs.interfaces.forward_auth import (
    ForwardAuthConfig,
    ForwardAuthProvider,
    ForwardAuthProxySet,
    ForwardAuthRelationRemovedEvent,
    InvalidForwardAuthConfigEvent,
)
from charms.certificate_transfer_interface.v1.certificate_transfer import (
    CertificatesAvailableEvent,
    CertificatesRemovedEvent,
)
from charms.hydra.v0.oauth import ClientConfig as OauthClientConfig
from charms.hydra.v0.oauth import OAuthInfoChangedEvent, OAuthRequirer
from charms.observability_libs.v0.kubernetes_compute_resources_patch import (
    K8sResourcePatchFailedEvent,
    KubernetesComputeResourcesPatch,
    ResourceRequirements,
    adjust_resource_requirements,
)
from charms.observability_libs.v0.kubernetes_service_patch import KubernetesServicePatch
from charms.traefik_k8s.v2.ingress import (
    IngressPerAppReadyEvent,
    IngressPerAppRequirer,
    IngressPerAppRevokedEvent,
)
from ops import main, pebble
from ops.charm import (
    ActionEvent,
    CharmBase,
    ConfigChangedEvent,
    HookEvent,
    PebbleReadyEvent,
    UpdateStatusEvent,
)
from ops.model import (
    ActiveStatus,
    BlockedStatus,
    MaintenanceStatus,
    ModelError,
    WaitingStatus,
)
from ops.pebble import CheckStatus, Layer

from cli import CommandLine
from configs import CharmConfig
from constants import (
    ACCESS_LIST_EMAILS_PATH,
    AUTH_PROXY_RELATION_NAME,
    FORWARD_AUTH_RELATION_NAME,
    OAUTH2_PROXY_API_PORT,
    PEBBLE_READY_CHECK_NAME,
    WORKLOAD_CONTAINER,
    WORKLOAD_SERVICE,
)
from exceptions import PebbleServiceError
from integrations import (
    AuthProxyIntegrationData,
    IngressIntegrationData,
    OAuthIntegrationData,
    PeerData,
    TrustedCertificatesTransferIntegration,
)
from log import log_event_handler
from services import PebbleService

logger = logging.getLogger(__name__)


class Oauth2ProxyK8sOperatorCharm(CharmBase):
    """Charmed Oauth2 Proxy."""

    def __init__(self, *args) -> None:
        super().__init__(*args)

        self._container = self.unit.get_container(WORKLOAD_CONTAINER)
        self._pebble_service = PebbleService(self.unit)
        self.cli = CommandLine(self._container)
        self.peer_data = PeerData(self.model)
        self.charm_config = CharmConfig(self.config)

        self.ingress_requirer = IngressPerAppRequirer(
            self,
            relation_name="ingress",
            port=OAUTH2_PROXY_API_PORT,
            strip_prefix=True,
            redirect_https=False,
        )

        self.trusted_cert_transfer = TrustedCertificatesTransferIntegration(self)

        self.resources_patch = KubernetesComputeResourcesPatch(
            self,
            WORKLOAD_CONTAINER,
            resource_reqs_func=self._resource_reqs_from_config,
        )
        self.service_patcher = KubernetesServicePatch(
            self, [(f"http-{OAUTH2_PROXY_API_PORT}", OAUTH2_PROXY_API_PORT)]
        )

        self.oauth = OAuthRequirer(self, self._oauth_client_config)

        self.auth_proxy = AuthProxyProvider(self, relation_name=AUTH_PROXY_RELATION_NAME)
        self.forward_auth = ForwardAuthProvider(
            self,
            relation_name=FORWARD_AUTH_RELATION_NAME,
            forward_auth_config=self._forward_auth_config,
        )
        self.framework.observe(self.on[WORKLOAD_CONTAINER].pebble_ready, self._on_pebble_ready)
        self.framework.observe(self.on.config_changed, self._on_config_changed)

        self.framework.observe(self.on.update_status, self._on_update_status)

        # oauth integration observations
        self.framework.observe(self.oauth.on.oauth_info_changed, self._on_oauth_info_changed)
        self.framework.observe(self.oauth.on.oauth_info_removed, self._on_oauth_info_changed)

        # ingress integration observations
        self.framework.observe(self.ingress_requirer.on.ready, self._on_ingress_ready)
        self.framework.observe(self.ingress_requirer.on.revoked, self._on_ingress_revoked)

        # certificate integrations observations
        self.framework.observe(
            self.trusted_cert_transfer.cert_transfer_requires.on.certificate_set_updated,
            self._on_trusted_certificates_available,
        )
        self.framework.observe(
            self.trusted_cert_transfer.cert_transfer_requires.on.certificates_removed,
            self._on_trusted_certificates_removed,
        )

        # resource patching
        self.framework.observe(
            self.resources_patch.on.patch_failed, self._on_resource_patch_failed
        )

        # forward-auth integration observations
        self.framework.observe(
            self.forward_auth.on.forward_auth_proxy_set, self._on_forward_auth_proxy_set
        )
        self.framework.observe(
            self.forward_auth.on.invalid_forward_auth_config, self._on_invalid_forward_auth_config
        )
        self.framework.observe(
            self.forward_auth.on.forward_auth_relation_removed,
            self._on_forward_auth_relation_removed,
        )

        self.framework.observe(
            self.auth_proxy.on.proxy_config_changed, self._on_auth_proxy_config_changed
        )
        self.framework.observe(
            self.auth_proxy.on.config_removed, self._remove_auth_proxy_configuration
        )

        self.framework.observe(
            self.on.get_extra_jwt_issuers_action,
            self._on_get_extra_jwt_issuers,
        )

    @property
    def _pebble_layer(self) -> Layer:
        ingress_data = IngressIntegrationData.load(self.ingress_requirer)
        oauth_data = OAuthIntegrationData.load(self.oauth, self.charm_config.oauth_scope)
        auth_proxy_data = AuthProxyIntegrationData.load(self.auth_proxy)

        return self._pebble_service.render_pebble_layer(
            self.charm_config,
            ingress_data,
            oauth_data,
            auth_proxy_data,
            self.peer_data,
        )

    @property
    def _oauth_client_config(self) -> OauthClientConfig:
        ingress_data = IngressIntegrationData.load(self.ingress_requirer)
        return OauthClientConfig(
            redirect_uri=str(ingress_data.url / "oauth2" / "callback"),
            scope=self.charm_config.oauth_scope,
            grant_types=self.charm_config.oauth_grant_types,
        )

    @property
    def _forward_auth_config(self) -> ForwardAuthConfig:
        auth_proxy_data = AuthProxyIntegrationData.load(self.auth_proxy)
        oauth2_proxy_url = (
            f"http://{self.app.name}.{self.model.name}.svc.cluster.local:{OAUTH2_PROXY_API_PORT}"
        )
        return ForwardAuthConfig(
            decisions_address=oauth2_proxy_url,
            app_names=auth_proxy_data.app_names,
            headers=auth_proxy_data.headers,
        )

    @property
    def _oauth2_proxy_service_is_running(self) -> bool:
        if not self._container.can_connect():
            return False

        try:
            service = self._container.get_service(WORKLOAD_SERVICE)
        except (ModelError, RuntimeError):
            return False
        return service.is_running()

    def _validate_pebble_plan(self) -> bool:
        """Validate pebble plan."""
        try:
            plan = self._container.get_plan().to_dict()
            return bool(plan["services"][WORKLOAD_SERVICE]["on-check-failure"])
        except (KeyError, pebble.ConnectionError):
            return False

    @log_event_handler(logger)
    def _on_pebble_ready(self, event: PebbleReadyEvent) -> None:
        self.model.unit.open_port(protocol="tcp", port=OAUTH2_PROXY_API_PORT)
        self._holistic_handler(event)

        if version := self.cli.get_oauth2_proxy_service_version():
            self.unit.set_workload_version(version)

    @log_event_handler(logger)
    def _on_ingress_ready(self, event: IngressPerAppReadyEvent) -> None:
        """Handle ingress ready event and update oauth relation data.

        Args:
            event: The event triggered when IngressPerApp is ready.
        """
        self._holistic_handler(event)
        if self.unit.is_leader():
            logger.info(f"This app's ingress URL: {event.url}")
            self.oauth.update_client_config(client_config=self._oauth_client_config)

    @log_event_handler(logger)
    def _on_ingress_revoked(self, event: IngressPerAppRevokedEvent) -> None:
        """Handle ingress revoked event and update oauth relation data.

        Args:
            event: The event triggered when IngressPerAppRevoked is emitted.
        """
        self._holistic_handler(event)

        if self.unit.is_leader():
            logger.info("This app no longer has ingress")
            self.oauth.update_client_config(client_config=self._oauth_client_config)

    @log_event_handler(logger)
    def _on_trusted_certificates_available(self, event: CertificatesAvailableEvent) -> None:
        self._holistic_handler(event)

    @log_event_handler(logger)
    def _on_trusted_certificates_removed(self, event: CertificatesRemovedEvent) -> None:
        self._holistic_handler(event)

    @log_event_handler(logger)
    def _on_config_changed(self, event: ConfigChangedEvent) -> None:
        """Handle config-changed event."""
        self.oauth.update_client_config(self._oauth_client_config)
        self._holistic_handler(event)

    @log_event_handler(logger)
    def _on_update_status(self, event: UpdateStatusEvent) -> None:
        """Handle `update-status` events.

        Args:
            event: The `update-status` event triggered at intervals.
        """
        # TODO: Evaluate if this is needed
        valid_pebble_plan = self._validate_pebble_plan()
        if not valid_pebble_plan:
            self._holistic_handler(event)
            return

        check = self._container.get_check(PEBBLE_READY_CHECK_NAME)
        if check.status != CheckStatus.UP:
            self.unit.status = MaintenanceStatus("Status check: DOWN")
            return

        if isinstance(self.unit.status, BlockedStatus):
            return

        self._holistic_handler(event)

    @log_event_handler(logger)
    def _on_oauth_info_changed(self, event: OAuthInfoChangedEvent) -> None:
        """Handle `oauth-info-changed` event.

        Args:
            event: The `OAuthInfoChangedEvent` event triggered when integration data changed.
        """
        self._holistic_handler(event)

    @log_event_handler(logger)
    def _on_invalid_forward_auth_config(self, event: InvalidForwardAuthConfigEvent) -> None:
        logger.info(
            "The forward-auth config is invalid: one or more of the related apps is missing ingress relation"
        )
        self.unit.status = BlockedStatus(event.error)

    @log_event_handler(logger)
    def _on_forward_auth_proxy_set(self, event: ForwardAuthProxySet) -> None:
        logger.info("The proxy was set successfully")
        self.unit.status = ActiveStatus("OAuth2 Proxy is configured")

    @log_event_handler(logger)
    def _on_forward_auth_relation_removed(self, event: ForwardAuthRelationRemovedEvent) -> None:
        logger.info("The proxy was unset")
        # The proxy was removed, but the charm is still functional
        self.unit.status = ActiveStatus()

    @log_event_handler(logger)
    def _on_auth_proxy_config_changed(self, event: AuthProxyConfigChangedEvent) -> None:
        if not self._oauth2_proxy_service_is_running:
            self.unit.status = WaitingStatus("Waiting for OAuth2 Proxy service")
            event.defer()
            return

        self._holistic_handler(event)

        logger.info("Auth-proxy config has changed. Forward-auth relation will be updated")
        self.forward_auth.update_forward_auth_config(self._forward_auth_config)

    @log_event_handler(logger)
    def _remove_auth_proxy_configuration(self, event: AuthProxyConfigRemovedEvent) -> None:
        """Remove the auth-proxy-related config for a given relation."""
        self._holistic_handler(event)
        self.forward_auth.update_forward_auth_config(self._forward_auth_config)

    @log_event_handler(logger)
    def _holistic_handler(self, event: HookEvent) -> None:
        """Update the application status and configuration and restart the container.

        Args:
            event: The event triggered when the application needs to be updated.
        """
        if not self._container.can_connect():
            event.defer()
            logger.info("Cannot connect to OAuth2-Proxy container. Deferring the event.")
            self.unit.status = WaitingStatus("Waiting to connect to OAuth2-Proxy container")
            return

        if self.charm_config["enable_jwt_bearer_tokens"] and not self.oauth.is_client_created():
            logger.warning(
                "The config `enable_jwt_bearer_tokens` is enabled, please connect the `oauth` integration."
            )
            self.unit.status = BlockedStatus(
                "Please connect the `oauth` integration or disable the `enable_jwt_bearer_tokens` config."
            )
            return

        self.unit.status = MaintenanceStatus("Configuring the container")

        auth_proxy_data = AuthProxyIntegrationData.load(self.auth_proxy)
        if emails := auth_proxy_data.authenticated_emails:
            users = "\n".join(emails)
            self._container.push(ACCESS_LIST_EMAILS_PATH, users, make_dirs=True)

        self.trusted_cert_transfer.update_trusted_ca_certs()

        try:
            self._pebble_service.plan(self._pebble_layer)
        except PebbleServiceError:
            self.unit.status = BlockedStatus(
                "Failed to replan the pebble service, please consult the logs"
            )
            return

        self.unit.status = ActiveStatus()

    def _on_resource_patch_failed(self, event: K8sResourcePatchFailedEvent) -> None:
        logger.error(f"Failed to patch resource constraints: {event.message}")
        self.unit.status = BlockedStatus(event.message)

    def _resource_reqs_from_config(self) -> ResourceRequirements:
        limits = {"cpu": self.model.config.get("cpu"), "memory": self.model.config.get("memory")}
        requests = {"cpu": "100m", "memory": "200Mi"}
        return adjust_resource_requirements(limits, requests, adhere_to_requests=True)

    def _on_get_extra_jwt_issuers(self, event: ActionEvent) -> None:
        if not self._oauth2_proxy_service_is_running:
            return event.fail(
                "Service is not ready. Please re-run the action when the charm is active"
            )

        if not self.charm_config["enable_jwt_bearer_tokens"]:
            return event.fail("`enable_jwt_bearer_tokens` is not enabled")

        issuer_url = self._pebble_layer.services[WORKLOAD_SERVICE].environment.get(
            "OAUTH2_PROXY_OIDC_ISSUER_URL"
        )
        if not issuer_url:
            return event.fail("The issuer URL is not set")

        client_id = self._pebble_layer.services[WORKLOAD_SERVICE].environment.get(
            "OAUTH2_PROXY_CLIENT_ID"
        )
        if not client_id:
            return event.fail("The client ID is not set")

        return event.set_results({
            "extra-jwt-issuers": [{"oidc-issuer-url": issuer_url, "audience": client_id}]
        })


if __name__ == "__main__":
    main(Oauth2ProxyK8sOperatorCharm)
