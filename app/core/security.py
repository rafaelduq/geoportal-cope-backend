"""Camada desacoplada de autenticação (DEV_AUTH_SWITCH e stub OIDC/SSO fail-closed)."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

import jwt
from fastapi import Request

from app.core.config import Settings
from app.core.exceptions import NaoAutenticadoError

ALGORITMO_JWT_DEV = "HS256"


@dataclass(frozen=True, slots=True)
class IdentityClaims:
    """Identidade extraída da requisição antes da validação de status no banco."""

    metodo_autenticacao: str
    user_id: UUID | None = None
    email: str | None = None
    oidc_subject: str | None = None


def criar_token_dev_jwt(
    *,
    usuario_id: UUID,
    email: str,
    perfil: str,
    settings: Settings,
) -> tuple[str, datetime]:
    """Emite JWT assinado para troca controlada de perfil em modo DEV_AUTH_SWITCH."""
    if settings.AUTH_MODE != "DEV_AUTH_SWITCH":
        raise NaoAutenticadoError("Emissão de token DEV indisponível fora do modo DEV_AUTH_SWITCH.")
    agora = datetime.now(timezone.utc)
    expira_em = agora + timedelta(minutes=settings.JWT_EXPIRE_MINUTES)
    payload = {
        "sub": str(usuario_id),
        "email": email,
        "perfil": perfil,
        "iss": "geoportal-cope-dev",
        "iat": int(agora.timestamp()),
        "exp": int(expira_em.timestamp()),
        "auth_mode": "DEV_AUTH_SWITCH",
    }
    token = jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=ALGORITMO_JWT_DEV)
    return token, expira_em


def validar_token_dev_jwt(token: str, settings: Settings) -> IdentityClaims:
    """Valida JWT de sessão DEV e devolve IdentityClaims."""
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[ALGORITMO_JWT_DEV],
            issuer="geoportal-cope-dev",
        )
    except jwt.PyJWTError as exc:
        raise NaoAutenticadoError("Token de sessão DEV inválido ou expirado.") from exc

    sub = payload.get("sub")
    try:
        user_id = UUID(str(sub))
    except (TypeError, ValueError) as exc:
        raise NaoAutenticadoError("Token de sessão DEV sem identificador de usuário válido.") from exc

    email = payload.get("email")
    return IdentityClaims(
        metodo_autenticacao="DEV_JWT",
        user_id=user_id,
        email=str(email) if email else None,
    )


class AuthProvider(ABC):
    """Interface abstrata para provedores de autenticação (DEV ou OIDC corporativo)."""

    @abstractmethod
    async def resolver_identidade(self, request: Request) -> IdentityClaims:
        """Extrai e valida credenciais da requisição, falhando fechado se inválidas."""


class DevSwitchAuthProvider(AuthProvider):
    """Provedor DEV que aceita Bearer JWT DEV, X-Dev-User-Id ou X-Dev-User-Email."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def resolver_identidade(self, request: Request) -> IdentityClaims:
        if self._settings.AUTH_MODE != "DEV_AUTH_SWITCH":
            raise NaoAutenticadoError("Modo DEV_AUTH_SWITCH desabilitado neste ambiente.")

        auth_header = request.headers.get("Authorization", "").strip()
        if auth_header:
            esquema, _, token = auth_header.partition(" ")
            if esquema.lower() != "bearer" or not token.strip():
                raise NaoAutenticadoError("Cabeçalho Authorization deve usar o formato Bearer <token>.")
            return validar_token_dev_jwt(token.strip(), self._settings)

        dev_user_id = request.headers.get("X-Dev-User-Id", "").strip()
        if dev_user_id:
            try:
                return IdentityClaims(
                    metodo_autenticacao="DEV_HEADER_ID",
                    user_id=UUID(dev_user_id),
                )
            except ValueError as exc:
                raise NaoAutenticadoError("Cabeçalho X-Dev-User-Id não contém um UUID válido.") from exc

        dev_user_email = request.headers.get("X-Dev-User-Email", "").strip().lower()
        if dev_user_email:
            return IdentityClaims(
                metodo_autenticacao="DEV_HEADER_EMAIL",
                email=dev_user_email,
            )

        raise NaoAutenticadoError(
            "Credencial ausente. Informe Authorization: Bearer <token>, X-Dev-User-Id ou X-Dev-User-Email."
        )


class OIDCAuthProvider(AuthProvider):
    """Adaptador OIDC/SSO corporativo (stub fail-closed pronto para plugar JWKS)."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def resolver_identidade(self, request: Request) -> IdentityClaims:
        if not self._settings.OIDC_ISSUER_URL or not self._settings.OIDC_CLIENT_ID:
            raise NaoAutenticadoError(
                "Autenticação OIDC/SSO ainda não configurada neste ambiente (fail-closed)."
            )
        auth_header = request.headers.get("Authorization", "").strip()
        esquema, _, token = auth_header.partition(" ")
        if esquema.lower() != "bearer" or not token.strip():
            raise NaoAutenticadoError("Token Bearer OIDC ausente ou malformado.")
        # Validação JWKS será conectada no deploy em servidores físicos internos.
        raise NaoAutenticadoError(
            "Validação JWKS OIDC pendente de integração com o provedor corporativo (fail-closed)."
        )


def obter_auth_provider(settings: Settings) -> AuthProvider:
    """Seleciona o provedor de autenticação conforme AUTH_MODE (default fail-closed)."""
    if settings.AUTH_MODE == "DEV_AUTH_SWITCH":
        return DevSwitchAuthProvider(settings)
    if settings.AUTH_MODE == "OIDC":
        return OIDCAuthProvider(settings)
    raise NaoAutenticadoError("Modo de autenticação configurado é inválido (fail-closed).")
