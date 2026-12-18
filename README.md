# runai-template

Scripts for running interactive dev containers and batch training jobs on a Run:ai cluster, with SSH access through port forwarding. The container picks up the identity the cluster assigns, keeps your home directory on a persistent volume, and runs sshd alongside your workload so VS Code can connect to it.

## Layout

```
scripts/cluster/
├── Dockerfile                  Dev image: PyTorch base, sshd, uv, dev tools
├── entrypoint.sh               Serves your cluster identity, starts sshd, forwards SIGTERM
├── docker_build_publish.py     Builds and optionally pushes the image
├── runai_submit.py             Submits a workspace or an isolated training job
└── runai_monitor.py            Monitors Run:ai status, curves, and crash logs
```

## Prerequisites

- The `runai` CLI, installed and authenticated (`runai login`). Ask your cluster admin for access to a project.
- A Run:ai project with an existing PVC that will hold your data and home directory.
- Docker, if you want to build and publish the image.
- A username of your choice for the container account.

## The image

All examples use my prebuilt image [`arashsm79/mlruntime:latest`](https://hub.docker.com/r/arashsm79/mlruntime). It is NVIDIA's PyTorch image with sshd, uv, and a pile of dev tools installed, so it works with these scripts out of the box. You do not need to build anything to use them.

If you want your own image instead, build and publish it with:

```
uv run scripts/cluster/docker_build_publish.py \
    --image docker.io/yourname/mlruntime \
    --tag latest \
    --push
```

You can point at any registry your cluster can pull from. The base image tag lives at the top of the Dockerfile, so swap it there if you need a different CUDA or PyTorch version. Any image built from this Dockerfile works with the submit script; a random image without the entrypoint will not set up SSH.

## Set up your identity

Run:ai runs the container as the UID and GID it assigns you, so there are no numbers to look up. The submit script takes the same flags every time:

- `--ldap-user`: your login name inside the container (can be whatever you want)
- `--password`: the SSH password

The entrypoint never needs root: it serves an account for the UID it is already running as in pod-local `/tmp/.nss`, mounts your home at `/scratch/<project>/home/<ldap-user>` on the PVC, and generates SSH host keys that persist on the PVC so they survive across jobs. Because it runs unprivileged, there is no `sudo` inside the container and files you create carry the group the cluster assigned you. Do not pass `--supplemental-groups` on clusters enforcing `uidGidSource=fromIdpToken` (your IdP groups, including `464412`, are already injected). Headless `--training` jobs skip `sshd` and need no `--password`. Avoid secrets in `--env`/`--password` because Run:ai records submit flags in pod annotations; prefer `~/.ssh/authorized_keys` for workspaces.

## Launch an interactive workspace

A workspace is a long-running pod with no GPU by default, meant for developing in VS Code. Here is the same job with every available flag spelled out:

```
uv run scripts/cluster/runai_submit.py \
    --name mldev \
    --project myproject \
    --pvc myproject-pvc \
    --image docker.io/arashsm79/mlruntime:latest \
    --ldap-user yourusername \
    --supplemental-groups 464412 \
    --gpu-portion-request 0.1 \
    --cpu-core-request 1.0 \
    --password "yourpassword"
```

Every parameter the script accepts:

| Flag | Default | Meaning |
|------|---------|---------|
| `--project` | `RUNAI_PROJECT` or `~/.runai/config.json` | Run:ai project name. The PVC is also mounted at `/scratch/<project>` |
| `--name` | `mldev` | Workload name. Use a unique name per job |
| `--training` | off | Submit a headless, resumable training workload (snapshots `HEAD` by default). Requires a command after `--` |
| `--image` | required | Container image to run |
| `--pvc` | `exa-pvc-<project>` | Existing PVC name to mount |
| `--ldap-user` | required | Login name served inside the container |
| `--supplemental-groups` | none | Comma-separated group IDs (omit on `fromIdpToken` clusters) |
| `--gpu-portion-request` | `0.0` workspace, `0.2` training | GPU fraction between 0 and 1 |
| `--cpu-core-request` | `1.0` | CPU cores to request |
| `--cpu-memory-request` | none | Memory request, for example `16G`. Training only |
| `--node-pool` | none | Node pool to schedule on. Training only |
| `--working-dir` | snapshot dir or `/scratch/<project>` | Container working directory |
| `--snapshot [REF]` | `HEAD` for `--training` | Isolated git clone + `.venv` under `/scratch/<project>/projects/.snapshots/` |
| `--snapshot-package` | required when snapshotting | Workspace package passed to `uv sync --package` |
| `--no-snapshot` | off | Disable automatic commit snapshot for `--training` |
| `--env KEY=VALUE` | none | Extra container environment variable (repeatable) |
| `--dry-run` | off | Print the `runai` command without submitting |
| `--password` | `RUNAI_SSH_PASSWORD` | SSH password (workspaces only) |
| `-- <command>` | `sleep infinity` | Command to run inside the container |

## Open a shell in the workspace

`runai workspace exec` gives you a shell without port forwarding:

```
runai workspace exec mldev \
    --project myproject \
    --tty --stdin -- \
    /bin/bash -c 'exec "/tmp/.nss/shell" -l'
```

Keep the single quotes so nothing expands locally. The exec process does not inherit the nss_wrapper environment from the entrypoint, so a plain `/bin/bash` cannot resolve the account the entrypoint serves. `/tmp/.nss/shell` re-applies it, which makes the username resolve in the prompt, `whoami`, and shells such as fish.

## Port forward

The script prints the port-forward command. After a couple minutes, run it in a second terminal and leave it running:
This might be a bit finicky. If the SSH connection doesn't work, stop the port forward and rerun it again.

```
runai workspace port-forward mldev \
    --project myproject \
    --port 2222:2222 \
    --address 127.0.0.1
```

## Connect with VS Code

Install the Remote-SSH extension, then add this to `~/.ssh/config`:

```
Host runai-dev
    HostName 127.0.0.1
    Port 2222
    User you
```

With the port-forward running, open the command palette, run `Remote-SSH: Connect to Host`, pick `runai-dev`, and enter your SSH password. VS Code installs its server into `.vscode-server` under your persistent home, so the second connect is fast and survives pod restarts.

From the integrated terminal you are inside the container as your cluster user, on the PVC. Anything you install with `uv` or `pip` persists in your home directory.

## Launch a training job

Add `--training` and a command after `--`. By default it snapshots `HEAD` into `/scratch/<project>/projects/.snapshots/<repo>-<sha>` with its own `.venv` (and symlinks `outputs/` back to the main repo), so you can keep editing the main repo while jobs train or resume without `code_hash` mismatches. Commit first before using `--snapshot` on `HEAD`, or pass an explicit commit such as `--snapshot 4cff9eb`.

Training jobs submit headless with `OnFailure` restart. `entrypoint.sh` forwards `SIGTERM` to your process so `corpusmotus` saves a checkpoint and exits `143` for resume. Pass `--set logging.auto_resume=true` for configs like `reach_ppo.yaml` that disable it by default. Any command works after `--` (`uv run ...` uses the snapshot `.venv` without re-syncing):

```
uv run scripts/cluster/runai_submit.py \
    --training \
    --name reach-ppo-s0 \
    --image docker.io/arashsm79/mlruntime:0.0.7 \
    --ldap-user yourusername \
    --snapshot-package corpusmotus \
    --gpu-portion-request 0.2 \
    --cpu-core-request 2.0 \
    --cpu-memory-request 16G \
    -- \
    uv run corpusmotus train \
    --config packages/corpusmotus/configs/reach_ppo.yaml \
    --run-dir outputs/reach_ppo_s0 \
    --set logging.auto_resume=true
```

## Monitor and control jobs

Use `runai_monitor.py` so agents inspect compact summaries instead of raw `metrics.jsonl` files:

```
python3 scripts/cluster/runai_monitor.py status
python3 scripts/cluster/runai_monitor.py status outputs/reach_ppo_s0 --json
python3 scripts/cluster/runai_monitor.py curves outputs/reach_ppo_s0 --points 12
python3 scripts/cluster/runai_monitor.py logs reach-ppo-s0 --tail 80
```

When a pod enters `CrashLoopBackOff`, Run:ai reports `phase=Initializing` and plain `runai training standard logs <name>` fails without `--previous`; `runai_monitor.py logs` retries with `--previous` for you.

For graceful early stopping, run `touch outputs/reach_ppo_s0/STOP` (delete `STOP` before resuming that run later). Use `runai training standard suspend|resume|delete <name>` to pause, resume, or clean up workloads, and delete unused directories under `/scratch/<project>/projects/.snapshots/` once jobs finish.

## Submit a bunch of training jobs

A shell loop is all you need for a sweep. Jobs submitted from the same commit share one locked snapshot and `.venv`; only the job name, seed, and `--run-dir` change:

```
for i in 0 1 2; do
    uv run scripts/cluster/runai_submit.py \
        --training \
        --name reach-ppo-s$i \
        --image docker.io/arashsm79/mlruntime:0.0.7 \
        --ldap-user yourusername \
        --snapshot-package corpusmotus \
        --gpu-portion-request 0.2 \
        --cpu-core-request 2.0 \
        --cpu-memory-request 16G \
        -- \
        uv run corpusmotus train \
        --config packages/corpusmotus/configs/reach_ppo.yaml \
        --run-dir outputs/reach_ppo_s$i \
        --set seed=$i \
        --set logging.auto_resume=true
done
```


