# Reproduce the Gen AI Tracing Recovery Tests

This runbook repeats the tests against an **already provisioned** cluster and tracing-enabled
playground. It does not install the fix, reconstruct experiments, or provision embedding models.
Read [the summary](gen-ai-tracing-recovery-summary.md) before starting.

## 1. Obtain Approval and Verify Prerequisites

Obtain explicit approval for shared monitoring/MLflow outages and one intentional BFF cold start.
Do not interpret permission to inspect a cluster as permission to run these tests.

Required tools: `oc`, Python 3, Bash, and an authenticated cluster session with permission to inspect
resources, patch DSCI/MLflow settings, and evict the BFF Pod. Use the existing login; never print or
persist `oc whoami --show-token`. Keep certificate verification enabled.

Original target and required setup:

- API: an explicitly approved HTTPS cluster server, configured as `TRACING_TEST_API_SERVER`.
- DSCI: `default-dsci`; monitoring Managed in `redhat-ods-monitoring`.
- MLflow CR: cluster-scoped `mlflow`; Available, one replica; Deployment `mlflow` in
  `redhat-ods-applications` with `Recreate` strategy. Preserve its SQLite PVC/data.
- BFF Deployment: `redhat-ods-applications/gen-ai-ui`; HTTPS Service `odh-dashboard-gen-ai-ui:8143`.
- Existing OGXServer: `tracing/lsd-genai-playground`, dashboard-managed, Ready, tracing enabled.
- Dedicated collector: `redhat-ods-monitoring/gen-ai-trace-collector`; retain its route metadata and
  Service. Existing playgrounds target that namespace/address.
- Workspace `tracing`, experiment `1`, active, named `Gen AI studio Playground`.
- MaaS model `publishers/tracing/models/gemini-proxy`, subscription `gemini-subscription`, with working
  Gemini 2.5 Flash-Lite inference. Do not change credentials or reinstall the playground.

The verified image is:

```text
quay.io/johnh/odh-mod-arch-gen-ai@sha256:be1f8582e0149538bf6c9c1ec57819089e9aa2ed8d8c92053df0cd1c11be5f2f
```

Confirm the BFF's desired image and running container digest match before testing. The recorded
source HEAD alone did not contain the complete recovery draft. If another build is used, record its
provenance and review/update the cold-start image guard deliberately; do not silently deploy an older
image or remove the guard.

Check context and named-workload authorization without exposing credentials:

```bash
oc whoami --show-server
oc config current-context
oc auth can-i get ogxservers.ogx.io/lsd-genai-playground -n tracing \
  --as=system:serviceaccount:redhat-ods-applications:odh-dashboard-gen-ai
```

The permission check must say `yes`. Do not silently grant broader permissions if it fails. The
original tests used a separate narrow development ClusterRole/Binding because the dashboard operator
reconciled away a manual edit to its owned role. Review the existing setup notes if MaaS discovery is
broken; do not blindly reapply historical policy backups with stale embedding-model references.

## 2. Prepare a Fresh Run Directory

Do not run helpers directly in the archived evidence directories or copy their snapshots into a new
run. Existing Pod UIDs, collector generations, resource versions, and test records are historical.

```bash
set -euo pipefail
umask 077
# Start in this spike's directory in your own odh-spikes checkout.
SPIKE="$(pwd)"
test -f "$SPIKE/helpers/outages.py"
mkdir -p "$HOME/.local/state/odh-dashboard"
RUN="$(mktemp -d "$HOME/.local/state/odh-dashboard/tracing-retest.XXXXXX")"
mkdir "$RUN/cold-start"
cp "$SPIKE/helpers/"*.py "$RUN/"
cp "$SPIKE/helpers/cold-start/cold_start.py" "$RUN/cold-start/"
cp "$SPIKE/helpers/probe.py" "$RUN/cold-start/probe.py"
printf 'Record this run directory: %s\n' "$RUN"
```

Configure the approved target in the same shell. The placeholders below must be replaced after
reviewing live metadata; do not commit actual cluster addresses/UIDs or put them in tracked env files.

```bash
export TRACING_TEST_API_SERVER='https://api.<approved-cluster>:6443'
export TRACING_TEST_DSCI_UID='<approved default-dsci UID>'
export TRACING_TEST_MLFLOW_UID='<approved MLflow CR UID>'
export TRACING_TEST_MONITOR_NS_UID='<approved redhat-ods-monitoring namespace UID>'
export TRACING_TEST_PROJECT_UID='<approved tracing namespace UID>'
```

Read the UIDs with `oc get <kind> <name> -o jsonpath='{.metadata.uid}'` only after verifying the current
API matches the approved target. The helpers fail closed if configuration is missing or identities
differ. Keep variables in the same shell, or re-export them in subsequent tool calls. Do not weaken
identity checks or broadly replace namespaces. Review the image guard as well; probe URLs, workspace,
model, subscription, experiment ID, and required span names remain target-specific.

The helpers obtain runtime credentials and use service CA verification through local port-forwards.
Ports `18443` and `18444` must be free. Do not use `--insecure-skip-tls-verify` to bypass errors.

## 3. Establish the Baseline

```bash
python3 "$RUN/outages.py" snapshot > "$RUN/snapshot.json"
python3 "$RUN/probe.py" --label baseline | tee "$RUN/baseline.jsonl"
```

Require HTTP 201, completed inference, output `tracing-recovery-ok`, and an exact MLflow trace lookup
using the response's `metrics.trace_id`. Require state `OK`, experiment `1`, at least five spans,
`POST /v1/responses`, and the actual `chat publishers/tracing/models/gemini-proxy` span. A partial
BFF-only trace or a span named only `...chat/completions` is insufficient; allow export batching to
complete within the probe's polling window.

Record the image, Pod UIDs/restarts, collector CR/Service identities, namespace, endpoint, routing
experiment, and PVC/PV identities. The snapshot captures the dependency configuration and identity
baseline. Stop if the baseline does not pass; successful inference alone is not tracing proof.

## 4. Monitoring Removal and Recovery

```bash
python3 "$RUN/outages.py" cycle-monitoring 2>&1 | tee "$RUN/monitoring-cycle.log"
python3 "$RUN/probe.py" --label after-monitoring | tee "$RUN/after-monitoring.jsonl"
```

The helper sets monitoring Managed -> Removed, verifies the platform collector is absent and the
BFF withdraws its tracing manager, then restores Managed in `finally`. It waits for background
reinitialization and the operator-managed gen-ai collector rollout with the new platform UID marker.

Require a fresh complete trace in the original experiment. The BFF/playground UIDs and restart counts
must match the baseline. The gen-ai collector Pod may change automatically; the collector CR/Service
and original namespace/endpoint must remain. Do not count a manually restarted collector as an
automatic recovery pass.

## 5. MLflow Service Outage and Recovery

```bash
python3 "$RUN/mlflow_outage.py" 2>&1 | tee "$RUN/mlflow-cycle.log"
python3 "$RUN/probe.py" --label after-mlflow | tee "$RUN/after-mlflow.jsonl"
```

The CRD requires replicas >= 1. Do not attempt zero-replica CR scaling or delete the MLflow CR/PVC.
The helper verifies `Recreate`, adds a unique unmatched node-selector key, waits for Available=False,
zero ready replicas/endpoints, and holds this state for at least 45 seconds. It restores only its
selector key in `finally`, then waits for MLflow availability.

Require another fresh complete trace. The BFF/playground must not restart. The dedicated collector
should not roll for this readiness-only MLflow interruption. Preserve the MLflow CR/Service/PVC and
restore the original specification, without changing storage ownership or suspending its operator.

## 6. Cold Start Before Dependency Availability

Run this **last**: it intentionally changes the BFF Pod UID, invalidating the earlier service-outage
identity baseline. Never reuse that stale baseline for another outage cycle afterward.

```bash
python3 "$RUN/cold-start/cold_start.py" 2>&1 | tee "$RUN/cold-start/cold-start.log"
python3 "$RUN/cold-start/probe.py" --label after-cold-start \
  | tee "$RUN/cold-start/after-recovery.jsonl"
```

The helper performs these steps:

1. Make MLflow unavailable and remove monitoring; verify both are unavailable before BFF startup.
2. Evict exactly the old BFF Pod using UID/resourceVersion preconditions and respecting disruption
   budgets. Its existing ReplicaSet starts the same verified image.
3. Require the replacement to become Ready with zero container restarts while both dependencies
   remain down. Require `OTel config manager not initialized, retrying in background`.
4. Hold both down for at least 35 more seconds; restore monitoring first.
5. After the platform collector is Ready, keep MLflow down for another 35-second observation window.
   Require that the tracing manager still has not initialized.
6. Restore MLflow in `finally`, then require the same BFF Pod/process to log
   `OTel config manager initialized after background retry` and reconcile its route.
7. Wait for the automatic collector identity rollout; verify restored settings and preserved
   playground/storage/collector CR/Service identities. The probe must then verify a fresh full trace.

There is exactly one intentional BFF replacement, not a second restart to force recovery. The
playground must never restart. Preserve existing MLflow and route metadata: this is not a blank-cluster
installation before the MLflow CR/URL exists.

## 7. Final Preservation and Healthy-State Check

```bash
python3 "$RUN/outages.py" status > "$RUN/healthy-before.json"
sleep 65
python3 "$RUN/outages.py" status > "$RUN/healthy-after.json"
```

Compare and save a final verdict:

- Across that window, gen-ai collector `uid`, `generation`, `resourceVersion`, and `specHash` stay
  unchanged. No continued healthy reconciliation writes or duplicate routes.
- Playground UID and restart counts match the initial snapshot; all recorded PVC/PV identities match.
- The BFF UID matches the **replacement** recorded in `cold-start/recovery.json`, with zero container
  restarts since that cold start. Its UID is expected to differ from the original snapshot.
- Monitoring spec and MLflow spec match their originals in `snapshot.json`. Inspect the live CRs to
  compare full specs, not just availability. No temporary selector remains.
- Original collector CR/Service identities, namespace, endpoint, workspace and experiment are
  preserved. Old and new trace IDs remain retrievable after the MLflow restarts.
- Both dependencies and the collector are ready; the verified BFF image remains installed.

Keep failed and incomplete attempts alongside successful results with explicit labels. Record actual
trace IDs, UTC times, identity comparisons, and what was unavailable/recreated. Do not substitute the
example trace IDs/generations in this spike for new evidence.

## Failure Handling and Emergency Restoration

Stop after a failed helper/probe; do not proceed to the next outage or restart the BFF/playground to
make the result pass. Save resource conditions/events, collector export errors, BFF retry logs, exact
failed trace ID, and Pod/PVC identities. Never dump tokens, Secrets, or Google credentials.

Normal failures/signals trigger guarded restoration in `finally`. SIGKILL, host loss, or restoration
errors can bypass it. If restoration is incomplete:

- Confirm the same cluster and resource UIDs. Restore monitoring with
  `python3 "$RUN/outages.py" restore-monitoring` only if this run changed it.
- For MLflow, inspect the new run's `mlflow-outage-before-*.json` or `cold-start/before.json` for the
  exact outage key/value and original selector. Verify the live MLflow UID and current value.
- Use a narrow JSON Patch with UID, resourceVersion, and selector-value `test` operations, then remove
  only this run's key. Escape `/` as `~1` in the JSON Pointer. Remove the whole nodeSelector only when
  it contains just this key and the original field was absent. Preserve any concurrent unrelated keys.
- Wait for MLflow Available=True and ready endpoints, then verify fresh tracing and storage. Restoring
  flags alone is not proof of recovery. If identity guards fail, investigate rather than force apply.

Do not run archived deployment/image rollback scripts as recovery. Do not apply old full-object
snapshots, recreate experiments, alter PVC ownership, migrate the collector namespace, or reintroduce
stale MaaS references. Leave the fixed image installed unless the user separately requests rollback.

## Optional Automated Checks

Run the commands in the summary from a separate `odh-dashboard` checkout **containing the recovery
changes and regression tests**. Bare recorded HEAD is insufficient. Verify selected Go test names
exist; a successful command reporting no matching tests is not coverage. Do not copy application code
from this spike: it deliberately contains only test helpers, instructions, and evidence.

The summary records 29 passing contract tests, 34 passing type-check tasks, affected Go
race/regression/vet/lint checks, and known unrelated autox-core lint/llmd-serving unit failures. Report
new results independently; do not treat historical results as a rerun. Runtime snapshots may include
private configuration even though these committed helpers contain no credential values. Keep the
fresh run directory private and outside the repository; review/redact artifacts before sharing.
