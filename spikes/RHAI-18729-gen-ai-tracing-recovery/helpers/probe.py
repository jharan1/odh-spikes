#!/usr/bin/env python3
"""Send one traced MaaS playground request and verify its exact MLflow trace.

No tokens are written to disk or printed. Does not alter cluster configuration.
"""
import argparse
import datetime
import http.client
import json
import os
import secrets
import socket
import ssl
import subprocess
import time

SERVER = os.environ.get('TRACING_TEST_API_SERVER', '')
PROJECT_UID = os.environ.get('TRACING_TEST_PROJECT_UID', '')
APP_NS = 'redhat-ods-applications'
PROJECT = 'tracing'


def oc_json(*args):
    return json.loads(subprocess.check_output(['oc', 'get', *args, '-o', 'json']))


def emit(value):
    print(json.dumps(value), flush=True)


def pods():
    result = []
    for namespace, selector in [(APP_NS, 'deployment=gen-ai-ui'), (PROJECT, 'app=ogx')]:
        for p in oc_json('pods', '-n', namespace, '-l', selector)['items']:
            result.append({
                'namespace': namespace, 'name': p['metadata']['name'],
                'uid': p['metadata']['uid'],
                'containers': [{'name': c['name'], 'ready': c['ready'],
                                'restarts': c['restartCount']}
                               for c in p.get('status', {}).get('containerStatuses', [])],
            })
    return result


def collector():
    obj = oc_json('opentelemetrycollector', 'gen-ai-trace-collector', '-n', 'redhat-ods-monitoring')
    exporter = obj['spec']['config']['exporters']['otlphttp/mlflow-tracing']
    return {'uid': obj['metadata']['uid'], 'generation': obj['metadata']['generation'],
            'resourceVersion': obj['metadata']['resourceVersion'],
            'workspace': exporter['headers']['X-MLFLOW-WORKSPACE'],
            'experimentID': exporter['headers']['x-mlflow-experiment-id'],
            'mlflowEndpoint': exporter['endpoint']}


parser = argparse.ArgumentParser()
parser.add_argument('--label', required=True)
args = parser.parse_args()
if not SERVER or not PROJECT_UID:
    raise SystemExit('Set TRACING_TEST_API_SERVER and TRACING_TEST_PROJECT_UID for the approved target')
if not SERVER.startswith('https://') or '@' in SERVER:
    raise SystemExit('Expected an HTTPS API server without embedded credentials')
if subprocess.check_output(['oc', 'whoami', '--show-server'], text=True).strip() != SERVER:
    raise SystemExit('Unexpected cluster')
if oc_json('namespace', PROJECT)['metadata']['uid'] != PROJECT_UID:
    raise SystemExit('Tracing namespace was replaced')

ca = oc_json('configmap', 'openshift-service-ca.crt', '-n', APP_NS)['data']['service-ca.crt']
ctx = ssl.create_default_context(cadata=ca)
token = subprocess.check_output(['oc', 'whoami', '--show-token'], text=True).strip()
processes = []


def request(service, port, method, path, body=None, extra_headers=None):
    c = http.client.HTTPSConnection(service + '.' + APP_NS + '.svc', port,
                                    context=ctx, timeout=120)
    c._create_connection = lambda address, timeout=None, source_address=None: socket.create_connection(
        ('127.0.0.1', port), timeout)
    headers = {'Content-Type': 'application/json'}
    if service == 'mlflow':
        headers.update({'Authorization': 'Bearer ' + token, 'X-MLFLOW-WORKSPACE': PROJECT})
    else:
        headers['x-forwarded-access-token'] = token
    headers.update(extra_headers or {})
    try:
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        r = c.getresponse()
        raw = r.read()
        return r.status, json.loads(raw) if raw else None
    finally:
        c.close()


try:
    for service, local, remote in [('odh-dashboard-gen-ai-ui', 18443, 8143), ('mlflow', 18444, 8443)]:
        p = subprocess.Popen(['oc', 'port-forward', '-n', APP_NS, 'svc/' + service,
                              f'{local}:{remote}', '--address=127.0.0.1'],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        processes.append(p)
        for i in range(20):
            try:
                with socket.create_connection(('127.0.0.1', local), timeout=1):
                    break
            except OSError:
                if p.poll() is not None:
                    raise RuntimeError('Port-forward exited: ' + service)
                time.sleep(1)
        else:
            raise RuntimeError('Port-forward did not become ready: ' + service)

    route = collector()
    before = pods()
    emit({'step': 'before', 'label': args.label, 'pods': before, 'collector': route})
    if route['workspace'] != PROJECT or route['experimentID'] != '1':
        raise SystemExit('Experiment/workspace changed from the agreed baseline')
    status, exp = request('mlflow', 18444, 'GET',
                          '/mlflow/api/2.0/mlflow/experiments/get?experiment_id=1')
    experiment = exp.get('experiment', {})
    emit({'step': 'experiment', 'httpStatus': status,
          'experiment': {k: experiment.get(k) for k in ['experiment_id', 'name', 'workspace', 'lifecycle_stage']}})
    if status != 200 or experiment.get('workspace') != PROJECT or experiment.get('lifecycle_stage') != 'active':
        raise SystemExit('Expected active tracing experiment not available')

    marker = args.label + '-' + datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    body = {'input': f'Test reference: {marker}. Reply with exactly: tracing-recovery-ok',
            'model': 'publishers/tracing/models/gemini-proxy', 'model_source_type': 'maas',
            'subscription': 'gemini-subscription', 'stream': False, 'temperature': 0}
    started = time.monotonic()
    status, d = request('odh-dashboard-gen-ai-ui', 18443, 'POST',
                        '/api/v1/lsd/responses?namespace=tracing', body,
                        {'X-Session-ID': marker})
    data = d.get('data', d)
    trace_hex = data.get('metrics', {}).get('trace_id', '')
    trace_id = 'tr-' + trace_hex
    text = [c.get('text') for item in data.get('output', []) for c in item.get('content', [])
            if c.get('type') == 'output_text']
    emit({'step': 'inference', 'label': args.label, 'testReference': marker,
          'httpStatus': status, 'elapsedSeconds': round(time.monotonic() - started, 2),
          'responseID': data.get('id'), 'status': data.get('status'), 'outputText': text,
          'metrics': data.get('metrics'), 'expectedMLflowTraceID': trace_id,
          **({'error': d.get('error')} if status >= 400 else {})})
    if status >= 400 or data.get('status') != 'completed' or 'tracing-recovery-ok' not in text:
        raise SystemExit('Playground inference failed')
    if len(trace_hex) != 32 or any(c not in '0123456789abcdef' for c in trace_hex):
        raise SystemExit('Valid BFF trace ID is absent from response metrics')

    for attempt in range(18):
        status, trace = request('mlflow', 18444, 'GET',
                                '/mlflow/api/3.0/mlflow/traces/get?trace_id=' + trace_id)
        if status == 200:
            value = trace.get('trace', trace)
            info = value.get('info', value.get('trace_info', {}))
            spans = value.get('spans', value.get('data', {}).get('spans', []))
            names = [s.get('name') for s in spans]
            emit({'step': 'MLflow trace', 'label': args.label, 'httpStatus': status,
                  'traceID': trace_id, 'info': {k: info.get(k) for k in
                      ['trace_id', 'request_id', 'experiment_id', 'trace_location', 'state', 'status'] if k in info},
                  'spanCount': len(spans), 'spanNames': names,
                  'responseKeys': list(trace), 'traceKeys': list(value)})
            if (len(spans) >= 5 and 'POST /v1/responses' in names
                    and any(str(name).startswith('chat publishers/tracing/models/gemini-proxy') for name in names)
                    and info.get('state', info.get('status')) == 'OK'
                    and info.get('trace_location', {}).get('mlflow_experiment', {}).get('experiment_id') == '1'):
                break
        elif status not in [404, 400]:
            emit({'step': 'MLflow lookup error', 'httpStatus': status, 'error': trace})
            raise SystemExit('Unexpected MLflow lookup failure')
        time.sleep(4)
    else:
        raise SystemExit('Matching MLflow trace with a chat span did not arrive within the polling window')

    after = pods()
    unchanged = before == after
    emit({'step': 'after', 'label': args.label, 'pods': after,
          'podsUnchanged': unchanged, 'collector': collector()})
    if not unchanged:
        raise SystemExit('BFF or playground Pod identity/readiness/restarts changed during probe')
finally:
    for p in processes:
        p.terminate()
    for p in processes:
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
