#!/usr/bin/env python3
"""Create only the Secrets for a new DLR Helm installation."""

import argparse
import base64
import getpass
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import subprocess
import tempfile


def kubectl(args: argparse.Namespace, *command: str, capture: bool = False) -> str:
    result = subprocess.run(
        ["kubectl", "--context", args.context, "--namespace", args.namespace, *command],
        check=True,
        stdout=subprocess.PIPE if capture else None,
        text=True,
    )
    return result.stdout or ""


def create_app_secret(args: argparse.Namespace) -> None:
    database, rabbitmq, admin, worker, master = (token_hex(32) for _ in range(5))
    values = {
        "POSTGRES_PASSWORD": database,
        "RABBITMQ_DEFAULT_PASS": rabbitmq,
        "DATABASE_URL": f"postgresql+psycopg://dlr:{database}@postgres:5432/dlr",
        "DLR_RABBITMQ_URL": f"amqp://dlr:{rabbitmq}@rabbitmq:5672",
        "DLR_ADMIN_TOKEN": admin,
        "DLR_WORKER_TOKEN": worker,
        "DLR_MASTER_KEY": master,
    }
    try:
        descriptor = os.open(args.env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as error:
        raise SystemExit("The local env file already exists. Reuse the saved credentials.") from error
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.writelines(f"{name}={value}\n" for name, value in values.items())
    kubectl(args, "create", "secret", "generic", args.name, f"--from-env-file={args.env_file}")


def create_registry_secret(args: argparse.Namespace) -> None:
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*(?::[0-9]+)?", args.registry):
        raise SystemExit("Use the registry hostname and optional port, without a scheme or project path.")
    username = input("Registry pull account: ")
    password = getpass.getpass("Registry pull password or token: ")
    if not username or ":" in username or not password:
        raise SystemExit("A valid registry pull account and password or token are required.")
    authorization = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    config = {"auths": {args.registry: {"auth": authorization}}}
    with tempfile.TemporaryDirectory(prefix="dlr-pull-secret-") as tmp:
        config_path = Path(tmp) / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        kubectl(
            args, "create", "secret", "generic", args.name,
            "--type=kubernetes.io/dockerconfigjson", f"--from-file=.dockerconfigjson={config_path}",
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True)
    parser.add_argument("--namespace", required=True)
    modes = parser.add_subparsers(dest="mode", required=True)

    application = modes.add_parser("app", help="generate and save the first-install DLR credentials")
    application.add_argument("--name", default="dlr-secrets")
    application.add_argument("--env-file", type=Path, required=True)
    application.set_defaults(create=create_app_secret)

    registry = modes.add_parser("registry", help="prompt for a read-only registry credential")
    registry.add_argument("--name", default="dlr-registry")
    registry.add_argument("--registry", required=True)
    registry.set_defaults(create=create_registry_secret)

    args = parser.parse_args()
    if kubectl(args, "get", "secret", args.name, "--ignore-not-found", "-o", "name", capture=True):
        raise SystemExit(f"Secret {args.name} already exists. Keep it for upgrades.")
    args.create(args)


if __name__ == "__main__":
    main()
