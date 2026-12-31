"""Switch Binance public-data access on and off:  python -m tradeplat.market_data.network_cli --help

    status
    allow  --reason "why" --confirm ALLOW [--stream]   (valid for 24 hours at most; --stream adds the live stream)
    revoke --reason "why" --confirm REVOKE             (switches both off)

The audit identity is always `local-operator` (D-012). The deployment identity is kept in `deployment_id.local`,
outside the database, so a database belonging to another installation is refused. Needs PostgreSQL.
"""
import argparse
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from sqlalchemy import Engine

from tradeplat.core.config import STATE_DIR, Settings
from tradeplat.db import make_sessionmaker
from tradeplat.market_data.network_authorization_contract import (
    ActivationRef,
    AuthorizationOperationError,
    DeploymentRef,
    OperationKind,
    PolicyRegisterRef,
    RevocationRef,
    confirmation_phrase,
)
from tradeplat.market_data.network_authorization_repository import NetworkAuthorizationRepository
from tradeplat.market_data.network_binance import POLICY, WS_POLICY
from tradeplat.market_data.network_capabilities import (
    CapabilityPolicy,
    ContractError,
    DeploymentIdentity,
    policy_to_canonical,
)
from tradeplat.market_data.network_deployment_repository import NetworkDeploymentRepository
from tradeplat.market_data.network_policy_repository import NetworkPolicyRepository

OPERATOR = "local-operator"
ID_PATH = STATE_DIR / "deployment_id.local"
EXIT_OK, EXIT_REFUSED = 0, 2


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m tradeplat.market_data.network_cli", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="show whether Binance access is on (read-only)")
    for name in ("allow", "revoke"):
        c = sub.add_parser(name)
        c.add_argument("--reason", required=True, help="why (kept in the audit log)")
        c.add_argument("--confirm", required=True, choices=[name.upper()])
        if name == "allow":
            c.add_argument("--stream", action="store_true", help="also allow the live notification stream")
    return p


def read_identity(path: Path = ID_PATH) -> DeploymentIdentity | None:
    return DeploymentIdentity(path.read_text(encoding="utf-8").strip()) if path.exists() else None


def _allow(engine: Engine, authorizations: NetworkAuthorizationRepository, identity: DeploymentIdentity,
           policy: CapabilityPolicy, name: str, reason: str, out: TextIO) -> None:
    status = authorizations.read_authorization_status(policy.capability, identity, policy)
    top = status.highest_authorization
    if status.verdict.effective and top:
        print(f"{name}: already ON, until {top.expires_at.isoformat()}", file=out)
        return
    snapshot = PolicyRegisterRef.of(policy_to_canonical(policy))
    NetworkPolicyRepository(engine).register_policy(snapshot, OPERATOR, reason)
    activation = ActivationRef(policy.capability, (top.epoch if top else 0) + 1, snapshot.policy_hash,
                               identity.value, policy.max_lifetime_s or 0, OPERATOR, reason)
    made = authorizations.activate_authorization(activation, confirmation_phrase(activation), identity, policy)
    print(f"{name}: ON until {made.authorization.expires_at.isoformat()}", file=out)


def main(argv: Sequence[str] | None = None, *, database_url: str | None = None, id_path: Path = ID_PATH,
         out: TextIO | None = None, err: TextIO | None = None) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    args = _parser().parse_args(argv)
    try:
        engine = make_sessionmaker(database_url or Settings().database_url).kw["bind"]
        deployments = NetworkDeploymentRepository(engine)  # refuses anything but PostgreSQL
        authorizations = NetworkAuthorizationRepository(engine)
        identity = read_identity(id_path)
        highest = deployments.read_deployment_status().highest
        if highest is not None and (identity is None or identity.value != highest.deployment_id):
            raise ContractError(f"this database belongs to another deployment: {id_path.name} does not match it")
        if args.command == "allow" and highest is None:
            if identity is None:
                identity = DeploymentIdentity(str(uuid.uuid4()))
                id_path.write_text(identity.value + "\n", encoding="utf-8")
            ref = DeploymentRef(OperationKind.DEPLOYMENT_PROVISION, identity.value, OPERATOR, args.reason)
            deployments.provision_deployment(ref, confirmation_phrase(ref))
        if identity is None or (highest is None and args.command != "allow"):
            print("Binance public data: OFF (never allowed)", file=out)
            return EXIT_OK
        if args.command == "status":
            for name, policy in (("Binance public data", POLICY), ("Binance live stream", WS_POLICY)):
                status = authorizations.read_authorization_status(policy.capability, identity, policy)
                top = status.highest_authorization
                state = "ON" if status.verdict.effective else f"OFF ({status.verdict.code.value})"
                until = f", until {top.expires_at.isoformat()}" if status.verdict.effective and top else ""
                print(f"{name}: {state}{until}", file=out)
        elif args.command == "allow":
            _allow(engine, authorizations, identity, POLICY, "Binance public data", args.reason, out)
            if args.stream:
                _allow(engine, authorizations, identity, WS_POLICY, "Binance live stream", args.reason, out)
        else:
            for name, policy in (("Binance public data", POLICY), ("Binance live stream", WS_POLICY)):
                status = authorizations.read_authorization_status(policy.capability, identity, policy)
                top = status.highest_authorization
                if top is None or status.highest_revocation is not None:
                    print(f"{name}: already OFF", file=out)
                    continue
                revocation = RevocationRef(policy.capability, top.epoch, OPERATOR, args.reason)
                authorizations.revoke_authorization(revocation, confirmation_phrase(revocation))
                print(f"{name}: OFF", file=out)
    except (AuthorizationOperationError, ContractError, RuntimeError) as exc:
        print(f"refused: {type(exc).__name__}: {exc}", file=err)
        return EXIT_REFUSED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
