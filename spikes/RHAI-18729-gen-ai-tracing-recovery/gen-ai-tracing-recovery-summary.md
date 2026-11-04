# Gen AI Tracing Recovery: Changes and Verification

Verification date: **2026-11-04**. Related issue: **RHAI-18729**.

## Summary

The Gen AI BFF now retries tracing discovery after startup and continues monitoring dependencies
throughout its lifetime. Existing tracing-enabled playgrounds can resume exporting traces after
platform monitoring is removed/recreated or MLflow becomes temporarily unavailable, without
restarting the BFF or playground during recovery.

The live tests in namespace `tracing` passed after fixing an additional collector authentication
problem discovered during the first monitoring outage test. Fresh traces reached the original MLflow
workspace and experiment after both service-outage scenarios and a subsequent BFF cold start while
both dependencies were unavailable.

> **Scope:** This is a summary of the startup fixes already on the branch, the subsequent recovery
> implementation, and the verification performed. Automated regression coverage and live cluster
> evidence are distinguished below; not every recovery scenario has been exercised live.

## Problems Addressed

- **Startup ordering:** The BFF could start before MLflow and the platform OpenTelemetry collector,
  fail to initialize its playground tracing manager, and never retry. Retrying the BFF's own telemetry
  initialization did not independently fix playground collector provisioning.
- **Dependency outages:** A successful initial discovery was insufficient when dependencies later
  disappeared, became unready, or returned with changed identities or addresses.
- **Stale routing intent:** Cached routes could outlive a deleted/replaced playground, while delayed
  asynchronous setup could accidentally restore an obsolete workload's route.
- **Collector authentication:** Removing monitoring deleted the platform collector's ServiceAccount.
  The dedicated gen-ai collector survived but retained a projected token bound to the deleted
  ServiceAccount UID. Rediscovery alone did not repair this: MLflow returned HTTP 401 and the collector
  dropped spans.

## Implementation Changes

### Startup discovery and shutdown

- Share stateless collector/MLflow discovery between tracing consumers, while keeping BFF telemetry
  and playground provisioning lifecycle policies separate.
- Retry failed playground tracing discovery after an initial two-second delay, then wait 30 seconds
  after each completed subsequent attempt. Continue monitoring after successful initialization.
- Preserve mock startup behavior and avoid launching real discovery workers in mock mode.
- Cancel in-flight discovery and join the background worker from `TokenClientFactory.Stop()`.
  Concurrent/repeated shutdown calls are safe; discovery cannot publish a manager after shutdown.
- Add a collector Service wait to the tracing Cypress E2E flow, rather than assuming the collector CR
  immediately provides a usable Service.

### Bounded route recovery

- Preserve authorized route intent across manager rediscovery: namespace, experiment ID, and
  playground UID. Do not retain user credentials in that recovery state.
- Import workspace/experiment metadata from an existing dedicated collector after BFF restart.
- Recreate missing collector configuration only for known routes whose live playground still exists,
  is dashboard-managed, and remains tracing-enabled. Refresh exporter endpoints when required.
- Verify the named `lsd-genai-playground` OGXServer through an authoritative Kubernetes GET rather than
  trusting cached metadata alone.
- Bind asynchronous/pending setup and cleanup to the playground UID. Reject stale setup for deleted
  or replaced workloads; defer inconclusive reads without treating permission errors as deletion.
- Invalidate tracing intent before potentially failing vector-store cleanup. Handle direct workload
  deletion and lost deletion notifications through reconciliation.
- Retry Kubernetes conflicts without overwriting unrelated changes. Leave healthy configuration
  unchanged, including legacy YAML configuration, rather than writing on every monitoring poll.

### Readiness, namespace, and authorization boundaries

- Require ready platform collector and MLflow dependencies before initial manager publication.
- Retain a matching initialized manager during readiness-only interruptions or inconclusive API
  errors. Pause background repair during temporary unreadiness instead of treating it as deletion.
- Withdraw the manager for conclusive absence/disablement, termination, invalid configuration, or an
  unready replacement with a different identity/address.
- Do not use the dedicated gen-ai collector's own readiness as the discovery gate: the manager may
  need to create or repair that collector.
- Bind route recovery to the original collector namespace. Refuse automatic migration into a
  different monitoring namespace because existing playground endpoints would still target the old
  Service address.
- Add least-privilege OGXServer RBAC: `get` only, restricted to resource name
  `lsd-genai-playground`. Background recovery does not require workload list/watch/write access.

### Collector credential recovery

- Record the platform collector UID in the dedicated collector's pod-template annotation:
  `gen-ai.opendatahub.io/platform-collector-uid`.
- When the platform collector is recreated, update that annotation after validating live route
  intent. The OpenTelemetry operator then rolls the dedicated collector, obtaining a fresh projected
  ServiceAccount token.
- Set the marker on new collectors and upgrade legacy collectors once. Preserve unrelated pod
  annotations, routes, experiment IDs, and configuration formats.
- Do not roll the collector again for matching healthy polls, BFF restart with matching persisted
  metadata, or MLflow-only identity changes when its exporter configuration is unchanged.
- Perform no direct Pod/Deployment writes and add no extra RBAC for this credential repair.

Implementation paths in the separate `odh-dashboard` checkout; application source is not bundled:

- Discovery/retry: `packages/gen-ai/bff/internal/integrations/kubernetes/factory.go`
- Shared discovery: `packages/gen-ai/bff/internal/integrations/clusterdiscovery/discovery.go`
- Collector config: `packages/gen-ai/bff/internal/integrations/kubernetes/otel_config_manager.go`
- Reconciliation: `packages/gen-ai/bff/internal/integrations/kubernetes/otel_reconcile.go`
- MLflow readiness: `packages/gen-ai/bff/internal/integrations/mlflow/mlflow_cr.go`
- RBAC: `manifests/modules/gen-ai/cluster-role.yaml`

## Automated Verification

The affected Go tests cover startup retries, mock behavior, cancellation/joined shutdown, dependency
loss/recovery, readiness-only interruptions, namespace relocation rejection, routing idempotency,
conflicts, persisted metadata import, stale workload UIDs, delayed setup, deletion cleanup, and
collector identity recovery.

The new credential regressions cover structured and YAML collector configuration, legacy marker
upgrade, preservation of unrelated annotations/routes, conflict retries, fail-closed workload reads,
healthy read-only reconciliation, new collector creation, and factory rediscovery.

Passed validation:

- Affected Kubernetes integration, shared discovery, MLflow, and telemetry Go tests under the race
  detector.
- New collector identity regressions repeated **30 times under the race detector**.
- Earlier collector namespace-boundary regressions repeated **20 times**.
- `go vet ./...`, all-package Go compilation, and Go lint with **zero issues**.
- Gen AI contract tests: **29 passed**.
- Repository-wide type-check: **34 tasks passed**.
- `git diff --check`.

Representative commands, run from `packages/gen-ai/bff`:

```bash
go test -race ./internal/integrations/kubernetes/... \
  ./internal/integrations/clusterdiscovery ./internal/integrations/mlflow ./internal/telemetry
go test -race ./internal/integrations/kubernetes \
  -run 'TestCollectorPlatformIdentity|TestFactoryRepairsSurvivingCollectorIdentity' -count=30
go vet ./...
go test ./... -run '^$'
make lint
```

Repository commands:

```bash
pnpm --filter @odh-dashboard/gen-ai run test:contract
pnpm run type-check
pnpm run lint
pnpm run test-unit
```

The last two commands were run but did **not** pass globally because of existing unrelated failures:

- Repository lint: **44 errors in `autox-core`**.
- Repository unit tests: failure at
  `packages/llmd-serving/src/runtimeImageInstall/__tests__/LlmAcceleratorInstallTarget.spec.tsx:268`.
  That package reported one failed/49 passed suites and one failed/506 passed tests.

These failures were not changed or treated as successful validation. The compilation-only Go command
above is not a claim that every Go package's runtime tests were executed.

## Live Cluster Verification

### Test setup and acceptance criteria

- Shared development cluster; playground namespace: **`tracing`**. Configure a newly approved target.
- Use the existing tracing-enabled playground and Gemini 2.5 Flash-Lite through MaaS model
  `publishers/tracing/models/gemini-proxy`, subscription `gemini-subscription`.
- Follow the existing proxy-routed spike's MaaS setup, without embedding models, vector-store changes,
  or playground reinstallation.
- Repair MaaS discovery by removing only stale references to a nonexistent embedding namespace from
  the existing subscription/access policy. Preserve tracing model references, access lists, and the
  10,000-token/minute rate limit.
- Remove the temporary direct-endpoint workaround, narrowly scoped temporary NetworkPolicy, and
  temporary namespace-model discovery label before final testing. Leave the shared Gateway unchanged.
- Resolve effective named-OGXServer GET access through a separate development ClusterRole/Binding,
  `odh-dashboard-gen-ai-dev-ogx-playground-get`, because the dashboard operator overwrote a manual
  addition to its owned role. The source manifest also includes the required permission.
- Keep TLS verification enabled. Use the current user token without printing or persisting it.
- Send uniquely marked requests, retrieve their exact BFF-reported trace IDs from MLflow, and require
  a completed chat span—not merely a successful inference response or an older trace.
- Verify the same workspace `tracing`, experiment `1` (`Gen AI studio Playground`), unchanged
  BFF/playground Pod UIDs and restart counts, and preserved PVC/PV identities.

Installing the fixed BFF required a rollout **before** the service-outage test baseline. The no-restart
criterion applies throughout those outage/recovery tests, not to installing new code. The separate
cold-start test intentionally replaced the BFF once while dependencies were down, then required that
same replacement Pod/process to recover without any further restart.

### Initial monitoring test: exposed the authentication bug

- Baseline inference and five-span MLflow ingestion succeeded.
- Monitoring removal deleted the platform collector and its ServiceAccount. The dedicated gen-ai
  collector CR, Service, and Pod survived.
- The same BFF detected the outage and reinitialized its manager when monitoring returned.
- The next inference succeeded, but its trace failed to arrive. Collector logs showed MLflow HTTP
  **401 Unauthorized** and five dropped spans across two batches.
- Selected JWT metadata, decoded only in memory, proved that the mounted token's ServiceAccount UID
  differed from the recreated account's UID. No token was printed or saved.
- This run was recorded as a **failure**, not a recovery pass. It motivated the identity-marker fix.

### Fixed monitoring test: passed

- Toggle DSCI monitoring from `Managed` to `Removed`, then back to `Managed`, preserving its namespace
  and storage configuration.
- Confirm actual platform collector and ServiceAccount disappearance, not just temporary unreadiness.
- At **20:51:19 UTC**, the existing BFF logged that tracing dependencies were absent/disabled.
- At **20:51:49 UTC**, it reinitialized the manager and reconciled the collector identity marker.
- The OpenTelemetry operator automatically rolled the dedicated collector. No manual collector,
  playground, or BFF restart command was used.
- A fresh request at **20:52:07 UTC** produced an exact-match MLflow trace:
  **five spans, state `OK`, experiment `1`**.

### Fixed MLflow service-outage test: passed

- The installed MLflow CRD requires at least one replica, so zero-replica CR scaling was not supported.
  Use a temporary unmatched node selector and the existing `Recreate` Deployment strategy instead.
- Preserve the MLflow CR, Service, PVC, ownership, and database; do not suspend its operator.
- Confirm `Available=False`, zero ready Deployment replicas, and zero ready Service endpoints.
- Observe continuous unavailability for **48 seconds**, exceeding the BFF's 30-second polling interval.
- Remove only the temporary selector, restoring the original MLflow specification. Availability
  returned at **20:56:43 UTC**.
- A fresh request at **20:57:01 UTC** produced an exact-match MLflow trace:
  **five spans, state `OK`, experiment `1`**.
- The dedicated collector Pod and configuration remained unchanged during the MLflow outages.
  Readiness-only recovery did not require manager withdrawal/reinitialization.

### Service-outage preservation and idempotency checks

- Recorded the fixed BFF and original playground Pod identities in the private test baseline.
- Both retained their identities and **zero restarts** throughout both verified outage tests.
- All three recorded PVC/PV identities were unchanged; monitoring configuration and MLflow
  specification exactly matched the pre-outage snapshot after restoration.
- Historical baseline, fixed baseline, and both recovery traces remained retrievable after MLflow
  restarted: HTTP 200, five spans, state `OK`, experiment `1`.
- The dedicated collector's UID, generation **8**, resourceVersion **`82221011`**, and spec hash remained
  unchanged across an **88-second healthy window**, covering more than two monitoring intervals.

### Cold-start before dependency availability: passed

- Verify the platform collector was absent and MLflow had `Available=False`, zero ready replicas,
  and zero ready Service endpoints before starting the replacement BFF with the same verified image.
- Intentionally replace the BFF once at **21:20:00 UTC**; record the replacement's identity privately.
- At **21:20:03 UTC**, the new BFF logged
  `OTel config manager not initialized, retrying in background`, with two-second/30-second retry delays.
- Restore monitoring first and keep MLflow unavailable for another 35-second observation window.
  Confirm that the BFF still did not initialize its tracing manager with only one dependency ready.
- Restore MLflow. At **21:22:35 UTC**, the same BFF logged
  `OTel config manager initialized after background retry` and reconciled its existing route.
- A fresh request at **21:23:02 UTC** produced an exact-match MLflow trace:
  **five spans, state `OK`, experiment `1`**.
- The cold-started BFF had zero container restarts; the original playground remained unchanged with
  zero restarts. Storage identities were preserved and dependency settings were exactly restored.
- Preserve the existing MLflow CR and dedicated collector routing metadata. This proves startup before
  dependency availability, not a blank-cluster installation before those resources exist.

## Deployment and Evidence

The verified image remains deployed through a guarded OLM Subscription override for
`RELATED_IMAGE_ODH_MOD_ARCH_GEN_AI_IMAGE`. The image preserves the tested frontend/runtime and replaces
only the BFF binary:

```text
quay.io/johnh/odh-mod-arch-gen-ai@sha256:be1f8582e0149538bf6c9c1ec57819089e9aa2ed8d8c92053df0cd1c11be5f2f
```

Raw test-machine evidence is not included in this committed handoff. The historical results above
summarize the observed outages, retries, complete traces, preservation, and collector stability.
Follow the runbook to capture fresh private snapshots and exact trace IDs for a new run. Do not
commit original cluster identifiers or unreviewed runtime artifacts. Guarded image rollback was not
executed because the fixed image remained installed for testing; the earlier independent E2E
cluster was not changed during these recovery tests.

Two test/setup issues occurred before the successful verification:

- An initial image had restrictive binary permissions under OpenShift's assigned UID. The old BFF
  stayed available; the image was rebuilt with mode `0755` and smoke-tested as a non-owner/non-root
  user before establishing the fixed-image baseline.
- An initial MLflow outage attempt was shortened by a null EndpointSlice handling error in the local
  test helper. Its `finally` block restored the selector; a successful trace verified restoration.
  The corrected helper then completed the separate 48-second verified outage.

## Remaining Scope and Limitations

- A blank-cluster startup before the MLflow CR/URL exists remains unverified. The cold-start test
  preserved the MLflow CR and existing collector route metadata to protect the playground and data.
- A combined outage/recovery cycle retaining an already-initialized BFF throughout, MLflow CR
  deletion/recreation, and dedicated collector CR/Service reconstruction remain untested live.
  Monitoring removal preserved the dedicated collector CR; reconstruction has automated coverage.
- The identity marker repairs platform collector owner recreation. Arbitrary ServiceAccount-only
  replacement under an unchanged platform collector UID is not covered.
- Recovery assumes existing MLflow experiment data survives and the collector namespace remains the
  same. It does not reconstruct deleted experiments, replay dropped spans, migrate collector
  namespaces, or backfill arbitrary playgrounds created during an outage.
- In-memory routing intent cannot survive BFF restart if no collector metadata was persisted.
- The BFF's application-level MLflow client factory remains startup-oriented; this work does not
  redesign every MLflow client lifecycle.
- Earlier independent E2E trace-details validation is supporting evidence only: that BFF initialized immediately
  and the E2E run retried. The final recovery verification above used direct API probes, not a new full
  Cypress suite run.
