# Agent Traffic Light

Check Linux host capacity before launching an agent. The human CLI, JSON CLI and read-only dashboard use the same evaluator. Launchers can coordinate with short-lived reservations.

![Dashboard in a browser with synthetic metrics](dashboard.png)

## Setup

Use Python 3.11+ with the standard library, util-linux `findmnt`, Linux procfs with PSI, and a local filesystem with a UUID and directory lock support. Hardware temperature sensors are optional.

Run the commands from the project directory on the data disk. Replace the sample path and UUID with trusted values. Get the UUID independently from the expected disk inventory. Reading it from the current mount at startup would accept a misplaced mount.

```sh
export CAP_DATA=/path/to/data
export CAP_UUID='expected-filesystem-uuid'
export CAP_STATE=/path/to/data/shared-state
export CAP_LABEL=Local

for path in "$CAP_DATA" "$(pwd -P)" "$CAP_STATE"
do
    test "$(findmnt -n -o UUID -T "$path")" = "$CAP_UUID" || exit 1
done
python3 -B capacity.py check
python3 -B capacity.py check --json
```

All three UUIDs must match. Use an existing trusted directory under CAP_DATA for CAP_STATE. Set it to the same absolute path for all participants running as the same user, including launchers in separate checkouts. The operator selects the expected NVMe filesystem. CAP_ROOT defaults to `/`.

## Decisions

| Exit | Status | Action |
|---|---|---|
| 0 | go | Request a reservation |
| 1 | limit | Avoid additional launches |
| 2 | wait | Wait for pressure to drop |
| 3 | unknown | Check configuration, mount, lock and data freshness |

The most restrictive result wins. Thresholds include equality and use unrounded measurements. JSON includes reasons, sample start in UTC, age, thresholds and metrics. Reject stale or invalid results. CAP_MAX_AGE defaults to 10 seconds and accepts 1 to 3600 seconds.

Each threshold pair specifies limit and wait. Override individual keys as needed. These defaults are starting points.

```sh
export CAP_THRESHOLDS='{"cpu":[70,90],"ram":[6,3],"psi_cpu":[10,25],"psi_memory":[1,5],"psi_io":[5,15],"root":[20,8],"data":[40,15],"thermal":[80,90],"slots":[1,2]}'
```

- CPU busy measures aggregate activity over about 350 ms, excluding idle and iowait. PSI reports `some avg10` percentages.
- Available RAM uses MemAvailable. RAM and free disk space use GiB. Lower values indicate less capacity.
- Temperature uses the highest identified k10temp Tctl or coretemp Package id reading in °C. Tctl may include a control offset. Missing temperature appears as unavailable and does not block admission.
- Host measurements cannot predict future demand or account for individual container quotas.

## Agent traffic light skill

Open [skills/agent-traffic-light/SKILL.md](skills/agent-traffic-light/SKILL.md) directly in a skill-aware agent or point its project-local skill loader at the containing folder. No global installation is required. The skill uses this checkout's capacity.py on the target.

Keep the setup variables above in a private target environment outside the repository. Also export CAP_TARGET with the independently known Linux hostname, CAP_DIR with the absolute checkout path and CAP_WORKSPACE with the actual launch directory. Agree on one existing CAP_STATE, account and threshold policy across launchers. Verify the authorized connection before running the skill's guarded check.

For a read-only trial, ask “Use agent-traffic-light on the configured target. Check once, explain the result and stop.” For an already authorized launch, ask “Use agent-traffic-light before each supervised launch on the configured target. Stop on any non-go result and release after completion or launch failure.”

## Cooperative reservations

Use the [in-memory supervisor example](skills/agent-traffic-light/SKILL.md#reserve-and-supervise) with an approved blocking launcher. It calls the same reserve and release operations as the CLI while keeping tokens out of terminal output and process arguments. Standalone reserve prints a private token. Do not run it in an agent transcript. Checks and the dashboard are read-only. Slots counts active reservations before the request. The default admits one concurrent reservation.

A read-only check samples before locking. Claim, reserve and new turn requests sample under a nonblocking directory flock. It verifies freshness, evaluates and atomically replaces `.capacity.json` under that lock. Contention returns unknown. Reservations expire on release, reboot or after the specified TTL of 1 to 3600 seconds using the boot clock. Expired records are ignored until the next write. There is no automatic renewal or enforcement against unrelated processes. Leave the state file untouched while in use.

## Requesting a turn

Ask the skill “Explain why this launch is blocked and request one turn if it is a capacity wait.” Later ask for position, cancellation, or a supervised claim. A check only explains capacity. No command starts a worker. See the [private supervisor workflow](skills/agent-traffic-light/SKILL.md#request-a-turn).

Use the CLI from an authorized supervisor that pipes private input via stdin and captures stdout in memory. Never echo these responses into chat or logs. Each input is one line of 32 lowercase hexadecimal characters. Generate a request key privately with Python's `secrets.token_hex(16)` once per intent. Store it and the returned ticket privately until completion.

| Command after `python3 -B capacity.py` | Private input | Result |
|---|---|---|
| `enqueue --stdin --ttl 300 --json` | request key | ticket, position and remaining lifetime on acceptance |
| `status --stdin --json` | ticket | position only, no reservation |
| `cancel --stdin --json` | ticket | cancelled on success |
| `claim --stdin --ttl 120 --json` | ticket | lease token only after successful head admission |
| `reserve --ttl 120 --json` | none | lease token only if no pending turns and capacity permits |
| `release --stdin --json` | lease token | released on success |

Queue replies use wait (exit 2) even for an accepted turn or head position. Check for a ticket to confirm acceptance. Successful cancellation and release exit 0. Only a fresh go with a lease token admits a launch. The queue holds 32 pending turns in arrival order under the directory lock. An active request key always returns the same ticket and original expiry. After removal a submission creates a new turn. Both ticket and reservation TTLs default to 120 seconds and accept 1–3600. Position is one-based. Remaining lifetime is not an ETA. An abandoned head blocks until expiry, even if a later ticket expires first. Expired turns and leases are ignored on access and pruned on writes. Reboot invalidates both.

The JSON fields `reason_codes`, `reasons`, `observed` (when measured) and `next_step` explain admission. For example, CPU at 94% with a wait threshold of 90% gives `resource_pressure`. A head claim takes a fresh sample and converts the ticket to a lease in one atomic state replacement. A pressure denial preserves the turn until expiry. A non-head claim returns its position. Never bypass the queue with another state directory.

| Reason codes | Response |
|---|---|
| resource_pressure, slot_contention, queue_contention | Defer or explicitly request a turn |
| queued, claim_required | Keep the ticket private and claim only at the head |
| queue_full, lock_busy | Defer without polling |
| ticket_inactive | Stop and confirm whether the turn ended |
| metrics_stale, metrics_unavailable | Restore fresh readings before requesting a turn |
| mount_unavailable, mount_mismatch, target_mismatch | Verify the configured host, paths and expected disk |
| configuration, invalid_request, state_unavailable | Correct configuration, input or state access before continuing |

Use the same queue-aware version across all participating launchers. Older writers can discard queue data. This coordinates trusted participants on one host. There is no automatic retry, notification, guaranteed start, or enforcement against other processes. A lost response after committing a claim may leave a reservation until expiry. Never assume a launch succeeded or retry it blindly.

## Dashboard and macOS SSH test

On Linux, with the environment above, run the foreground server.

```sh
python3 -B capacity.py serve --port 18787
```

On the Mac, replace the SSH destination with an authorized login. Leave this terminal open. The local port differs from the remote one to avoid confusion with automatic forwarding.

```sh
ssh -o ExitOnForwardFailure=yes -N -L 127.0.0.1:28787:127.0.0.1:18787 user@server
```

In a second Mac terminal, check the API and open the dashboard.

```sh
curl -fsS http://127.0.0.1:28787/api
open http://127.0.0.1:28787/
```

Check that all nine cards appear and that the UTC timestamp advances after a few seconds. The API and SVG take independent samples. Press Ctrl+C in the SSH terminal and check that the page changes to UNKNOWN. Close the tab and press Ctrl+C in the Linux server terminal. The server listens only on IPv4 loopback without authentication. Local users can read metrics. Keep it off public proxies.

## Tests and screenshot reproduction

Run `python3 -B -m unittest -v` from the project directory. Tests use simulated mounts and readings and temporary directories under the project.

To reproduce the screenshot, stop the live server first. Run this fixture on Linux instead. It always returns the same synthetic report, including a fixed timestamp. Never use it for admission.

```sh
python3 -B -c 'from test_capacity import dashboard, demo_report; dashboard.serve(18787, demo_report)'
```

Use the SSH commands above or, in an Orca workspace with desktop loopback forwarding, run the following in a second Linux terminal. The screenshot should show Demo, LIMIT and 6.25% I/O pressure. Stop the fixture with Ctrl+C when done. The [SVG example](example.svg) uses the same data.

```sh
page=$(orca tab create --url http://127.0.0.1:18787/ --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["result"]["browserPageId"])')
orca viewport --page "$page" --width 1080 --height 680
orca wait --page "$page" --text Demo
orca screenshot --page "$page" --json
orca tab close --page "$page"
```

## License

[MIT](LICENSE) · Copyright (c) 2026 Marcos Senatori
