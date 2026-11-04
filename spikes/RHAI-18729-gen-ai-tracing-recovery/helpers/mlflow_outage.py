#!/usr/bin/env python3
"""Bounded MLflow service outage; replicas=0 is forbidden by this cluster's CRD.

Temporarily add a node-selector key matching no nodes. SQLite's Recreate strategy
stops the old server before attempting the unschedulable replacement. Preserve
CR, Service, PVC/PV, namespace, and data. Always restore only our selector key.
"""
import datetime
import json
from pathlib import Path
import time
import outages

ROOT = Path(__file__).resolve().parent
KEY = 'gen-ai.opendatahub.io/recovery-outage'
VALUE = 'auth-fix-' + datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
UID = outages.MLFLOW_UID
since = datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00', 'Z')
saved = json.loads((ROOT / 'snapshot.json').read_text())


def emit(v):
    outages.emit(v)


def check():
    outages.guard()
    if outages.pod_identity() != saved['pods'] or outages.pvc_identity() != saved['pvcs']:
        raise RuntimeError('BFF/playground or persistent storage changed')


def mlflow():
    obj = outages.get('mlflow', 'mlflow')
    if obj is None or obj['metadata']['uid'] != UID:
        raise RuntimeError('MLflow CR absent or replaced')
    return obj


def mutate(enable_outage):
    if enable_outage:
        check()
    else:
        outages.guard()  # Restore even if a BFF/playground test invariant failed.
    obj = mlflow()
    selector = obj['spec'].get('nodeSelector', {})
    patch = [{'op': 'test', 'path': '/metadata/uid', 'value': UID},
             {'op': 'test', 'path': '/metadata/resourceVersion', 'value': obj['metadata']['resourceVersion']}]
    pointer = '/spec/nodeSelector/' + KEY.replace('~', '~0').replace('/', '~1')
    if enable_outage:
        if KEY in selector:
            raise RuntimeError('Outage selector already exists')
        if 'nodeSelector' not in obj['spec']:
            patch.append({'op': 'add', 'path': '/spec/nodeSelector', 'value': {KEY: VALUE}})
        else:
            patch.append({'op': 'add', 'path': pointer, 'value': VALUE})
    else:
        if KEY not in selector:
            emit({'step': 'selector already restored'})
            return
        if selector[KEY] != VALUE:
            raise RuntimeError('Outage selector changed concurrently; refusing to overwrite')
        patch.append({'op': 'test', 'path': pointer, 'value': VALUE})
        if len(selector) == 1 and 'nodeSelector' not in before['spec']:
            patch.append({'op': 'remove', 'path': '/spec/nodeSelector'})
        else:
            patch.append({'op': 'remove', 'path': pointer})
    result = json.loads(outages.oc('patch', 'mlflow', 'mlflow', '--type=json', '-p', json.dumps(patch), '-o', 'json'))
    emit({'step': 'MLflow selector patched', 'outage': enable_outage,
          'generation': result['metadata']['generation'], 'selector': result['spec'].get('nodeSelector')})


def sample():
    obj = mlflow()
    d = outages.get('deployment', 'mlflow', '-n', 'redhat-ods-applications')
    slices = outages.get('endpointslices.discovery.k8s.io', '-n', 'redhat-ods-applications', '-l', 'kubernetes.io/service-name=mlflow') or {'items': []}
    ready = sum(e.get('conditions', {}).get('ready') is not False
                for s in slices['items'] for e in (s.get('endpoints') or []))
    return {'MLflowUID': obj['metadata']['uid'], 'MLflowGeneration': obj['metadata']['generation'],
            'MLflowConditions': obj.get('status', {}).get('conditions', []),
            'MLflowObservedGeneration': obj.get('status', {}).get('observedGeneration'),
            'selector': obj['spec'].get('nodeSelector'), 'readyServiceEndpoints': ready,
            'deployment': outages.summarize(d)}


check()
before = mlflow()
if KEY in before['spec'].get('nodeSelector', {}):
    raise RuntimeError('Refusing to overwrite an existing outage selector')
if (outages.get('nodes', '-l', KEY + '=' + VALUE) or {'items': []})['items']:
    raise RuntimeError('The temporary selector unexpectedly matches a node')
d = outages.get('deployment', 'mlflow', '-n', 'redhat-ods-applications')
if d['spec'].get('strategy', {}).get('type') != 'Recreate' or d['spec']['replicas'] != 1:
    raise RuntimeError('Expected single-replica Recreate strategy not present')
record = {'time': since, 'method': 'temporary unmatched MLflow CR node selector; no scale-to-zero CR support',
          'MLflowUID': UID, 'originalSelectorPresent': 'nodeSelector' in before['spec'],
          'originalSelector': before['spec'].get('nodeSelector'), 'outageKey': KEY, 'outageValue': VALUE,
          'deploymentUID': d['metadata']['uid'], 'strategy': d['spec']['strategy'],
          'pods': outages.pod_identity(), 'pvcs': outages.pvc_identity(), 'state': sample()}
with (ROOT / ('mlflow-outage-before-' + VALUE + '.json')).open('x') as f:
    json.dump(record, f, indent=2)
    f.write('\n')
emit({'step': 'MLflow outage configured', **record})
attempted = False
try:
    attempted = True
    mutate(True)
    deadline = time.monotonic() + 180
    unavailable_since = None
    previous = None
    while time.monotonic() < deadline:
        check()
        s = sample()
        if s != previous:
            emit({'step': 'MLflow outage observation', 'state': s})
            previous = s
        down = (s['readyServiceEndpoints'] == 0 and s['deployment']['readyReplicas'] == 0
                and any(c.get('type') == 'Available' and c.get('status') == 'False'
                        for c in s['MLflowConditions']))
        if down:
            if unavailable_since is None:
                unavailable_since = time.monotonic()
                emit({'step': 'MLflow unavailable', 'state': s})
            if time.monotonic() - unavailable_since >= 45:
                emit({'step': 'MLflow outage proven', 'unavailableSeconds': round(time.monotonic() - unavailable_since, 1),
                      'state': s, 'BFFLogs': outages.logs(since), 'pods': outages.pod_identity(), 'pvcs': outages.pvc_identity()})
                break
        else:
            unavailable_since = None
        time.sleep(4)
    else:
        raise RuntimeError('MLflow unavailability was not proven within the outage limit')
finally:
    if attempted:
        for attempt in range(5):
            try:
                mutate(False)
                break
            except Exception as e:
                emit({'step': 'MLflow selector restore retry', 'attempt': attempt + 1, 'error': str(e)})
                if attempt == 4:
                    raise
                time.sleep(3)

deadline = time.monotonic() + 300
previous = None
while time.monotonic() < deadline:
    check()
    s = sample()
    if s != previous:
        emit({'step': 'MLflow recovery observation', 'state': s})
        previous = s
    d = s['deployment']
    if (s['readyServiceEndpoints'] > 0 and d['readyReplicas'] == 1 and d['updatedReplicas'] == 1
            and d['observedGeneration'] >= d['generation']
            and any(c.get('type') == 'Available' and c.get('status') == 'True'
                    and c.get('observedGeneration', s['MLflowGeneration']) >= s['MLflowGeneration']
                    for c in s['MLflowConditions'])):
        emit({'step': 'MLflow recovered', 'state': s, 'BFFLogs': outages.logs(since),
              'pods': outages.pod_identity(), 'pvcs': outages.pvc_identity()})
        break
    time.sleep(4)
else:
    raise RuntimeError('MLflow did not become ready in the recovery window; selector was restored')
