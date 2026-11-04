#!/usr/bin/env python3
"""Cold-start the verified BFF once while both tracing dependencies are down.
Restore monitoring first, prove MLflow still gates initialization, then restore
MLflow. All dependency settings are restored in finally, including on signals.
Preserve the gen-ai CR's route metadata, playground, namespace and persistent data.
"""
import datetime
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
import outages

NS = 'redhat-ods-applications'
IMAGE = 'quay.io/johnh/odh-mod-arch-gen-ai@sha256:be1f8582e0149538bf6c9c1ec57819089e9aa2ed8d8c92053df0cd1c11be5f2f'
KEY = 'gen-ai.opendatahub.io/cold-start-outage'
VALUE = datetime.datetime.now(datetime.timezone.utc).strftime('test-%Y%m%dT%H%M%SZ')
MARKER = 'gen-ai.opendatahub.io/platform-collector-uid'
new_pod = None
before = None


def emit(v):
    outages.emit(v)


def items(*args):
    return (outages.get(*args) or {'items': []})['items']


def bff_pods():
    return [p for p in items('pods', '-n', NS, '-l', 'deployment=gen-ai-ui') if not p['metadata'].get('deletionTimestamp')]


def identity(p):
    return {'name': p['metadata']['name'], 'uid': p['metadata']['uid'],
            'created': p['metadata']['creationTimestamp'],
            'containers': [{'name': c['name'], 'ready': c['ready'], 'restarts': c['restartCount'],
                            'imageID': c.get('imageID')} for c in p.get('status', {}).get('containerStatuses', [])]}


def playground():
    return [{'uid': p['metadata']['uid'], 'name': p['metadata']['name'],
             'containers': [{'name': c['name'], 'ready': c['ready'], 'restarts': c['restartCount']}
                            for c in p.get('status', {}).get('containerStatuses', [])]}
            for p in items('pods', '-n', 'tracing', '-l', 'app=ogx')]


def check():
    outages.guard()
    if before is not None:
        if playground() != before['playground'] or outages.pvc_identity() != before['pvcs']:
            raise RuntimeError('Playground or persistent storage changed')
        if new_pod is not None:
            ps = bff_pods()
            if len(ps) != 1 or ps[0]['metadata']['uid'] != new_pod['uid']:
                raise RuntimeError('Cold-started BFF Pod was replaced')
            for c in ps[0].get('status', {}).get('containerStatuses', []):
                if c['restartCount'] != 0:
                    raise RuntimeError('Cold-started BFF container restarted')


def mlflow():
    obj = outages.get('mlflow', 'mlflow')
    if obj is None or obj['metadata']['uid'] != outages.MLFLOW_UID:
        raise RuntimeError('MLflow CR absent or replaced')
    return obj


def selector(disable):
    if disable:
        check()
    else:
        outages.guard()  # Restore even if the test's BFF/playground invariant failed.
    obj = mlflow()
    current = obj['spec'].get('nodeSelector', {})
    patch = [{'op': 'test', 'path': '/metadata/uid', 'value': outages.MLFLOW_UID},
             {'op': 'test', 'path': '/metadata/resourceVersion', 'value': obj['metadata']['resourceVersion']}]
    path = '/spec/nodeSelector/' + KEY.replace('/', '~1')
    if disable:
        if KEY in current:
            raise RuntimeError('Cold-start selector already exists')
        if 'nodeSelector' in obj['spec']:
            patch.append({'op': 'add', 'path': path, 'value': VALUE})
        else:
            patch.append({'op': 'add', 'path': '/spec/nodeSelector', 'value': {KEY: VALUE}})
    else:
        if KEY not in current:
            return
        if current[KEY] != VALUE:
            raise RuntimeError('Selector changed concurrently; refusing overwrite')
        patch.append({'op': 'test', 'path': path, 'value': VALUE})
        if len(current) == 1 and 'nodeSelector' not in before['mlflowSpec']:
            patch.append({'op': 'remove', 'path': '/spec/nodeSelector'})
        else:
            patch.append({'op': 'remove', 'path': path})
    outages.oc('patch', 'mlflow', 'mlflow', '--type=json', '-p', json.dumps(patch), '-o', 'name')
    emit({'step': 'MLflow selector changed', 'disabled': disable})


def dependency_state():
    obj = mlflow()
    d = outages.get('deployment', 'mlflow', '-n', NS)
    slices = items('endpointslices.discovery.k8s.io', '-n', NS, '-l', 'kubernetes.io/service-name=mlflow')
    endpoints = sum(e.get('conditions', {}).get('ready') is not False
                    for s in slices for e in (s.get('endpoints') or []))
    platform = outages.get('opentelemetrycollector', 'data-science-collector', '-n', 'redhat-ods-monitoring')
    return {'platform': outages.summarize(platform), 'MLflow': outages.summarize(obj),
            'MLflowDeployment': outages.summarize(d), 'MLflowReadyEndpoints': endpoints}


def mlflow_down(s):
    return s['MLflowReadyEndpoints'] == 0 and s['MLflowDeployment']['readyReplicas'] == 0 and any(
        c.get('type') == 'Available' and c.get('status') == 'False' for c in s['MLflow']['conditions'])


def platform_ready(s):
    c = s['platform']
    return c is not None and not c['deleting'] and any(
        v.get('type') == 'Ready' and v.get('status') == 'True' and
        v.get('observedGeneration', c['generation']) >= c['generation'] for v in c['conditions'])


def startup_logs():
    raw = outages.oc('logs', new_pod['name'], '-n', NS, '--timestamps')
    return [l for l in raw.splitlines() if any(x in l for x in [
        'OTel config manager', 'tracing dependencies', 'reconciled gen-ai collector routes',
        'failed to snapshot gen-ai collector routes', 'failed to reconcile gen-ai collector routes'])]


def initialized(lines):
    return any('OTel config manager initialized after background retry' in l for l in lines)


def wait_for(description, predicate, seconds=180):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        check()
        s = dependency_state()
        if predicate(s):
            emit({'step': description, 'dependencies': s})
            return s
        time.sleep(4)
    raise RuntimeError('Timed out: ' + description)


def retry_restore(fn):
    for attempt in range(5):
        try:
            fn()
            return
        except Exception as e:
            emit({'step': 'restoration retry', 'attempt': attempt + 1, 'error': str(e)})
            if attempt == 4:
                raise
            time.sleep(3)


def restore_monitoring():
    outages.patch_scalar('dscinitialization', 'default-dsci', outages.DSCI_UID,
                         '/spec/monitoring/managementState', 'Removed', 'Managed')


outages.guard()
old = bff_pods()
if len(old) != 1 or old[0]['spec']['containers'][0]['image'] != IMAGE:
    raise RuntimeError('Expected one BFF running the verified image')
if not all(c['ready'] and c['restartCount'] == 0 for c in old[0]['status']['containerStatuses']):
    raise RuntimeError('Original BFF is not healthy')
dsci = outages.get('dscinitialization', 'default-dsci')
if dsci['metadata']['uid'] != outages.DSCI_UID or dsci['spec']['monitoring']['managementState'] != 'Managed':
    raise RuntimeError('Unexpected initial monitoring configuration')
m = mlflow()
if KEY in m['spec'].get('nodeSelector', {}) or items('nodes', '-l', KEY + '=' + VALUE):
    raise RuntimeError('Unsafe outage selector')
d = outages.get('deployment', 'mlflow', '-n', NS)
if d['spec'].get('strategy', {}).get('type') != 'Recreate' or d['spec']['replicas'] != 1:
    raise RuntimeError('Expected single-replica Recreate MLflow deployment')
collector = outages.get('opentelemetrycollector', 'gen-ai-trace-collector', '-n', 'redhat-ods-monitoring')
service = outages.get('service', 'gen-ai-trace-collector-collector', '-n', 'redhat-ods-monitoring')
exporter = collector['spec']['config']['exporters']['otlphttp/mlflow-tracing']
if exporter['headers']['X-MLFLOW-WORKSPACE'] != 'tracing' or exporter['headers']['x-mlflow-experiment-id'] != '1':
    raise RuntimeError('Expected original tracing experiment route')
before = {'oldBFF': identity(old[0]), 'image': IMAGE, 'playground': playground(), 'pvcs': outages.pvc_identity(),
          'monitoringSpec': dsci['spec']['monitoring'], 'mlflowSpec': m['spec'],
          'collectorUID': collector['metadata']['uid'], 'collectorServiceUID': service['metadata']['uid'],
          'collectorEndpoint': exporter['endpoint'], 'outageKey': KEY, 'outageValue': VALUE,
          'dependencies': dependency_state()}
with (ROOT / 'before.json').open('x') as f:
    json.dump(before, f, indent=2)
    f.write('\n')
emit({'step': 'baseline saved', 'oldBFF': before['oldBFF'], 'playground': before['playground']})
mlflow_attempted = monitoring_attempted = False
try:
    mlflow_attempted = True
    selector(True)
    wait_for('MLflow unavailable before BFF start', mlflow_down)
    monitoring_attempted = True
    outages.patch_scalar('dscinitialization', 'default-dsci', outages.DSCI_UID,
                         '/spec/monitoring/managementState', 'Managed', 'Removed')
    wait_for('both dependencies unavailable before BFF start', lambda s: s['platform'] is None and mlflow_down(s))

    # Exactly one intentional cold start. Eviction honors disruption budgets and
    # UID/resourceVersion preconditions; no Deployment annotation needs cleanup.
    current = outages.get('pod', old[0]['metadata']['name'], '-n', NS)
    if current is None or current['metadata']['uid'] != before['oldBFF']['uid']:
        raise RuntimeError('Original BFF changed before the intentional cold start')
    eviction = {'apiVersion': 'policy/v1', 'kind': 'Eviction',
                'metadata': {'name': current['metadata']['name'], 'namespace': NS},
                'deleteOptions': {'preconditions': {'uid': current['metadata']['uid'],
                                                    'resourceVersion': current['metadata']['resourceVersion']}}}
    subprocess.run(['oc', 'create', '--raw', '/api/v1/namespaces/' + NS + '/pods/' + current['metadata']['name'] + '/eviction', '-f', '-'],
                   input=json.dumps(eviction), text=True, capture_output=True, check=True, timeout=30)
    emit({'step': 'one intentional BFF cold start requested', 'evictedUID': before['oldBFF']['uid']})
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        check()
        ps = bff_pods()
        if len(ps) == 1 and ps[0]['metadata']['uid'] != before['oldBFF']['uid']:
            if ps[0]['spec']['containers'][0]['image'] != IMAGE:
                raise RuntimeError('Replacement BFF image changed')
            cs = ps[0].get('status', {}).get('containerStatuses', [])
            if any(c['restartCount'] for c in cs):
                raise RuntimeError('Replacement BFF failed startup')
            if cs and all(c['ready'] for c in cs):
                new_pod = identity(ps[0])
                break
        time.sleep(3)
    else:
        raise RuntimeError('Replacement BFF did not start while dependencies were down')
    s = dependency_state()
    lines = startup_logs()
    if s['platform'] is not None or not mlflow_down(s) or initialized(lines):
        raise RuntimeError('Dependencies were not both unavailable during cold startup')
    if not any('OTel config manager not initialized, retrying in background' in l for l in lines):
        raise RuntimeError('Expected initial discovery failure/retry log is missing')
    emit({'step': 'cold startup retry proven', 'BFF': new_pod, 'BFFLogs': lines, 'dependencies': s})
    until = time.monotonic() + 35
    while time.monotonic() < until:
        check()
        s = dependency_state()
        if s['platform'] is not None or not mlflow_down(s) or initialized(startup_logs()):
            raise RuntimeError('Both-down hold was not preserved')
        time.sleep(4)

    retry_restore(restore_monitoring)
    wait_for('platform recovered while MLflow remains unavailable', lambda s: platform_ready(s) and mlflow_down(s))
    until = time.monotonic() + 35
    while time.monotonic() < until:
        check()
        s = dependency_state()
        if not platform_ready(s) or not mlflow_down(s) or initialized(startup_logs()):
            raise RuntimeError('BFF initialized before both dependencies were ready')
        time.sleep(4)
    emit({'step': 'MLflow readiness still gates cold initialization', 'BFF': new_pod, 'BFFLogs': startup_logs()})
finally:
    # Try both restorations even if one fails; never strand the other dependency.
    errors = []
    for attempted, fn in [(monitoring_attempted, restore_monitoring), (mlflow_attempted, lambda: selector(False))]:
        if attempted:
            try:
                retry_restore(fn)
            except Exception as e:
                errors.append(str(e))
    if errors:
        raise RuntimeError('Dependency restoration error(s): ' + '; '.join(errors))


def fully_recovered(s):
    md = s['MLflowDeployment']
    available = any(c.get('type') == 'Available' and c.get('status') == 'True' for c in s['MLflow']['conditions'])
    c = outages.get('deployment', 'gen-ai-trace-collector-collector', '-n', 'redhat-ods-monitoring')
    cs = c.get('status', {})
    marked = c['spec']['template']['metadata'].get('annotations', {}).get(MARKER) == (s['platform'] or {}).get('uid')
    return (platform_ready(s) and available and s['MLflowReadyEndpoints'] > 0 and md['readyReplicas'] == 1
            and initialized(startup_logs()) and marked and cs.get('observedGeneration', 0) >= c['metadata']['generation']
            and all(cs.get(k, 0) == 1 for k in ['replicas', 'updatedReplicas', 'readyReplicas']))


wait_for('same cold-started BFF recovered after both dependencies returned', fully_recovered, 300)
check()
col = outages.get('opentelemetrycollector', 'gen-ai-trace-collector', '-n', 'redhat-ods-monitoring')
svc = outages.get('service', 'gen-ai-trace-collector-collector', '-n', 'redhat-ods-monitoring')
assert col['metadata']['uid'] == before['collectorUID'] and svc['metadata']['uid'] == before['collectorServiceUID']
assert mlflow()['spec'] == before['mlflowSpec']
assert outages.get('dscinitialization', 'default-dsci')['spec']['monitoring'] == before['monitoringSpec']
result = {'step': 'cold-start recovery infrastructure verified', 'BFF': new_pod,
          'BFFLogs': startup_logs(), 'playground': playground(), 'pvcs': outages.pvc_identity(),
          'collectorUID': col['metadata']['uid'], 'collectorServiceUID': svc['metadata']['uid'],
          'collectorGeneration': col['metadata']['generation'], 'dependencies': dependency_state(),
          'note': 'Fresh inference-to-MLflow trace verification is performed next; CR/route metadata was retained.'}
(ROOT / 'recovery.json').write_text(json.dumps(result, indent=2) + '\n')
emit(result)
