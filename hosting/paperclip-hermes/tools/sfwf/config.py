"""Read caller configuration exclusively through the contents API at a trusted SHA."""

import re
import urllib.parse
import uuid

from . import context


class ConfigError(ValueError):
    pass


def load(path):
    # https://docs.github.com/en/rest/repos/contents#get-repository-content
    try:
        ref = context.trusted_config_sha()
        value = context.github(context.repo_path() + "/contents/" + path + "?" + urllib.parse.urlencode({"ref": ref}), raw=True)
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except Exception:
        raise ConfigError("configuration unavailable or malformed: " + path) from None


def instance():
    return load("config/instance.tfvars.json")


def target(name=None):
    import os
    name = name or os.environ.get("SF_TARGET", "")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", name):
        raise ConfigError("invalid target")
    return load("config/targets/" + name + ".json")


def active_targets():
    names = instance().get("targets")
    if not isinstance(names, dict):
        raise ConfigError("targets mapping required")
    return [name for name in sorted(names) if target(name).get("status") == "active"]


def vault_for(name):
    target(name)  # Refuse unknown targets; vault values live in instance tfvars.
    value = instance()
    required = ("vault_subscription_id", "vault_tenant_id")
    if any(not isinstance(value.get(key), str) or not value[key] for key in required):
        raise ConfigError("vault configuration required")
    return {key: value[key] for key in required}


def is_drill(name=None):
    value = instance()
    return (name or value.get("default_target")) == value.get("drill_target", "drill")


def guid(value):
    if not isinstance(value, str):
        raise ConfigError("GUID required")
    try:
        if str(uuid.UUID(value)) != value.lower():
            raise ValueError()
    except ValueError:
        raise ConfigError("malformed GUID") from None
    return value.lower()


def host(name):
    value = target(name)
    sub = value.get("subscription_resource_id")
    rg, location = value.get("resource_group_name"), value.get("location")
    if not isinstance(sub, str) or not re.fullmatch(r"/subscriptions/[0-9a-fA-F-]{36}", sub):
        raise ConfigError("subscription_resource_id required")
    if not isinstance(rg, str) or not re.fullmatch(r"[A-Za-z0-9_().-]{1,90}", rg) or rg.endswith("."):
        raise ConfigError("resource_group_name required")
    if not isinstance(location, str) or not re.fullmatch(r"[a-z][a-z0-9]+", location):
        raise ConfigError("location required")
    return {"subscription_id": guid(sub.split("/")[2]), "resource_group_name": rg, "location": location}


def client_id(name, identity, side):
    if side not in ("vault", "target") or identity not in ("plan", "ops", "deploy", "restore", "mint") or (identity, side) == ("mint", "target"):
        raise ConfigError("identity side refused")
    try:
        return guid(target(name)["client_ids"][side][identity])
    except (KeyError, TypeError):
        raise ConfigError("missing client ID") from None
