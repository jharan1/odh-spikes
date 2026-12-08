# View Code Export — Standalone OGX Verification Setup (RHAI-135561)

Reproduces the end-to-end verification of the View Code export fix for
[RHAI-135561](https://redhat.atlassian.net/browse/RHAI-135561) — *exported
View Code scripts don't run out of the box* — against a locally-generated
script from the fix branch and a standalone (user-owned) OGX instance.

Branch under test: `RHAI-135561-view-code-ootb` (odh-dashboard), PR
[opendatahub-io/odh-dashboard#10956](https://github.com/opendatahub-io/odh-dashboard/pull/10956).
Jira clarification of direction (own-OGX intent):
[RHAI-135561 comment 19996015](https://redhat.atlassian.net/browse/RHAI-135561?focusedCommentId=19996015).

## What this verifies

The exported script, generated from the fix branch's BFF code, must run
out of the box against a user's own OGX instance with only `OGX_URL` (and
`OGX_API_KEY` if the instance requires auth) filled in. In particular:

1. **Happy path** — the script's runtime model resolution
   (`client.models.list()`) resolves the bare model id against the OGX
   registry (exact match first, single suffix match, ambiguity error) and
   the inference request succeeds.
2. **Permission-denied path** — a key that is allowed `/v1/responses` but
   denied `/v1/models` (a supported OGX route-policy configuration) must
   not block inference: the script catches `PermissionDeniedError`, skips
   resolution, and uses the explicit model id as-is.

The script under test contains, cumulatively:
- `OGX_API_KEY = "unused"` placeholder (works when auth is disabled; the
  OpenAI SDK rejects an *empty* api_key at client construction — that was
  the original CI failure)
- bare `model_name` (dashboard routing prefixes `genai-bff-proxy/`,
  `maas-` (passthrough only), `vllm-inference-N/`, `maas-vllm-inference-N/`
  stripped by the BFF's `modelNameForCodeExport`)
- the resolution block wrapped in `try/except PermissionDeniedError: pass`
- chat-prompt handling (`isinstance(_formatted, str)`, optional system
  message)

## Prerequisites

- Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- A model endpoint the OGX can reach. We used the external route of ISVC
  `llama-32-1b-instruct` (namespace `tracing`, cluster
  `jhrhoai-jenk`): `https://llama-32-1b-instruct-tracing.apps.jhrhoai-jenk.j1t5.p1.openshiftapps.com/v1`,
  authenticated with an oc token. Any OpenAI-compatible endpoint works
  (a local vLLM/ollama is fine).
- The odh-dashboard repo checked out on the fix branch
  (`packages/gen-ai/bff`).

## 1. Stand up a standalone OGX

Create the OGX config (this reproduces `/tmp/user-ogx/config.yaml`):

```yaml
version: 2
distro_name: user-own-ogx
apis:
- responses
- inference
- file_processors
- files
- tool_runtime
- vector_io
providers:
  inference:
  # A user's own provider: points straight at their model endpoint.
  # No genai-bff-proxy, no dashboard internals.
  - provider_id: my-vllm
    provider_type: remote::vllm
    config:
      base_url: <MODEL_ENDPOINT_URL>   # must include /v1
      api_token: <MODEL_ENDPOINT_TOKEN>
  vector_io:
  - provider_id: milvus
    provider_type: inline::milvus
    config:
      db_path: /tmp/user-ogx/store/milvus.db
      persistence:
        namespace: vector_io::milvus
        backend: kv_default
  file_processors:
  - provider_id: pypdf
    provider_type: inline::pypdf
    config: {}
  files:
  - provider_id: localfs-files
    provider_type: inline::localfs
    config:
      storage_dir: /tmp/user-ogx/store/files
      metadata_store:
        table_name: files_metadata
        backend: sql_default
  responses:
  # NOTE: the responses builtin impl is NOT auto-provided — an explicit
  # inline::builtin provider entry is required, or startup fails with
  # KeyError: <Api.responses: 'responses'>.
  - provider_id: builtin
    provider_type: inline::builtin
    config:
      persistence:
        agent_state:
          namespace: agents
          backend: kv_default
        responses:
          table_name: responses
          backend: sql_default
          max_write_queue_size: 100
          num_writers: 4
  tool_runtime:
  - provider_id: file-search
    provider_type: inline::file-search
storage:
  backends:
    kv_default:
      type: kv_sqlite
      db_path: /tmp/user-ogx/store/kvstore.db
    sql_default:
      type: sql_sqlite
      db_path: /tmp/user-ogx/store/sql_store.db
  stores:
    metadata:
      namespace: registry
      backend: kv_default
    inference:
      table_name: inference_store
      backend: sql_default
    conversations:
      table_name: openai_conversations
      backend: sql_default
    prompts:
      namespace: prompts
      backend: kv_default
    connectors:
      namespace: connectors
      backend: kv_default
registered_resources:
  models:
  - model_id: llama-32-1b-instruct   # bare model id
    model_type: llm
    provider_id: my-vllm
  shields: []
  vector_stores: []
  datasets: []
  scoring_fns: []
  benchmarks: []
server:
  port: 18321
connectors: []
```

Run it (macOS-compatible dependency pins — see "Gotchas" below):

```bash
mkdir -p /tmp/user-ogx/store/files
uvx --from "ogx[starter]==1.4.1" \
    --with "pymilvus<3" --with "milvus-lite==2.5.1" --with "setuptools<81" \
    ogx run /tmp/user-ogx --port 18321 --insecure
```

Wait for startup (takes ~30–60s), then confirm the model is registered:

```bash
curl -s http://127.0.0.1:18321/v1/models -H "Authorization: Bearer unused" \
  | python3 -c "import json,sys; [print(m['id']) for m in json.load(sys.stdin)['data']]"
# expected: my-vllm/llama-32-1b-instruct
```

## 2. Generate the script from the fix branch

The generated script comes from the BFF's
`generatePythonCode` (packages/gen-ai/bff/internal/api/code_exporter_handler.go).
Quickest way without deploying: a throwaway test that dumps the output.

Create `packages/gen-ai/bff/internal/api/code_export_dump_tmp_test.go`:

```go
package api

import (
	"os"
	"testing"

	"github.com/opendatahub-io/gen-ai/internal/models"
	"github.com/opendatahub-io/gen-ai/internal/repositories"
)

func TestDumpGeneratedScriptTmp(t *testing.T) {
	app := App{repositories: repositories.NewRepositories()}
	code, err := app.generatePythonCode(models.CodeExportRequest{
		Input:        "What is the capital of Ireland?",
		Model:        "genai-bff-proxy/llama-32-1b-instruct",
		Instructions: "You are a helpful assistant.",
	}, "", app.repositories.Template)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile("/tmp/view-code-latest.py", []byte(code), 0o644); err != nil {
		t.Fatal(err)
	}
}
```

Run it, then delete the file (it is only a generation harness):

```bash
cd packages/gen-ai/bff
go test ./internal/api -run TestDumpGeneratedScriptTmp -count=1
rm internal/api/code_export_dump_tmp_test.go
```

`Model` is passed *dashboard-style* (`genai-bff-proxy/...`) on purpose —
the BFF's `modelNameForCodeExport` must strip the routing prefix and emit
the bare id (`llama-32-1b-instruct`) in the script.

Alternatively, run the BFF locally (`make run`) or use the deployed
dashboard's `POST /gen-ai/api/v1/code-exporter?namespace=<ns>` with the
same request body.

## 3. Run the script — happy path

```bash
python3 - <<'EOF'
src = open('/tmp/view-code-latest.py').read()
src = src.replace('OGX_URL = ""', 'OGX_URL = "http://127.0.0.1:18321"')
exec(compile(src, 'view-code-latest.py', 'exec'))
EOF
```

Only `OGX_URL` is set — `OGX_API_KEY` keeps its `"unused"` default and
`model_name` keeps the bare id. Expected output:

```
agent> The capital of Ireland is Dublin.
```

This exercises: client construction with the placeholder key, resolution
of the bare id via `client.models.list()` (suffix match against
`my-vllm/llama-32-1b-instruct`), and the `/v1/responses` inference call.

## 4. Run the script — permission-denied path

Stand up a small proxy that denies `/v1/models` (403) and forwards
everything else to the OGX:

```bash
python3 - > /tmp/deny-proxy.log 2>&1 <<'EOF' &
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.request

class DenyModels(BaseHTTPRequestHandler):
    def _proxy(self):
        if self.path.startswith("/v1/models"):
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error": {"message": "list models denied", "code": 403}}')
            return
        req = urllib.request.Request("http://127.0.0.1:18321" + self.path, method=self.command)
        body = None
        if length := self.headers.get("Content-Length"):
            body = self.rfile.read(int(length))
        for h in ("Authorization", "Content-Type"):
            if v := self.headers.get(h):
                req.add_header(h, v)
        try:
            resp = urllib.request.urlopen(req, body, timeout=120)
            data = resp.read()
            self.send_response(resp.status)
            self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
            self.end_headers()
            self.wfile.write(data)
        except urllib.error.HTTPError as e:
            self.send_response(e.code)
            self.end_headers()
            self.wfile.write(e.read())
    do_GET = do_POST = _proxy
    def log_message(self, *a): pass

ThreadingHTTPServer(("127.0.0.1", 18322), DenyModels).serve_forever()
EOF
```

Verify the denial, then run the script through the proxy with an
**explicit fully-qualified model id** (as a restricted-key user would set):

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:18322/v1/models -H "Authorization: Bearer unused"
# expected: 403

python3 - <<'EOF'
src = open('/tmp/view-code-latest.py').read()
src = src.replace('OGX_URL = ""', 'OGX_URL = "http://127.0.0.1:18322"')  # proxy
src = src.replace('model_name = "llama-32-1b-instruct"', 'model_name = "my-vllm/llama-32-1b-instruct"')
exec(compile(src, 'view-code-latest.py', 'exec'))
EOF
```

Expected: a successful `agent>` response — the `PermissionDeniedError`
from `client.models.list()` is caught, resolution is skipped, and the
explicit id is used for inference.

Kill the proxy afterwards: `pkill -f 18322`.

## 5. (Optional) MLflow prompt variants

The exported script's prompt-extraction block handles plain-string and
chat prompts (with or without a system message). To exercise it, export
with an MLflow prompt (requires the deployed MLflow URL and a workspace
token — see the RHOAIENG tracing spikes for MLflow access details) or
replicate the extraction block standalone:

```python
system_instructions = _formatted if isinstance(_formatted, str) else next(
    (m["content"] for m in _formatted if m["role"] == "system"), None
)
```

- plain string → used verbatim
- chat with system message → first system message
- chat without system message → `None` (no `instructions` sent) — must not raise

## Cleanup

```bash
pkill -f "ogx run /tmp/user-ogx"   # stop the standalone OGX
pkill -f 18322                     # stop the deny proxy (if still running)
```

## Gotchas (all hit during the original run)

| Symptom | Cause / fix |
|---|---|
| `TLS required: set tls_certfile/tls_keyfile ... or pass '--insecure'` | Pass `--insecure` for local runs |
| `ModuleNotFoundError: No module named 'numpy'` / `'pymilvus'` / `'chardet'` | The bare `ogx` package has almost no deps — use the `ogx[starter]` extra |
| `KeyError: <Api.responses: 'responses'>` at startup | The `responses` builtin impl is **not** auto-provided; the config needs an explicit `responses: inline::builtin` provider entry. Trimming the `apis:` list below the builtin impl's hard dependencies (vector_io, tool_runtime, files, ...) fails the same way |
| `ConnectionConfigException: Open local milvus failed` | `ogx[starter]` resolves `milvus-lite 3.2.2`, which has no macOS binary. Pin `pymilvus<3` + `milvus-lite==2.5.1` |
| `ModuleNotFoundError: No module named 'pkg_resources'` (via milvus-lite import failure → misleading "milvus-lite is required") | `milvus-lite 2.5.1` imports `pkg_resources`, removed in setuptools ≥81. Pin `setuptools<81` |
| `FaissVectorIOConfig: persistence Field required` | If swapping milvus for `inline::faiss`, it needs `config.persistence: {backend: kv_default, namespace: ...}` (not `db_path`) |
| Empty `api_key=""` placeholder in the script | The OpenAI SDK rejects an empty api_key at client construction, even against auth-disabled OGX — this is why the placeholder defaults to `"unused"` |

## Related

- PR: https://github.com/opendatahub-io/odh-dashboard/pull/10956
- Jira: https://redhat.atlassian.net/browse/RHAI-135561
- Model-id qualification predecessor (merged, superseded by the own-OGX
  design): https://github.com/opendatahub-io/odh-dashboard/pull/10438
