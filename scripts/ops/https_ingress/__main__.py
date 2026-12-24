"""Operator command for the optional direct HTTPS deployment.

    python -m scripts.ops.https_ingress check  --env-file /absolute/https.env
    python -m scripts.ops.https_ingress status --env-file /absolute/https.env

Contract: docs/modules/https-ingress-readiness.md.
"""

import argparse
import hashlib
import json
import os
import platform
import ssl
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

LOCAL_STAGES = ("config", "certificate", "backend", "listener", "route")

ADVICE = {
    "certificate_unreadable": "A certificate file is missing or is not a PEM certificate: {path}",
    "key_unusable": (
        "The private key is missing, encrypted, damaged, or does not belong to the "
        "certificate: {path}"
    ),
    "key_world_readable": (
        "Every account on this host can read the private key. Remove that access: {path}"
    ),
    "certificate_expired": "A certificate in the chain has expired. Replace it and restart Caddy.",
    "certificate_not_yet_valid": (
        "The certificate is not valid yet. Check this host's clock and the certificate dates."
    ),
    "certificate_name_mismatch": (
        "The certificate does not name {host}. Issue one whose subject alternative "
        "name contains that exact DNS name."
    ),
    "certificate_untrusted": (
        "The certificate does not chain to the trust you declared ({trust}). Check "
        "TEAMUP_HTTPS_TRUST, TEAMUP_TLS_CA and the chain in TEAMUP_TLS_CERT."
    ),
    "certificate_invalid": (
        "The certificate fails strict verification. Check its extensions and the chain."
    ),
    "backend_unreachable": (
        "Nothing answers on 127.0.0.1:{upstream}. Start TeamUp Server or correct "
        "TEAMUP_UPSTREAM_PORT."
    ),
    "backend_not_teamup": (
        "The program on 127.0.0.1:{upstream} is not TeamUp Server. Correct TEAMUP_UPSTREAM_PORT."
    ),
    "listener_unreachable": (
        "Nothing accepts connections on {bind} port {port}. Start Caddy and read its "
        "own log: it exits when the port is taken or its configuration is rejected."
    ),
    "port_conflict": (
        "Something answers on {bind} port {port} but it is not this TLS proxy. "
        "Another program holds the port. Stop it or change TEAMUP_HTTPS_PORT."
    ),
    "listener_certificate_differs": (
        "The listener serves a different certificate from TEAMUP_TLS_CERT. Restart "
        "Caddy after replacing the files, or check that Caddy uses this env file."
    ),
    "upstream_unreachable": (
        "Caddy answers but cannot reach its upstream. Restart Caddy with this env "
        "file so that it forwards to 127.0.0.1:{upstream}."
    ),
    "wrong_upstream": (
        "Caddy forwards to something other than the TeamUp Server on "
        "127.0.0.1:{upstream}. Restart Caddy with this env file."
    ),
}

PENDING = {
    "loopback_bind": (
        "Caddy listens on a loopback address, so only this host can connect. Set "
        "TEAMUP_HTTPS_BIND to the private or VPN address before sharing."
    ),
    "locality_unknown": (
        "This host can bind addresses it does not own, so local and outside "
        "sign-ins cannot be told apart. List this host's networks in TEAMUP_HTTPS_LOCAL_PEERS."
    ),
    "local_only": (
        "{count} sign-in(s) through the proxy came from this host and do not count. "
        "Ask a teammate to run login from another device, then run check again."
    ),
    "no_sign_in": (
        "No sign-in from outside this host has been seen yet. Ask a teammate to run "
        "login from another device, then run check again."
    ),
}


def _iso(seconds) -> str | None:
    if seconds is None:
        return None
    return datetime.fromtimestamp(int(seconds), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            count = seconds // size
            return f"{count} {unit}{'' if count == 1 else 's'} ago"
    return "just now"


def _header(config) -> dict:
    trust = {"mode": config.trust}
    if config.ca is not None:
        try:
            trust["ca_file_sha256"] = hashlib.sha256(config.ca.read_bytes()).hexdigest()
        except OSError:
            pass
    return {
        "schema_version": 1,
        "origin": config.origin,
        "public_port": config.public_port,
        "listen": {
            "address": config.bind,
            "port": config.port,
            "loopback_only": config.loopback_only,
        },
        "trust": trust,
        "verifier": {"python": platform.python_version(), "openssl": ssl.OPENSSL_VERSION},
    }


def _ready(stages) -> dict:
    return {
        "local": all(stages[name]["result"] == "ok" for name in LOCAL_STAGES),
        "external": stages["external"]["result"] == "verified",
    }


def run_check(config, now=time.time) -> dict:
    from . import probes, state

    stages = {"config": probes.ok()}
    certificate = probes.check_certificate(config)
    if "not_after" in certificate:
        certificate["not_after"] = _iso(certificate["not_after"])
    stages["certificate"] = certificate
    stages["backend"] = probes.check_backend(config)
    stages["listener"], tls, served = probes.check_listener(config)
    stages["route"] = dict(probes.SKIPPED)
    if tls is not None:
        try:
            if stages["backend"]["result"] == "ok":
                stages["route"] = probes.check_route(config, tls, stages["backend"])
        finally:
            tls.close()

    with state.locked(config):
        moment = now()
        prior = state.load(config) or {}
        baseline = prior.get("baseline_at")
        leaf, leaf_since = prior.get("leaf_sha256"), prior.get("leaf_since")
        verified_at = prior.get("verified_at")
        if stages["listener"]["result"] == "ok":
            if baseline is None:
                baseline = moment
            if served != leaf:
                leaf, leaf_since = served, moment
        known = state.locality_known(config)
        external, local = ([], 0) if baseline is None else state.read_evidence(config, baseline)
        if known and external:
            verified_at = max([*external, *([] if verified_at is None else [verified_at])])
        if verified_at is not None:
            stage = {
                "result": "verified",
                "reason": None,
                "local_sign_ins": local,
                "verified_at": _iso(verified_at),
                "certificate_current": leaf_since is not None and verified_at >= leaf_since,
            }
        else:
            if config.loopback_only:
                reason = "loopback_bind"
            elif not known:
                reason = "locality_unknown"
            else:
                reason = "local_only" if local else "no_sign_in"
            stage = {
                "result": "pending",
                "reason": reason,
                "local_sign_ins": local,
                "verified_at": None,
                "certificate_current": None,
            }
        stages["external"] = stage
        report = _header(config) | {
            "checked_at": _iso(moment),
            "stages": stages,
            "ready": _ready(stages),
        }
        state.store(
            config,
            {
                "schema_version": state.SCHEMA_VERSION,
                "fingerprint": state.fingerprint(config),
                "baseline_at": baseline,
                "leaf_sha256": leaf,
                "leaf_since": leaf_since,
                "verified_at": verified_at,
                "checked_at": moment,
                "report": report,
            },
        )
    return report


def run_status(config):
    """(report, stored check time or None)."""
    from . import state

    prior = state.load(config)
    if prior is not None:
        return prior["report"], prior.get("checked_at")
    stages = {"config": {"result": "ok", "code": None}}
    for name in LOCAL_STAGES[1:]:
        stages[name] = {"result": "skipped", "code": None}
    stages["external"] = {
        "result": "pending",
        "reason": "no_sign_in",
        "local_sign_ins": 0,
        "verified_at": None,
        "certificate_current": None,
    }
    return _header(config) | {
        "checked_at": None,
        "stages": stages,
        "ready": {"local": False, "external": False},
    }, None


def render(report: dict, config, stored_at=None, now=time.time) -> str:
    stages = report["stages"]
    listen = report["listen"]
    trust = report["trust"]
    lines = []
    if report["checked_at"] is None:
        lines.append("TeamUp HTTPS ingress: no check has run for this configuration.")
        lines.append("Run the check command first.")
    elif stored_at is not None:
        lines.append(
            f"TeamUp HTTPS ingress: last check at {report['checked_at']} "
            f"({_age(now() - stored_at)})"
        )
    else:
        lines.append(f"TeamUp HTTPS ingress: checked at {report['checked_at']}")
    lines.append("")
    lines.append(f"Address to share:   {report['origin']}")
    lines.append(f"Caddy listens on:   {listen['address']} port {listen['port']}")
    if listen["loopback_only"]:
        lines.append("                    Loopback only: no other device can connect.")
    if trust["mode"] == "private-ca":
        lines.append("Trust (declared):   private CA. Teammates set the CA file as ca_file.")
        if "ca_file_sha256" in trust:
            lines.append(f"CA file SHA-256:    {trust['ca_file_sha256']}")
    else:
        lines.append("Trust (declared):   public CA. Teammates need no CA file.")
    verifier = report["verifier"]
    lines.append(f"Verified with:      Python {verifier['python']}, {verifier['openssl']}")
    lines.append("")
    values = {
        "host": config.host,
        "trust": config.trust,
        "upstream": config.upstream_port,
        "bind": config.bind,
        "port": config.port,
    }
    for name in LOCAL_STAGES:
        stage = stages[name]
        if stage["result"] == "failed":
            lines.append(f"  {name:<12} FAILED  {stage['code']}")
            advice = ADVICE[stage["code"]].format(**values, path=stage.get("path", ""))
            lines.append(f"  {'':<12} {advice}")
            continue
        note = ""
        if stage["result"] == "ok":
            if name == "certificate":
                note = f"valid until {stage['not_after']}"
            elif name == "backend":
                version = stage["version"] or "an unversioned build"
                note = f"TeamUp Server {version} on 127.0.0.1:{config.upstream_port}"
            elif name == "route" and stage["strength"] == "shape":
                note = "a TeamUp answer came back; the build has no version to compare"
            elif name == "route":
                note = (
                    "same version as the backend; a second Server of the same build "
                    "would look the same"
                )
        lines.append(f"  {name:<12} {stage['result']:<7} {note}".rstrip())
    external = stages["external"]
    lines.append("")
    if external["result"] == "verified":
        suffix = "" if external["certificate_current"] else " (before the current certificate)"
        lines.append(
            f"Outside sign-in:    VERIFIED{suffix}. Last seen at {external['verified_at']} "
            "from an address that is not this host's."
        )
    elif report["checked_at"] is not None:
        text = PENDING[external["reason"]].format(count=external["local_sign_ins"])
        lines.append(f"Outside sign-in:    PENDING. {text}")
    if report["checked_at"] is not None:
        failures = [name for name in LOCAL_STAGES if stages[name]["result"] == "failed"]
        lines.append("")
        if failures:
            lines.append(f"Result: NOT READY ({', '.join(failures)}). Do not share the address yet.")
        elif report["ready"]["external"]:
            lines.append("Result: READY. Local checks pass and an outside sign-in was seen.")
        else:
            lines.append("Result: local checks pass. Outside access is not verified yet.")
    return "\n".join(lines) + "\n"


def _exit_code(report: dict, require_external: bool) -> int:
    if report["checked_at"] is None:
        return 4
    if not report["ready"]["local"]:
        return 1
    if require_external and not report["ready"]["external"]:
        return 3
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.ops.https_ingress",
        description="Print the TeamUp HTTPS address to share and check that it works.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("check", "Probe the backend, the certificate, the listener and the route now."),
        ("status", "Print the result of the last check without connecting to anything."),
    ):
        command = commands.add_parser(name, help=text, description=text)
        command.add_argument(
            "--env-file",
            type=Path,
            help="The env file Caddy uses. Without it the variables come from the environment.",
        )
        command.add_argument("--json", action="store_true", help="Print one JSON object.")
        command.add_argument(
            "--require-external",
            action="store_true",
            help="Exit 3 while no sign-in from outside this host has been seen.",
        )
    args = parser.parse_args(argv)
    if sys.platform == "win32":
        print("This command supports Linux and macOS hosts only.", file=sys.stderr)
        return 2

    from . import config as configuration

    try:
        config = configuration.load(args.env_file, os.environ)
    except configuration.ConfigError as exc:
        if args.json:
            report = {
                "schema_version": 1,
                "stages": {"config": {"result": "failed", "code": exc.code, "detail": str(exc)}},
                "ready": {"local": False, "external": False},
            }
            print(json.dumps(report, indent=2))
        else:
            print(f"config FAILED  {exc.code}\n{exc}", file=sys.stderr)
        return 2

    from . import state

    stored_at = None
    if args.command == "check":
        try:
            report = run_check(config)
        except state.StateBusy:
            print(
                "state_busy: another check holds the state directory. Try again.",
                file=sys.stderr,
            )
            return 1
    else:
        report, stored_at = run_status(config)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        sys.stdout.write(render(report, config, stored_at))
    return _exit_code(report, args.require_external)


if __name__ == "__main__":
    raise SystemExit(main())
