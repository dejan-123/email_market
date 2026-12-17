"""Minimal Vercel API client using the CLI's stored auth token.

Never prints the token. Used for deployment automation: env vars, protection
settings, and project inspection.
"""
import json
import os

import requests

AUTH_PATH = os.path.expandvars(
    r"%APPDATA%\com.vercel.cli\Data\auth.json"
)
PROJECT_JSON = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".vercel", "project.json")


def token():
    with open(AUTH_PATH) as fh:
        return json.load(fh)["token"]


def project():
    with open(PROJECT_JSON) as fh:
        return json.load(fh)


def api(method, path, payload=None, params=None):
    proj = project()
    response = requests.request(
        method,
        f"https://api.vercel.com{path}",
        headers={"Authorization": "Bearer " + token(), "Content-Type": "application/json"},
        json=payload,
        params={**(params or {}), "teamId": proj["orgId"]},
        timeout=30,
    )
    if response.status_code >= 400:
        raise RuntimeError(f"{method} {path} -> {response.status_code}: {response.text[:300]}")
    return response.json() if response.text.strip() else {}


def set_env(name, value, target=("production",)):
    """Create or update an environment variable for the project."""
    proj = project()
    existing = api("GET", f"/v9/projects/{proj['projectId']}/env")
    for row in existing.get("envs", []):
        if row["key"] == name and set(row.get("target", [])) & set(target):
            api(
                "PATCH",
                f"/v9/projects/{proj['projectId']}/env/{row['id']}",
                {"value": value, "target": list(target)},
            )
            return "updated"
    api(
        "POST",
        f"/v10/projects/{proj['projectId']}/env",
        {"key": name, "value": value, "type": "encrypted", "target": list(target)},
    )
    return "created"


def get_project():
    proj = project()
    return api("GET", f"/v9/projects/{proj['projectId']}")
