from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeVar

from django.core.cache import cache

import jwt
from ape_pie import APIClient, RequestKwargs
from requests.auth import AuthBase
from requests.models import PreparedRequest

from zgw_consumers.constants import AuthTypes
from zgw_consumers.models import Service

from .constants import OAuth2TokenAuthMethods
from .nlx import NLXClient

if TYPE_CHECKING:
    from _typeshed import Incomplete

logger = logging.getLogger(__name__)


ClientT = TypeVar("ClientT", bound=APIClient)


def build_client[ClientT: APIClient](
    service: Service, client_factory: type[ClientT] = NLXClient, **kwargs
) -> ClientT:
    """
    Build a client for a given :class:`zgw_consumers.models.Service`.
    """
    config_adapter = ServiceConfigAdapter(service)
    return client_factory.configure_from(
        config_adapter, nlx_base_url=service.nlx, **kwargs
    )


@dataclass
class ServiceConfigAdapter:
    """
    An implementation of :class:`ape_pie.ConfigAdapter` that will extract session kwargs
    from a given :class:`zgw_consumers.models.Service`.
    """

    service: Service

    def get_client_base_url(self) -> str:
        return self.service.api_root

    def get_client_session_kwargs(self) -> RequestKwargs:
        kwargs: RequestKwargs = {}

        # mTLS: verify server certificate if configured
        if server_cert := self.service.server_certificate:
            # NOTE: this only works with a file-system based storage!
            kwargs["verify"] = server_cert.public_certificate.path
            # When both Session.verify is set and REQUESTS_CA_BUNDLE (or CURL_CA_BUNDLE)
            # are in the environment, the latter is preferred by requests. Not trusting
            # the env in these situations forces requests to use Session.verify.
            kwargs["trust_env"] = False

        # mTLS: offer client certificate if configured
        if client_cert := self.service.client_certificate:
            client_cert_path = client_cert.public_certificate.path
            # decide between single cert or cert,key tuple variant
            kwargs["cert"] = (
                (client_cert_path, privkey.path)
                if (privkey := client_cert.private_key)
                else client_cert_path
            )

        match self.service.auth_type:
            case AuthTypes.api_key:
                kwargs["auth"] = APIKeyAuth(
                    header=self.service.header_key,
                    key=self.service.header_value,
                )
            case AuthTypes.zgw:
                kwargs["auth"] = ZGWAuth(service=self.service)
            case AuthTypes.oauth2_client_credentials:
                kwargs["auth"] = OAuth2Auth(service=self.service)

        # set timeout for the requests
        kwargs["timeout"] = self.service.timeout

        return kwargs


@dataclass
class APIKeyAuth(AuthBase):
    """API Key based :class:`requests.auth.AuthBase` implementation."""

    header: str
    key: str

    def __call__(self, request: PreparedRequest):
        request.headers[self.header] = self.key
        return request


@dataclass
class ZGWAuth(AuthBase):
    """
    :class:`requests.auth.AuthBase` implementation for ZGW APIs auth.
    """

    service: Service

    def __post_init__(self):
        self._token = self._generate_token()

    def _generate_token(self) -> str:
        iat = int(time.time())
        payload = {
            # standard claims
            "iss": self.service.client_id,
            "iat": iat,
            "exp": iat + self.service.jwt_valid_for,
            # custom claims
            "client_id": self.service.client_id,
            "user_id": self.service.user_id,
            "user_representation": self.service.user_representation,
        }

        return jwt.encode(payload, self.service.secret, algorithm="HS256")

    def __call__(self, request: PreparedRequest):
        request.headers["Authorization"] = f"Bearer {self._token}"
        return request

    def refresh_token(self):
        self._token = self._generate_token()


@dataclass
class OAuth2Auth(AuthBase):
    """OAuth2 bearer token auth using requests-oauthlib (client credentials)."""

    service: Service

    _token: dict[str, Incomplete] | None = None

    def __post_init__(self) -> None:
        self._fetch_token()

    def _fetch_token(self) -> None:
        """
        Request a new access token using client credentials and add it to the cache.
        """
        from oauthlib.oauth2 import BackendApplicationClient
        from requests_oauthlib import OAuth2Session

        cache_key = f"oauth2_token:{self.service.uuid}"
        cached = cache.get(cache_key)
        if cached:
            self._token = cached
            return

        client = BackendApplicationClient(
            client_id=self.service.client_id, scope=self.service.oauth2_scope
        )

        with OAuth2Session(client=client) as session:
            self._token = session.fetch_token(
                token_url=self.service.oauth2_token_url,
                client_id=self.service.client_id,
                client_secret=self.service.secret,
                # include the credentials in the body in case this is configured in the
                # Service model, otherwise they will be part of the headers (Basic ...)
                include_client_id=(
                    True
                    if self.service.oauth2_token_endpoint_auth_method
                    == OAuth2TokenAuthMethods.body
                    else None
                ),
            )

        # Determine TTL based on token's `expires_in`
        ttl = self._token.get("expires_in", 1)
        timeout = ttl - 10 if ttl > 10 else None
        cache.set(cache_key, self._token, timeout=timeout)

    def _ensure_valid_token(self) -> None:
        """Refresh token if expired."""
        if not self._token or self._token.get("expires_at", 0) <= time.time():
            self._fetch_token()

    def __call__(self, request: PreparedRequest) -> PreparedRequest:
        """Attach Authorization header to outgoing requests."""
        self._ensure_valid_token()

        assert self._token is not None

        request.headers["Authorization"] = f"Bearer {self._token['access_token']}"
        return request
