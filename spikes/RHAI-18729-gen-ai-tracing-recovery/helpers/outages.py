#!/usr/bin/env python3
"""Guarded, one-at-a-time dependency outages. Never deletes PVCs or workloads.

Records config before mutations; restores the original scalar in finally, including
on SIGTERM/SIGINT. All other resource fields are preserved by JSON Patch.
"""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import time

ROOT = Path(__file__).resolve().parent
SERVER = os.environ.get('TRACING_TEST_API_SERVER', '')
DSCI_UID = os.environ.get('TRACING_TEST_DSCI_UID', '')
MLFLOW_UID = os.environ.get('TRACING_TEST_MLFLOW_UID', '')
MONITOR_NS_UID = os.environ.get('TRACING_TEST_MONITOR_NS_UID', '')
PROJECT_UID = os.environ.get('TRACING_TEST_PROJECT_UID', '')


def emit(v):
    print(json.dumps({'time': datetime.datetime.now(datetime.timezone.utc).isoformat(), **v}), flush=True)


def oc(*args):
    return subprocess.check_output(['oc', *args], text=True, stderr=subprocess.PIPE, timeout=30)


def get(*args):
    raw = oc('get', *args, '--ignore-not-found', '-o', 'json').strip()
    return json.loads(raw) if raw else None


def guard():
    required = {'TRACING_TEST_API_SERVER': SERVER, 'TRACING_TEST_DSCI_UID': DSCI_UID,
                'TRACING_TEST_MLFLOW_UID': MLFLOW_UID, 'TRACING_TEST_MONITOR_NS_UID': MONITOR_NS_UID,
                'TRACING_TEST_PROJECT_UID': PROJECT_UID}
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise RuntimeError('Set approved-target environment variables: ' + ', '.join(missing))
    if not SERVER.startswith('https://') or '@' in SERVER:
        raise RuntimeError('Expected an HTTPS API server without embedded credentials')
    if oc('whoami', '--show-server').strip() != SERVER:
        raise RuntimeError('Unexpected cluster')
    for name, uid in [('tracing', PROJECT_UID), ('redhat-ods-monitoring', MONITOR_NS_UID)]:
        obj = get('namespace', name)
        if obj is None or obj['metadata']['uid'] != uid:
            raise RuntimeError('Namespace absent or replaced: ' + name)


def pod_identity():
    values = []
    for ns, selector in [('redhat-ods-applications', 'deployment=gen-ai-ui'), ('tracing', 'app=ogx')]:
        for p in get('pods', '-n', ns, '-l', selector)['items']:
            values.append({'namespace': ns, 'name': p['metadata']['name'], 'uid': p['metadata']['uid'],
                           'restarts': {c['name']: c['restartCount'] for c in p.get('status', {}).get('containerStatuses', [])}})
    return values


def pvc_identity():
    values = []
    for ns in ['redhat-ods-applications', 'redhat-ods-monitoring']:
        for p in get('pvc', '-n', ns)['items']:
            if ns == 'redhat-ods-applications' and p['metadata']['name'] != 'mlflow-pvc':
                continue
            values.append({'namespace': ns, 'name': p['metadata']['name'], 'uid': p['metadata']['uid'],
                           'pv': p['spec'].get('volumeName')})
    return sorted(values, key=lambda v: (v['namespace'], v['name']))


def summarize(obj):
    if obj is None:
        return None
    return {'uid': obj['metadata']['uid'], 'generation': obj['metadata'].get('generation'),
            'resourceVersion': obj['metadata']['resourceVersion'],
            'created': obj['metadata'].get('creationTimestamp'),
            'specHash': hashlib.sha256(json.dumps(obj.get('spec', {}), sort_keys=True).encode()).hexdigest(),
            'podAnnotations': obj.get('spec', {}).get('template', {}).get('metadata', {}).get('annotations', {}),
            'observedGeneration': obj.get('status', {}).get('observedGeneration', 0),
            'updatedReplicas': obj.get('status', {}).get('updatedReplicas', 0),
            'deleting': bool(obj['metadata'].get('deletionTimestamp')),
            'replicas': obj.get('spec', {}).get('replicas'),
            'readyReplicas': obj.get('status', {}).get('readyReplicas', 0),
            'availableReplicas': obj.get('status', {}).get('availableReplicas', 0),
            'conditions': obj.get('status', {}).get('conditions', [])}


def state():
    return {
        'platformCollector': summarize(get('opentelemetrycollector', 'data-science-collector', '-n', 'redhat-ods-monitoring')),
        'genAICollector': summarize(get('opentelemetrycollector', 'gen-ai-trace-collector', '-n', 'redhat-ods-monitoring')),
        'genAICollectorService': summarize(get('service', 'gen-ai-trace-collector-collector', '-n', 'redhat-ods-monitoring')),
        'mlflowDeployment': summarize(get('deployment', 'mlflow', '-n', 'redhat-ods-applications')),
        'genAICollectorDeployment': summarize(get('deployment', 'gen-ai-trace-collector-collector', '-n', 'redhat-ods-monitoring')),
        'collectorServiceAccount': summarize(get('serviceaccount', 'data-science-collector-collector', '-n', 'redhat-ods-monitoring')),
    }


def logs(since):
    raw = oc('logs', 'deployment/gen-ai-ui', '-n', 'redhat-ods-applications', '--since-time=' + since, '--timestamps')
    return [line for line in raw.splitlines() if any(s in line for s in [
        'tracing dependencies absent or disabled', 'OTel config manager initialized after background retry',
        'OTel config manager configuration changed', 'failed to reconcile gen-ai collector routes',
        'reconciled gen-ai collector routes', 'refusing tracing configuration'])]


def patch_scalar(kind, name, uid, path, expected, value):
    guard()
    obj = get(kind, name)
    if obj is None or obj['metadata']['uid'] != uid:
        raise RuntimeError('Resource absent or replaced: ' + kind)
    current = obj
    for part in path.strip('/').split('/'):
        current = current[part]
    if current == value:
        emit({'step': 'already at requested value', 'kind': kind, 'path': path, 'value': value})
        return
    if current != expected:
        raise RuntimeError('Unexpected value; preserving concurrent change: ' + kind)
    patch = [{'op': 'test', 'path': '/metadata/uid', 'value': uid},
             {'op': 'test', 'path': '/metadata/resourceVersion', 'value': obj['metadata']['resourceVersion']},
             {'op': 'test', 'path': path, 'value': expected},
             {'op': 'replace', 'path': path, 'value': value}]
    result = json.loads(oc('patch', kind, name, '--type=json', '-p', json.dumps(patch), '-o', 'json'))
    emit({'step': 'patched', 'kind': kind, 'path': path, 'value': value,
          'generation': result['metadata'].get('generation')})


def snapshot():
    guard()
    dsci = get('dscinitialization', 'default-dsci')
    mlflow = get('mlflow', 'mlflow')
    if dsci['metadata']['uid'] != DSCI_UID or mlflow['metadata']['uid'] != MLFLOW_UID:
        raise RuntimeError('Dependency resource replaced')
    if dsci['spec']['monitoring']['managementState'] != 'Managed' or mlflow['spec']['replicas'] != 1:
        raise RuntimeError('Expected healthy original state not present')
    emit({'step': 'snapshot', 'server': SERVER, 'dsci': dsci, 'mlflow': mlflow,
          'pods': pod_identity(), 'pvcs': pvc_identity(), 'state': state()})


def ready(kind, s):
    if kind == 'monitoring':
        c = s['platformCollector']
        d = s['genAICollectorDeployment']
        return (c is not None and not c['deleting'] and any(
            x.get('type') == 'Ready' and x.get('status') == 'True' and
            x.get('observedGeneration', c['generation']) >= c['generation'] for x in c['conditions'])
            and d is not None and d['podAnnotations'].get('gen-ai.opendatahub.io/platform-collector-uid') == c['uid']
            and d['observedGeneration'] >= d['generation'] and d['replicas'] == 1
            and d['updatedReplicas'] == 1 and d['readyReplicas'] == 1)
    d = s['mlflowDeployment']
    return d is not None and d['replicas'] == 1 and d['readyReplicas'] >= 1 and d['availableReplicas'] >= 1


def cycle(kind):
    guard()
    saved = json.loads((ROOT / 'snapshot.json').read_text())
    baseline_pods, baseline_pvcs = saved['pods'], saved['pvcs']
    if pod_identity() != baseline_pods or pvc_identity() != baseline_pvcs:
        raise RuntimeError('Baseline Pod or storage identity changed before outage')
    if kind != 'monitoring':
        raise RuntimeError('Use mlflow_outage.py: this cluster does not support MLflow replicas=0')
    target = ('dscinitialization', 'default-dsci', DSCI_UID, '/spec/monitoring/managementState', 'Managed', 'Removed')
    since = datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00', 'Z')
    attempted = False
    try:
        attempted = True
        patch_scalar(*target)
        deadline = time.monotonic() + 180
        previous = None
        while time.monotonic() < deadline:
            s = state()
            log_lines = logs(since)
            if s != previous:
                emit({'step': 'outage observation', 'kind': kind, 'state': s})
                previous = s
            if pod_identity() != baseline_pods or pvc_identity() != baseline_pvcs:
                raise RuntimeError('BFF/playground or storage changed during outage')
            down = s['platformCollector'] is None
            if down and any('tracing dependencies absent or disabled' in l for l in log_lines):
                emit({'step': 'outage proven', 'kind': kind, 'BFFLogs': log_lines,
                      'pods': pod_identity(), 'pvcs': pvc_identity(), 'state': s})
                break
            time.sleep(4)
        else:
            raise RuntimeError('Dependency loss/BFF withdrawal was not observed within the outage limit')
    finally:
        if attempted:
            for attempt in range(5):
                try:
                    patch_scalar(*target[:4], target[5], target[4])
                    break
                except Exception as e:
                    emit({'step': 'restore retry', 'kind': kind, 'attempt': attempt + 1, 'error': str(e)})
                    if attempt == 4:
                        raise
                    time.sleep(3)
    deadline = time.monotonic() + 300
    previous = None
    while time.monotonic() < deadline:
        s = state()
        lines = logs(since)
        if s != previous:
            emit({'step': 'recovery observation', 'kind': kind, 'state': s})
            previous = s
        if pod_identity() != baseline_pods or pvc_identity() != baseline_pvcs:
            raise RuntimeError('BFF/playground or storage changed during recovery')
        if ready(kind, s) and any('OTel config manager initialized after background retry' in l for l in lines):
            emit({'step': 'dependency recovered', 'kind': kind, 'BFFLogs': lines,
                  'pods': pod_identity(), 'pvcs': pvc_identity(), 'state': s})
            return
        time.sleep(4)
    raise RuntimeError('Dependency/BFF recovery not observed in the recovery window; configuration is restored')


def interrupted(signum, frame):
    raise RuntimeError('Interrupted by signal ' + str(signum))


signal.signal(signal.SIGTERM, interrupted)
signal.signal(signal.SIGINT, interrupted)
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['snapshot', 'cycle-monitoring', 'restore-monitoring', 'status'])
    args = parser.parse_args()
    if args.command == 'snapshot':
        snapshot()
    elif args.command.startswith('cycle-'):
        cycle(args.command.removeprefix('cycle-'))
    elif args.command == 'restore-monitoring':
        patch_scalar('dscinitialization', 'default-dsci', DSCI_UID, '/spec/monitoring/managementState', 'Removed', 'Managed')
    else:
        guard()
        emit({'step': 'status', 'pods': pod_identity(), 'pvcs': pvc_identity(), 'state': state()})


if __name__ == '__main__':
    main()
