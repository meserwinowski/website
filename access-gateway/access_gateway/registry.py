import json
import re
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping


_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PROVIDER_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
_SEGMENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
MAX_SESSION_DAYS = 7


class RegistryError(ValueError):
    pass


@dataclass(frozen=True)
class SharedPassword:
    password_hash_ref: str
    session_key_ref: str


@dataclass(frozen=True)
class CloudflareInvite:
    account_id: str
    application_id: str
    policy_id: str
    api_token_ref: str


@dataclass(frozen=True)
class AccessPolicy:
    tailscale: str
    internet: str
    cloudflare_profile: str | None

    def check(self, channel: str) -> str:
        if channel == "tailscale":
            return self.tailscale
        if self.cloudflare_profile and channel == f"cloudflare:{self.cloudflare_profile}":
            return "password" if self.internet == "both" else "cloudflare"
        if channel == "internet" and self.internet == "password":
            return "password"
        return "blocked"


@dataclass(frozen=True)
class App:
    app_id: str
    hostname: str
    aliases: tuple[str, ...]
    upstream_ref: str
    enabled: bool
    session_days: int
    auth: SharedPassword | CloudflareInvite
    path: str
    access: AccessPolicy | None

    @property
    def login_path(self) -> str:
        return self.path.rstrip("/") + "/login"


@dataclass(frozen=True)
class Registry:
    apps: Mapping[str, App]
    _hosts: Mapping[str, Mapping[str, App]]

    def enabled_app(self, app_id: str) -> App | None:
        app = self.apps.get(app_id)
        return app if app and app.enabled else None

    def enabled_host(self, hostname: str) -> App | None:
        return self.enabled_route(hostname, "/")

    def enabled_route(self, hostname: str, uri: str) -> App | None:
        routes = self._hosts.get(hostname)
        if not routes:
            return None
        if "/" in routes and routes["/"].access is None:
            return self.enabled_app(routes["/"].app_id)
        # Match complete segments only. Never fall back past a disabled child.
        path = uri.partition("?")[0]
        if not _valid_path(path):
            return None
        path = path.rstrip("/")
        while path:
            if path in routes:
                return self.enabled_app(routes[path].app_id)
            path = path.rpartition("/")[0]
        return self.enabled_app(routes["/"].app_id) if "/" in routes else None


def _valid_path(path: str) -> bool:
    # Opt-in routes use the same literal paths at the edge, nginx and backend.
    return path == "/" or (
        path.startswith("/") and "//" not in path
        and all(_SEGMENT.fullmatch(part) for part in path.strip("/").split("/"))
    )


def _object(value, context, required, optional=()):
    if not isinstance(value, dict):
        raise RegistryError(f"{context}: expected an object")
    missing = required - value.keys()
    if missing:
        raise RegistryError(f"{context}: missing {', '.join(sorted(missing))}")
    if value.keys() - required - set(optional):
        raise RegistryError(f"{context}: unexpected fields")


def _name(value, context):
    if not isinstance(value, str) or len(value) > 63 or not _NAME.fullmatch(value):
        raise RegistryError(f"{context}: expected a lowercase identifier of up to 63 characters")
    return value


def _hostname(value, context):
    if not isinstance(value, str) or len(value) > 253:
        raise RegistryError(f"{context}: expected an exact lowercase DNS hostname")
    labels = value.split(".")
    if (
        len(labels) < 2
        or not all(_DNS_LABEL.fullmatch(label) for label in labels)
        or not labels[-1][0].isalpha()
    ):
        raise RegistryError(f"{context}: expected an exact lowercase DNS hostname")
    return value


def _provider_id(value, context):
    if not isinstance(value, str) or not _PROVIDER_ID.fullmatch(value):
        raise RegistryError(f"{context}: expected a Cloudflare resource identifier")
    return value


def _auth(value, context):
    if not isinstance(value, dict):
        raise RegistryError(f"{context}: expected an object")
    match value.get("mode"):
        case "shared-password":
            _object(value, context, {"mode", "password_hash_ref", "session_key_ref"})
            return SharedPassword(
                _name(value["password_hash_ref"], f"{context}.password_hash_ref"),
                _name(value["session_key_ref"], f"{context}.session_key_ref"),
            )
        case "cloudflare-invite":
            _object(value, context, {"mode", "account_id", "application_id", "policy_id", "api_token_ref"})
            return CloudflareInvite(
                _provider_id(value["account_id"], f"{context}.account_id"),
                _provider_id(value["application_id"], f"{context}.application_id"),
                _provider_id(value["policy_id"], f"{context}.policy_id"),
                _name(value["api_token_ref"], f"{context}.api_token_ref"),
            )
        case _:
            raise RegistryError(f"{context}.mode: expected shared-password or cloudflare-invite")


def _access(value, context):
    _object(value, context, {"tailscale", "internet"}, {"cloudflare_profile"})
    if value["tailscale"] not in ("password", "blocked"):
        raise RegistryError(f"{context}.tailscale: expected password or blocked")
    if value["internet"] not in ("password", "cloudflare", "both", "blocked"):
        raise RegistryError(f"{context}.internet: invalid access mode")
    profile = None
    if value["internet"] in ("both", "cloudflare"):
        profile = _name(value.get("cloudflare_profile"), f"{context}.cloudflare_profile")
    elif "cloudflare_profile" in value:
        raise RegistryError(f"{context}: unexpected Cloudflare profile")
    return AccessPolicy(value["tailscale"], value["internet"], profile)


def _app(value, context):
    _object(
        value,
        context,
        {"app_id", "hostname", "upstream_ref", "auth"},
        {"aliases", "enabled", "session_days", "path", "access"},
    )
    aliases = value.get("aliases", [])
    if not isinstance(aliases, list):
        raise RegistryError(f"{context}.aliases: expected a list of hostnames")
    enabled = value.get("enabled", False)
    if type(enabled) is not bool:
        raise RegistryError(f"{context}.enabled: expected a boolean")
    auth = _auth(value["auth"], f"{context}.auth")
    path = value.get("path", "/")
    access = _access(value["access"], f"{context}.access") if "access" in value else None
    if "path" in value and access is None:
        raise RegistryError(f"{context}.path: requires an explicit access policy")
    if access and not isinstance(auth, SharedPassword):
        raise RegistryError(f"{context}.access: incompatible with invite enrollment")
    if (not isinstance(path, str) or not _valid_path(path)
            or {"login", "_access", "login-assets", "cdn-cgi"}.intersection(path.split("/"))):
        raise RegistryError(f"{context}.path: invalid or reserved route")
    session_days = value.get("session_days", MAX_SESSION_DAYS)
    if type(session_days) is not int or not 1 <= session_days <= MAX_SESSION_DAYS:
        raise RegistryError(f"{context}.session_days: expected a whole number from 1 to {MAX_SESSION_DAYS}")
    if isinstance(auth, CloudflareInvite) and session_days != MAX_SESSION_DAYS:
        raise RegistryError(f"{context}.session_days: Cloudflare sessions are fixed at {MAX_SESSION_DAYS} days")
    return App(
        app_id=_name(value["app_id"], f"{context}.app_id"),
        hostname=_hostname(value["hostname"], f"{context}.hostname"),
        aliases=tuple(_hostname(alias, f"{context}.aliases") for alias in aliases),
        upstream_ref=_name(value["upstream_ref"], f"{context}.upstream_ref"),
        enabled=enabled,
        session_days=session_days,
        auth=auth,
        path=path.rstrip("/") or "/",
        access=access,
    )


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RegistryError("registry JSON contains a duplicate field")
        result[key] = value
    return result


def load_registry(path: Path) -> Registry:
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
    except RegistryError:
        raise
    except (OSError, UnicodeError) as error:
        raise RegistryError("cannot read registry as UTF-8") from error
    except (ValueError, RecursionError) as error:
        raise RegistryError("registry is not valid JSON") from error

    _object(data, "registry", {"version", "apps"})
    if type(data["version"]) is not int or data["version"] != 1:
        raise RegistryError("registry.version: expected 1")
    if not isinstance(data["apps"], list):
        raise RegistryError("registry.apps: expected a list")

    apps = {}
    hosts = {}
    access_apps = set()
    access_policies = set()
    session_keys = set()
    for index, value in enumerate(data["apps"]):
        context = f"registry.apps[{index}]"
        app = _app(value, context)
        if app.app_id in apps:
            raise RegistryError(f"{context}.app_id: duplicate app ID")
        apps[app.app_id] = app
        for hostname in (app.hostname, *app.aliases):
            routes = hosts.setdefault(hostname, {})
            if app.path in routes or (routes and app.access is None) or ("/" in routes and routes["/"].access is None):
                raise RegistryError(f"{context}: duplicate hostname or alias")
            if any(route.upstream_ref != app.upstream_ref for route in routes.values()):
                raise RegistryError(f"{context}: routes on one host must use the same upstream")
            if routes:
                first = next(iter(routes.values()))
                if {first.hostname, *first.aliases} != {app.hostname, *app.aliases}:
                    raise RegistryError(f"{context}: routes must cover the same hostnames and aliases")
            routes[app.path] = app
        if isinstance(app.auth, CloudflareInvite):
            application = (app.auth.account_id, app.auth.application_id)
            policy = (app.auth.account_id, app.auth.policy_id)
            if application in access_apps or policy in access_policies:
                raise RegistryError(f"{context}.auth: Access applications and policies cannot be shared")
            access_apps.add(application)
            access_policies.add(policy)
        else:
            if app.auth.session_key_ref in session_keys:
                raise RegistryError(f"{context}.auth: session key references cannot be shared")
            session_keys.add(app.auth.session_key_ref)

    return Registry(MappingProxyType(apps), MappingProxyType({h: MappingProxyType(r) for h, r in hosts.items()}))
