"""S5: signed request authority intersected with a live, operator-controlled grant."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict

from .models import RepoScope

WORKSPACE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


class GrantBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    client_id: str
    sub: str
    expires: int
    scopes: list[str]
    repos: list[str] = []


class Grant(GrantBody):
    workspace: str


class GrantStore(Protocol):
    def get_grant(self, grant_id: str) -> dict | None: ...
    def change_grant(self, grant_id: str, body: dict | None, actor: dict) -> bool: ...


Source = Path | Callable[[str], GrantStore]
MANAGE = "grants.manage"
SCOPES = {"jobs.start", "jobs.read", "estate.read", "estate.delete", "runtime.publish"}


def load_grant(source: Source, workspace: str, grant_id: str) -> Grant:
    if isinstance(source, Path):
        return Grant.model_validate(json.loads(source.read_text())[grant_id])
    return Grant.model_validate(source(workspace).get_grant(grant_id))


@dataclass(frozen=True)
class Access:
    """A job retains the grant reference, never the incoming bearer credential."""

    source: Source
    grant_id: str
    workspace: str
    client_id: str
    sub: str
    scopes: frozenset[str]

    def check(self, required: set[str], repos: tuple[str, ...] = ()) -> None:
        try:
            grant = load_grant(self.source, self.workspace, self.grant_id)
        except Exception:  # unreadable approvals never authorize work
            raise PermissionError("grant unavailable") from None
        if (
            (grant.workspace, grant.client_id, grant.sub) != (self.workspace, self.client_id, self.sub)
            or time.time() >= grant.expires
            or not required <= self.scopes.intersection(grant.scopes)
            or not set(repos).issubset(
                {r.rstrip("/").removesuffix(".git") for r in grant.repos}
                if required == {"estate.delete"}
                else grant.repos
            )
        ):
            raise PermissionError("grant refused")

    def authorize(self, required: set[str], repos: tuple[str, ...] = ()) -> None:
        try:
            self.check(required, repos)
        except PermissionError:
            raise HTTPException(403, "not authorized") from None


@dataclass(frozen=True)
class Verifier:
    issuer: str
    audience: str
    key: RSAPublicKey
    grants: Source
    tool: str = ""

    @classmethod
    def configured(cls, backend: Callable[[str], GrantStore] | None = None) -> Verifier:
        prefix = "VALXEL_ESTATE_MAPPER_"
        issuer = os.environ[prefix + "ISSUER"]
        env = os.environ[prefix + "ENVIRONMENT"]
        key = serialization.load_pem_public_key(Path(os.environ[prefix + "PUBLIC_KEY_FILE"]).read_bytes())
        if (
            not issuer.strip()
            or not WORKSPACE.fullmatch(env)
            or not isinstance(key, RSAPublicKey)
            or key.key_size < 2048
        ):
            raise ValueError("invalid Estate Mapper issuer, environment or RSA key")
        tool = os.environ[prefix + "TOOL_CLIENT_ID"].strip() if backend else ""
        if backend and not tool:
            raise ValueError("missing tool client")
        return cls(
            issuer, f"urn:valxel:estate-mapper:{env}", key, backend or Path(os.environ[prefix + "GRANTS_FILE"]), tool
        )

    def authenticate(self, request: Request, scope: str) -> Access:
        headers = request.headers.getlist("authorization")
        if len(headers) != 1 or not headers[0].startswith("Bearer "):
            raise HTTPException(401, "expected one bearer token")
        fields = ["sub", "client_id", "workspace", "grant_id", "scope"]
        try:
            claims = jwt.decode(
                headers[0][7:],
                self.key,
                algorithms=["RS256"],
                issuer=self.issuer,
                leeway=30,
                audience=self.audience,
                options={"require": [*fields, "iat", "exp", "iss", "aud"], "strict_aud": True},
            )
            if (
                any(not isinstance(claims[k], str) or not claims[k].strip() for k in fields)
                or any(type(claims[k]) is not int for k in ("iat", "exp"))
                or not 0 < claims["exp"] - claims["iat"] <= 300
                or not WORKSPACE.fullmatch(claims["workspace"])
            ):
                raise ValueError
        except (jwt.InvalidTokenError, ValueError, TypeError, OverflowError):
            raise HTTPException(401, "invalid access token") from None
        access = Access(
            self.grants,
            claims["grant_id"],
            claims["workspace"],
            claims["client_id"],
            claims["sub"],
            frozenset(claims["scope"].split()),
        )
        ws = request.headers.getlist("x-valxel-workspace")
        if ws and ws != [access.workspace]:
            raise HTTPException(403, "workspace mismatch")
        if "job_id" in claims and (
            not isinstance(claims["job_id"], str) or claims["job_id"] != request.path_params.get("job_id")
        ):
            raise HTTPException(403, "job mismatch")
        if scope == MANAGE:
            if (
                not self.tool
                or access.client_id != self.tool
                or access.scopes != {MANAGE}
                or access.grant_id != request.path_params.get("grant_id")
            ):
                raise HTTPException(403, "management credential required")
        else:
            if MANAGE in access.scopes:
                raise HTTPException(403, "management credential cannot access data")
            access.authorize({scope})
        return access


def job_guard(access: Access, scope: list[RepoScope], runtime: bool):
    required = {"jobs.start"}
    if runtime:
        required.add("runtime.publish")
    repos = tuple(s.repo for s in scope)
    access.authorize(required, repos)

    def check() -> None:
        access.check(required, repos)

    return check
