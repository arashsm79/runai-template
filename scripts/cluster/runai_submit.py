#!/usr/bin/env python3

import argparse
import fcntl
import json
import os
import shlex
import shutil
import time
import subprocess
from datetime import datetime, timezone
from pathlib import Path

def default_project():
    if env := os.environ.get("RUNAI_PROJECT"):
        return env
    cfg_path = Path.home() / ".runai" / "config.json"
    if cfg_path.is_file():
        try:
            name = json.loads(cfg_path.read_text()).get("cluster", {}).get("project", {}).get("name")
            if isinstance(name, str) and name:
                return name
        except (OSError, ValueError):
            pass
    return None


def prepare_snapshot(root: Path, snapshots_root: Path, ref: str, package: str):
    full_sha = subprocess.check_output(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=root, text=True
    ).strip()
    short_sha = full_sha[:10]
    if ref == "HEAD":
        dirty = subprocess.check_output(
            ["git", "status", "--porcelain", "--untracked-files=no"], cwd=root, text=True
        ).strip()
        if dirty:
            raise SystemExit(
                "Working tree has uncommitted tracked changes. Commit first so the "
                "snapshot matches your code, or pass --snapshot <commit> explicitly."
            )

    snapshots_root.mkdir(parents=True, exist_ok=True)
    snap_dir = snapshots_root / f"{root.name}-{short_sha}-{package}"
    lock_path = snapshots_root / f"{root.name}-{short_sha}-{package}.lock"
    with lock_path.open("w") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        if (snap_dir / ".ready").is_file() and (snap_dir / ".venv").is_dir():
            return snap_dir, short_sha
        if snap_dir.exists():
            shutil.rmtree(snap_dir)
        subprocess.run(
            ["git", "clone", "--local", "--no-checkout", str(root), str(snap_dir)], check=True
        )
        subprocess.run(["git", "-C", str(snap_dir), "checkout", "--detach", full_sha], check=True)
        main_outputs = root / "outputs"
        main_outputs.mkdir(exist_ok=True)
        snap_outputs = snap_dir / "outputs"
        if not snap_outputs.exists() and not snap_outputs.is_symlink():
            snap_outputs.symlink_to(main_outputs)
        strip = {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "UV_NO_SYNC", "UV_OFFLINE"}
        uv_env = {k: v for k, v in os.environ.items() if k not in strip}
        sync_cmd = ["uv", "sync", "--locked", "--package", package, "--no-dev"]
        if subprocess.run([*sync_cmd, "--offline"], cwd=snap_dir, env=uv_env).returncode != 0:
            subprocess.run(sync_cmd, cwd=snap_dir, env=uv_env, check=True)
        (snap_dir / ".ready").write_text(f"{full_sha}\n")
        return snap_dir, short_sha


def extract_run_dir(cmd, working_dir: Path):
    raw = None
    for i, arg in enumerate(cmd):
        if arg == "--run-dir" and i + 1 < len(cmd):
            raw = cmd[i + 1]
            break
        if arg.startswith("--run-dir="):
            raw = arg.split("=", 1)[1]
            break
    if not raw:
        return None
    p = Path(raw)
    return p if p.is_absolute() else (working_dir / p).resolve()


def main():
    proj = default_project()
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--project",
        default=proj,
        required=proj is None,
        help="Run:ai project and PVC directory name (default: RUNAI_PROJECT or ~/.runai/config.json)",
    )
    parser.add_argument("--name", default="mldev")
    parser.add_argument(
        "--training",
        action="store_true",
        help="Submit a standard training workload instead of a workspace",
    )
    parser.add_argument(
        "--image",
        required=True,
        help="Container image to run",
    )
    parser.add_argument(
        "--pvc",
        help="Existing PVC mounted at the project directory (default: exa-pvc-<project>)",
    )
    parser.add_argument("--ldap-user", required=True, help="LDAP login name")
    parser.add_argument(
        "--supplemental-groups",
        help="Comma-separated group IDs to add, for example 464412",
    )
    parser.add_argument(
        "--gpu-portion-request",
        help="GPU fraction between 0 and 1 (default: 0.2 for training, 0.0 for workspace)",
    )
    parser.add_argument(
        "--cpu-core-request",
        default="1.0",
        help="CPU cores to request (default: 1.0)",
    )
    parser.add_argument(
        "--cpu-memory-request",
        help="Memory request for a training workload, for example 16G",
    )
    parser.add_argument(
        "--node-pool",
        help="Run:ai node pool for a training workload",
    )
    parser.add_argument(
        "--working-dir",
        type=Path,
        help="Container working directory (default: snapshot dir or /scratch/<project>)",
    )
    parser.add_argument(
        "--snapshot",
        nargs="?",
        const="HEAD",
        metavar="REF",
        help="Isolated git snapshot + .venv at REF (default: HEAD for --training)",
    )
    parser.add_argument(
        "--snapshot-package",
        help="uv workspace package to sync in the snapshot .venv (required when snapshotting)",
    )
    parser.add_argument(
        "--no-snapshot",
        action="store_true",
        help="Disable automatic commit snapshot for --training",
    )
    parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Extra container environment variable (repeatable)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the runai command without submitting",
    )
    parser.add_argument(
        "--password",
        default=os.environ.get("RUNAI_SSH_PASSWORD"),
        help="SSH password (required for workspaces; or set RUNAI_SSH_PASSWORD)",
    )
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="Command to run as the LDAP user after -- (default: sleep infinity)",
    )
    args = parser.parse_args()
    if not args.pvc:
        args.pvc = f"exa-pvc-{args.project}"
    for item in args.env:
        if "=" not in item:
            parser.error(f"--env expects KEY=VALUE, got: {item}")
    if not args.training and not args.password:
        parser.error("--password (or RUNAI_SSH_PASSWORD) is required for workspaces")

    project_dir = f"/scratch/{args.project}"
    home_dir = f"{project_dir}/home/{args.ldap_user}"

    container_command = args.command
    if container_command[:1] == ["--"]:
        container_command = container_command[1:]
    if args.training and not container_command:
        parser.error("--training requires a command after --")

    snap_dir, git_sha = None, None
    snap_ref = args.snapshot if args.snapshot is not None else ("HEAD" if args.training and not args.no_snapshot else None)
    if snap_ref is not None and not args.no_snapshot:
        if not args.snapshot_package:
            parser.error("--snapshot-package is required when snapshotting (or pass --no-snapshot)")
        root = Path(
            subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip()
        ).resolve()
        snap_dir, git_sha = prepare_snapshot(
            root, Path(project_dir) / "projects" / ".snapshots", snap_ref, args.snapshot_package
        )
        working_dir = args.working_dir or snap_dir
    else:
        working_dir = args.working_dir or Path(project_dir)

    submit_command = (
        ["runai", "training", "standard", "submit"]
        if args.training
        else ["runai", "workspace", "submit"]
    )
    command = [
        *submit_command,
        args.name,
        "--project",
        args.project,
        "--image",
        args.image,
        "--existing-pvc",
        f"claimname={args.pvc},path={project_dir}",
        "--working-dir",
        str(working_dir),
        "--environment-variable",
        f"HOME={home_dir}",
        "--environment-variable",
        f"XDG_CONFIG_HOME={home_dir}/.config",
        "--environment-variable",
        f"XDG_CACHE_HOME={home_dir}/.cache",
        "--environment-variable",
        f"XDG_DATA_HOME={home_dir}/.local/share",
        "--environment-variable",
        f"XDG_STATE_HOME={home_dir}/.local/state",
        "--environment-variable",
        f"VSCODE_AGENT_FOLDER={home_dir}/.vscode-server",
        "--environment-variable",
        f"LDAP_USER={args.ldap_user}",
    ]
    if snap_dir is not None:
        command.extend(["--environment-variable", f"VIRTUAL_ENV={snap_dir / '.venv'}"])
    for item in args.env:
        command.extend(["--environment-variable", item])

    if args.training:
        command.extend([
            "--gpu-portion-request",
            args.gpu_portion_request or "0.2",
            "--cpu-core-request",
            args.cpu_core_request,
            "--restart-policy",
            "OnFailure",
        ])
        if args.cpu_memory_request:
            command.extend([
                "--cpu-memory-request",
                args.cpu_memory_request,
            ])
        if args.node_pool:
            command.extend(["--node-pools", args.node_pool])
    else:
        command.extend([
            "--environment-variable",
            f"SSH_PASSWORD={args.password}",
            "--gpu-portion-request",
            args.gpu_portion_request or "0.0",
            "--cpu-core-request",
            args.cpu_core_request,
            "--port",
            "service-type=ClusterIP,container=2222",
        ])

    if args.supplemental_groups:
        command.extend([
            "--supplemental-groups",
            args.supplemental_groups,
        ])

    command.extend(["--", *(container_command or ["sleep", "infinity"])])

    if args.dry_run:
        redacted = [
            "SSH_PASSWORD=<redacted>" if item.startswith("SSH_PASSWORD=") else item
            for item in command
        ]
        print(shlex.join(redacted))
        return

    subprocess.run(command, check=True)

    if args.training:
        run_dir = extract_run_dir(container_command, working_dir)
        if run_dir is not None:
            run_dir.mkdir(parents=True, exist_ok=True)
            meta = {
                "workload": args.name,
                "project": args.project,
                "working_dir": str(working_dir),
                "snapshot": str(snap_dir) if snap_dir else None,
                "git_sha": git_sha,
                "gpu": float(args.gpu_portion_request or "0.2"),
                "submitted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            tmp = run_dir / "cluster_job.json.tmp"
            tmp.write_text(json.dumps(meta, indent=2) + "\n")
            os.replace(tmp, run_dir / "cluster_job.json")
        summary = {"workload": args.name, "project": args.project, "working_dir": str(working_dir)}
        if snap_dir is not None:
            summary["snapshot"] = str(snap_dir)
            summary["git_sha"] = git_sha
        if run_dir is not None:
            summary["run_dir"] = str(run_dir)
        print(json.dumps(summary))
        return

    time.sleep(5)  # Wait for the workload to start
    print(
        f"Run the following to set up a port-forward to the workload:\n\n"
        f"runai workspace port-forward {args.name} \\\n  --project {args.project} \\\n  --port 2222:2222 \\\n  --address 127.0.0.1\n"
    )


if __name__ == "__main__":
    main()

