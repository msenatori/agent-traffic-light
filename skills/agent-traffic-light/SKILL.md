---
name: agent-traffic-light
description: Check Capacity before an authorized supervised agent launch on an explicitly configured Linux target, explain why an agent cannot launch, request or cancel a FIFO turn, and claim one short-lived reservation per launch. Also use for check-only requests on that target.
---

# Agent traffic light

## Confirm scope

Use only the authorized connection to the requested target. Keep its private configuration outside the checkout. Require an independently configured CAP_TARGET (exact `hostname` output), CAP_DIR (absolute trusted Capacity checkout), CAP_DATA (absolute data mount), CAP_UUID (expected filesystem UUID), and CAP_STATE (pre-agreed existing absolute state directory under CAP_DATA). All participating supervisors must use the same account, directory and policy. Never infer these from the current mount or use a checkout-specific substitute. CAP_LABEL is display text.

If the requested host, launch destination, connection, shared state or policy is ambiguous, report unknown and stop. Never switch hosts, use the root filesystem as fallback, elevate privileges, tune thresholds to pass, or assume permission to launch.

## Check once on the target

Verify the actual launch workspace is on the agreed disk too. Set CAP_WORKSPACE privately to its existing absolute path. Run this in the target shell with the configured variables exported.

```sh
(
    set -eu
    test "$(hostname)" = "${CAP_TARGET:?}"
    case "${CAP_DIR:?}" in /*) ;; *) exit 3 ;; esac
    cd "$CAP_DIR"
    test "$(stat -c %d .)" != "$(stat -c %d /)"
    for path in "${CAP_DATA:?}" "$(pwd -P)" "${CAP_STATE:?}" "${CAP_WORKSPACE:?}"
    do
        case "$path" in /*) ;; *) exit 3 ;; esac
        test -d "$path"
        test "$(findmnt -n -o UUID -T "$path")" = "${CAP_UUID:?}"
    done
    python3 -B capacity.py check --json
)
```

If a shell guard fails, identify the failing check as unknown (target mismatch, missing setting or unverified mount). Never include private paths. For CLI results report the status, stable reason_codes, observed values, thresholds from reasons, and next_step. For example, “wait · resource_pressure · CPU 94% reached the 90% wait threshold. Defer or request a turn.” Match exit code and JSON status. Use the measured value and threshold when available. Treat missing, malformed, mismatched or expired results as unknown. Never print a reservation response.

| Result | Action |
|---|---|
| 0 go | Explain that required readings and slot count are within limits. Stop for a check-only request. |
| 1 limit | Cite the limiting metric or occupied slots and stop. |
| 2 wait | Cite the critical threshold and stop. |
| 3 unknown | Identify the failed check, stale sample or unavailable data and stop. |

Never poll, retry automatically or bypass a non-go decision. A check grants no slot. A later request needs a fresh decision.

## Request a turn

Only on explicit request, run the target guards and check once. For resource_pressure, slot_contention or queue_contention, offer a turn or enqueue when requested. A user may explicitly request a turn even when capacity is free. Never enqueue after unknown, lock failure, configuration failure or missing metrics. A turn gives no launch permission.

Use the same trusted supervisor on the target, with a private capability store across requests. If it cannot keep secrets, report that limitation and stop. Keep one random request key per pending intent. Do not print raw replies or put credentials in prompts, shell arguments, logs, source files or worker messages.

```python
import secrets
import capacity

request_key = secrets.token_hex(16)  # Generate once, before first submission.
reply = capacity.run("enqueue", ttl=300, token=request_key)
ticket = reply.pop("ticket", None)
```

Keep the ticket privately. Reusing the same request key while pending returns the same ticket without extending expiry. Never resubmit a finished request. Without a ticket, report the reason and stop. With a ticket, report position, queue size and seconds until expiry. Give no start time. The queue holds at most 32 turns.

On an explicit later request, repeat target guards and call `capacity.run("status", token=ticket)` once or `capacity.run("cancel", token=ticket)` to withdraw. Confirm cancellation only on `cancelled=True`. Status is a position snapshot. Position 1 still requires claim. No daemon, notifications, polling, automatic launch or renewal. Expiry, cancellation or reboot removes the turn. Stop on ticket_inactive.

## Reserve and supervise

For each separately authorized launch, use claim with the private ticket if queued. Never fall back to direct reserve on a denied claim. Direct reserve is available only with an empty queue. Repeat the target and path guards immediately before reserving in the same trusted target context. Use the existing CLI's Python entry point from CAP_DIR with Python 3.11+ and bytecode disabled. Keep the supervisor alive until the worker reaches a terminal outcome. If private in-memory handling or completion supervision is unavailable, stop before reserving.

The following integration pattern expects a trusted zero-argument callback that launches exactly one worker and blocks for completion, or raises on definite launch failure. A dispatch acknowledgement is insufficient. Never send the token to a worker, argument list, environment, transcript, log or file. Disable tracing and local-variable dumps.

```python
import capacity

def supervise(launch_and_wait, ttl=120, *, ticket=None):
    if type(ttl) is not int or not 1 <= ttl <= 3600:
        return "unknown", ["invalid TTL"]
    started = capacity.clock()
    action = "claim" if ticket is not None else "reserve"
    report = capacity.run(action, ttl=ttl, token=ticket)
    token = report.pop("token", None)
    if not token:
        if report.get("status") in ("limit", "wait", "unknown"):
            return report["status"], [*report["reason_codes"], *report.get("observed", []),
                                      *report["reasons"], report["next_step"]]
        return "unknown", ["missing reservation"]
    try:
        elapsed = capacity.clock() - started
        if (report.get("status") != "go" or report.get("ttl_s") != ttl
                or not 0 <= report["age_s"] < report["max_age_s"]
                or not 0 <= elapsed < min(ttl, report["max_age_s"])):
            return "unknown", ["invalid or expired reservation"]
        launch_and_wait()
        return "go", ["within limits at launch"]
    finally:
        result = capacity.run("release", token=token)
        if result.get("released") is not True:
            raise RuntimeError("Release unconfirmed or lease expired")
```

For an authorized head ticket, call claim directly after the target guards. The general check reports queue contention even to the head. Claim performs its own fresh preflight under the lock and atomically exchanges the head ticket for a lease on go. A pressure denial keeps the ticket until expiry. Never use an earlier go to override a refusal. Report launch failure separately from admission. Release immediately on definite launch failure and after supervised completion, including worker failure. If supervision is lost, report uncertainty, avoid duplicate launches and let the lease expire if cleanup is impossible. Report unconfirmed release and stop.

Choose a TTL covering expected supervision, including startup. The default is 120 seconds and the maximum is 3600 seconds. There is no renewal. Expiry or reboot frees the slot even if work continues. Decline tasks requiring guaranteed coverage beyond that window. Reservations coordinate cooperating launchers only. They cannot enforce host capacity or stop running work.
