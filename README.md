[![Charmhub Badge](https://charmhub.io/oauth2-proxy-k8s/badge.svg)](https://charmhub.io/oauth2-proxy-k8s)
[![Release Edge](https://github.com/canonical/oauth2-proxy-k8s-operator/actions/workflows/publish_charm.yaml/badge.svg)](https://github.com/canonical/oauth2-proxy-k8s-operator/actions/workflows/publish_charm.yaml)

# OAuth2 Proxy K8s Operator

This is the Kubernetes Python Operator for the
[OAuth2 Proxy](https://oauth2-proxy.github.io/oauth2-proxy/).

## Description

OAuth2 Proxy is a reverse proxy and static file server that authenticates users
through providers like Google and GitHub, allowing validation by email, domain,
or group.

This operator provides the OAuth2 proxy, and consists of Python scripts which
wraps the versions distributed by
[OAuth2 Proxy](https://quay.io/repository/oauth2-proxy/oauth2-proxy?tab=tags&tag=latest).

## Usage

The OAuth2 Proxy charm can be used to enable authentication for charmed applications
by integrating it with [Identity Platform](https://charmhub.io/identity-platform).

To deploy Charmed OAuth2 Proxy, you need to run the following command:

```shell
juju deploy oauth2-proxy-k8s --channel edge --trust
```

You can follow the deployment status with `watch -c juju status --color`.

## Integrations

### Ingress

The Charmed OAuth2 Proxy offers integration with the [traefik-k8s-operator](https://github.com/canonical/traefik-k8s-operator) for ingress.

In order to provide ingress to the application, run:

```shell
juju deploy traefik-k8s traefik-public --channel latest/stable --trust
juju integrate traefik-public oauth2-proxy-k8s:ingress
```

### Certificates

OAuth2 Proxy offers integration with [self-signed-certificates](https://charmhub.io/self-signed-certificates).
This integration allows OAuth2 Proxy to receive CA certificates so that it can trust Hydra, the OAuth provider.

It can be added by deploying the `self-signed-certificates` charm and establishing integrations:

```commandline
juju deploy self-signed-certificates --channel 1/stable --trust
juju integrate self-signed-certificates:certificates traefik-public
juju integrate oauth2-proxy-k8s:receive-ca-cert self-signed-certificates
```

> Note: Deploy `self-signed-certificates` from the `1/stable` channel or higher.

### Traefik ForwardAuth

OAuth2 Proxy offers integration with
Traefik [ForwardAuth](https://doc.traefik.io/traefik/middlewares/http/forwardauth/)
middleware via `forward_auth` interface.

It can be added by deploying
the [Traefik charmed operator](https://charmhub.io/traefik-k8s), enabling the
experimental feature and adding a juju integration:

```shell
juju config traefik-public enable_experimental_forward_auth=True
juju integrate oauth2-proxy-k8s traefik-public:experimental-forward-auth
```

### Browser sessions and forwarded ID tokens

With `set_authorization_header=true`, the proxy forwards Hydra's ID token.
By default the session cookie expires after 55 minutes, before Hydra's default
one-hour ID token. The next protected request starts the login flow. This
also applies to previously issued cookies when the proxy reads them. With
header forwarding and refresh both disabled, the upstream seven-day cookie
lifetime applies.

On upgrade, the default `enable_session_refresh=false` removes the
`offline_access` scope and the `refresh_token` grant from existing Hydra
clients managed by this charm, including deployments with header forwarding
disabled.

Set `enable_session_refresh=true` only if **both** conditions hold:

- The ingress sends every `Set-Cookie` from an allowed authorization response
  back to the browser. The Istio integration supports this. The Traefik 2.11
  ForwardAuth integration does not, so leave refresh disabled there.
- The identity provider permits concurrent redemptions of a rotating refresh
  token. Parallel browser requests can read the same cookie, even on one
  proxy unit. Hydra with its default zero rotation grace period can revoke
  the grant. Leave refresh disabled with that configuration.

With refresh enabled, the charm registers the `refresh_token` grant and adds
`offline_access` to both the Hydra client and the proxy's requested scopes.
Sign in again to obtain a refresh token for an existing session. The first
request after 30 minutes can renew the ID token. Each successful renewal
starts a new seven-day cookie lifetime, so an active session can last longer.

### Auth Proxy

OAuth2 Proxy can be integrated with downstream charmed operators
using `auth_proxy` interface.

To have your charm protected by the proxy, make sure that:

- it is integrated with Traefik using one of the [ingress interfaces](https://github.com/canonical/traefik-k8s-operator/tree/main/lib/charms/traefik_k8s)
- it provides OAuth2 Proxy with necessary data by supporting
  the [integration](https://github.com/canonical/oauth2-proxy-k8s-operator/blob/main/lib/charms/oauth2_proxy_k8s/v0/auth_proxy.py).

Then complete setting up the proxy:

```shell
juju integrate your-charm traefik-public
juju integrate oauth2-proxy-k8s your-charm:auth-proxy
```

### Identity Platform

Identity Platform is a composable identity provider and identity broker system based on Juju.

It comes with a built-in identity and user management system, but is also able to rely on external identity providers
to authenticate users and manage user attributes. Find out more about integrating it with providers like Google, Microsoft Entra ID
or GitHub [here](https://charmhub.io/identity-platform/docs/how-to/integrate-external-identity-provider).

Refer to [this](https://charmhub.io/topics/canonical-identity-platform/tutorials/e2e-tutorial) tutorial to learn how to deploy and configure the Identity Platform.

Charmed OAuth2 Proxy connects with the Identity Platform with the use of Hydra charmed
operator. To integrate it, run:

```shell
juju integrate oauth2-proxy-k8s:oauth hydra
```

Note that `oauth` requires `ingress` integration provided by Traefik Charmed Operator.

In order to trust the OAuth provider, you must also integrate OAuth2 Proxy
with `receive-ca-cert` (e.g. using charmed [lego](https://charmhub.io/lego) or [self-signed-certificates](https://charmhub.io/self-signed-certificates)).

Alternatively, for development purposes you can bypass certificate validation by setting `juju config oauth2-proxy-k8s dev=true`.
Don't do this in production.

## Security

Please see [SECURITY.md](https://github.com/canonical/oauth2-proxy-k8s-operator/blob/main/SECURITY.md)
for guidelines on reporting security issues.

## Contributing

This charm is still in active development. Please see the
[Juju SDK docs](https://juju.is/docs/sdk) for guidelines on enhancements to this
charm following best practice guidelines, and `CONTRIBUTING.md` for developer
guidance.

## License

The Charmed OAuth2 Proxy K8s Operator is free software, distributed under the
Apache Software License, version 2.0. See [License](LICENSE) for more details.
