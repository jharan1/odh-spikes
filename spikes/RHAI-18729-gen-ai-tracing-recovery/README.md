# RHAI-18729: Repeating the Gen AI Tracing Recovery Tests

This spike is a **test handoff for another developer or LLM**, not a copy of the application changes.
Implementation code and Go/Cypress tests remain in the separate `odh-dashboard` repository. No
application source snapshot or patch is included.

## Start Here

1. Read the [reproduction runbook](RUNBOOK.md) for prerequisites, approval boundaries, exact test order,
   fresh-run setup, acceptance criteria, and failure recovery.
2. Use the test helpers in [helpers/](helpers/) for a new run. Copy them into a fresh private directory
   and configure the approved target as instructed; do not reuse historical snapshots.
3. Use the [changes and verification summary](gen-ai-tracing-recovery-summary.md) for context and the
   results already obtained on **2026-11-04**.

The tests use playground/workspace `tracing`, MLflow experiment `1`. Helpers require an explicitly
configured API server and namespace/resource identities, and pin the tested BFF image. No original
cluster address or resource UIDs are needed in committed files. They are not a generic installer;
adapting another environment requires deliberate review, not removal of safety guards.

## Tests To Repeat

- **Baseline:** real MaaS chat inference followed by exact-trace lookup in MLflow, including all five
  BFF/playground/model spans in the original experiment.
- **Monitoring off/on:** confirm actual platform collector disappearance; recover tracing without a
  BFF/playground restart. The OTel operator may automatically roll the gen-ai collector.
- **MLflow service outage:** hold zero ready endpoints for at least 45 seconds, restore the service,
  and verify a fresh trace without a BFF/playground restart.
- **Cold start:** start one new BFF while both dependencies are unavailable; restore monitoring first
  and verify it still waits for MLflow; restore MLflow and verify tracing from that same new process.
- **Preservation/idempotency:** verify storage/configuration restoration and at least 65 seconds of
  stable healthy collector configuration.

The cold-start case preserves the MLflow CR and existing collector routing metadata. It does not
prove a blank-cluster install before the MLflow CR/URL exists or recovery after all route intent is
lost. An already-running BFF's uninterrupted combined-outage cycle remains a separate scenario.

## Reference and Scope

The summary records the original results and limitations. Raw test-machine snapshots, logs, and
provenance archives are not part of this committed handoff and are not required to execute the tests.
Generate new evidence in the fresh run directory; historical results are not a substitute for a rerun.

The original MaaS setup reference is the
[proxy-routed spike](../RHOAIENG-100933-proxy-routed-embedding-e2e/README.md). This test uses only the chat
model; no embeddings are required. The recorded source HEAD alone did not contain all recovery
changes. Use the verified image digest or a separately supplied checkout containing the fix.

## Safety

> **Warning:** The live tests disrupt shared monitoring/MLflow services. The cold-start test also
> intentionally replaces the BFF Pod once. Obtain explicit approval before running them. No scripts
> were executed against the cluster while preparing this handoff.

The curated helpers derive from the live-tested scripts. They remove the unsupported zero-replica
MLflow command, allow selector restoration after a workload invariant fails, require explicit target
configuration, and require actual playground/model spans. These copies received syntax/offline guard
checks, not another live test run.

Do not apply old configuration snapshots wholesale, restore stale MaaS references, or restart the
BFF/playground to conceal failed recovery. Stop and preserve diagnostics instead. Image rollback
requires separate authorization.

Credentials come from the current `oc` session; TLS verification stays enabled. No credential values,
kubeconfigs, private keys, or original cluster identifiers are intentionally included. Pattern
screening is not a guarantee against every possible secret. Image references, test namespace/model
names, and historical timings remain as non-credential reproduction context. New runtime artifacts
may contain private configuration: keep them outside the repository and review before sharing.
