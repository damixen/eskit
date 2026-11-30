#!/usr/bin/env python3
"""Seed a disposable ESKit demo cluster. Run only against an empty demo dataset."""
import argparse
import json
import random
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError

COUNTS = {
    'cowrie': [900, 1100, 1200, 1300, 3000, 1100, 1200],
    'dionaea': [400, 450, 500, 550, 600, 500, 500],
    'redis': [200, 250, 300, 350, 400, 300, 300],
    'tanner': [600, 700, 800, 900, 1000, 800, 800],
}
PORTS = {'cowrie': 22, 'dionaea': 445, 'redis': 6379, 'tanner': 80}
EVENTS = {'cowrie': 'login_attempt', 'dionaea': 'connection',
          'redis': 'connection', 'tanner': 'http_request'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', default='http://127.0.0.1:9201')
    parser.add_argument('--start-date', type=date.fromisoformat, default=date(2026, 11, 22))
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--ground-truth', type=Path, default=Path(__file__).with_name('ground_truth.json'))
    args = parser.parse_args()
    base = args.url.rstrip('/')
    rng = random.Random(args.seed)

    def api(method, path, body=None, ndjson=False):
        data = None if body is None else (body.encode() if ndjson else json.dumps(body).encode())
        req = Request(base + path, data=data, method=method,
                      headers={'Content-Type': 'application/x-ndjson' if ndjson else 'application/json'})
        try:
            with urlopen(req, timeout=300) as response:
                return json.load(response)
        except HTTPError as exc:
            raise RuntimeError(f'{method} {path}: {exc.code} {exc.read().decode()}') from exc

    identity = api('GET', '/')
    if identity.get('cluster_name') != 'eskit-demo':
        raise SystemExit('Refusing to modify a cluster not named eskit-demo')
    uuid = identity['cluster_uuid']
    print(f'Demo cluster UUID: {uuid}')
    if api('GET', '/_cat/indices/demo-*?format=json&expand_wildcards=all'):
        raise SystemExit('Demo indices already exist; reset the demo cluster first.')
    repos = ['demo_daily', 'demo_archive', 'demo_backup']
    existing = api('GET', '/_snapshot/_all')
    for repo in repos:
        if repo in existing:
            if api('GET', f'/_snapshot/{repo}/_all')['snapshots']:
                raise SystemExit(f'Snapshots already exist in {repo}; reset first.')
            if existing[repo].get('type') != 'fs' or existing[repo]['settings'].get('location') != f'/mnt/snapshots/{repo}':
                raise SystemExit(f'Unexpected repository configuration: {repo}')
    def check_identity():
        current = api('GET', '/')
        if current.get('cluster_name') != 'eskit-demo' or current.get('cluster_uuid') != uuid:
            raise SystemExit('Cluster identity changed; aborting.')

    by_day = [[] for _ in range(7)]
    by_service = {s: [] for s in COUNTS}
    index_counts = {}
    for service, counts in COUNTS.items():
        for day, count in enumerate(counts):
            check_identity()
            d = args.start_date + timedelta(days=day)
            name = f'demo-{service}-{d:%Y.%m.%d}'
            api('PUT', '/' + name, {'settings': {'number_of_shards': 1, 'number_of_replicas': 0},
                'mappings': {'properties': {'@timestamp': {'type': 'date'}, 'service': {'type': 'keyword'},
                'event_type': {'type': 'keyword'}, 'src_ip': {'type': 'ip'}, 'dest_port': {'type': 'integer'}}}})
            for offset in range(0, count, 500):
                lines = []
                for i in range(offset, min(offset + 500, count)):
                    ts = datetime.combine(d, datetime.min.time(), tzinfo=timezone.utc) + timedelta(seconds=rng.randrange(86400))
                    lines.extend([json.dumps({'index': {'_index': name, '_id': str(i)}}), json.dumps({
                        '@timestamp': ts.isoformat(), 'service': service, 'event_type': EVENTS[service],
                        'src_ip': f'192.0.2.{rng.randint(1,254)}', 'dest_port': PORTS[service]})])
                check_identity()
                result = api('POST', '/_bulk', '\n'.join(lines) + '\n', ndjson=True)
                if result.get('errors'):
                    raise RuntimeError(f'Bulk indexing failed for {name}: ' + str([x for x in result['items'] if x['index'].get('error')][:3]))
            api('POST', f'/{name}/_refresh')
            actual = api('GET', f'/{name}/_count')['count']
            if actual != count:
                raise RuntimeError(f'{name}: expected {count}, got {actual}')
            index_counts[name] = count
            by_day[day].append(name)
            by_service[service].append(name)
            print(f'{name}: {count} documents')
    for repo in repos:
        check_identity()
        api('PUT', f'/_snapshot/{repo}', {'type': 'fs', 'settings': {'location': f'/mnt/snapshots/{repo}'}})
    snapshots = []
    def snapshot(repo, name, indices):
        check_identity()
        result = api('PUT', f'/_snapshot/{repo}/{name}?wait_for_completion=true',
                     {'indices': ','.join(indices), 'include_global_state': False})['snapshot']
        if result['state'] != 'SUCCESS' or set(result['indices']) != set(indices):
            raise RuntimeError(f'Snapshot failed or mismatched: {repo}/{name}')
        snapshots.append({'repository': repo, 'snapshot': name, 'indices': sorted(indices), 'index_count': len(indices)})
        print(f'{repo}/{name}: {len(indices)} indices')
    for day, indices in enumerate(by_day, 1):
        snapshot('demo_daily', f'day-{day:02}', indices)
    snapshot('demo_archive', 'cowrie-weekly', by_service['cowrie'])
    snapshot('demo_archive', 'network-weekly', by_service['cowrie'] + by_service['dionaea'])
    snapshot('demo_archive', 'full-weekly', list(index_counts))
    snapshot('demo_backup', 'full-backup', list(index_counts))
    truth = {'cluster_uuid': uuid, 'seed': args.seed, 'start_date': str(args.start_date),
             'total_documents': sum(index_counts.values()), 'index_counts': index_counts,
             'largest_indices': [n for n,c in index_counts.items() if c == max(index_counts.values())],
             'snapshots': snapshots, 'largest_snapshots': [s for s in snapshots if s['index_count'] == max(x['index_count'] for x in snapshots)]}
    args.ground_truth.write_text(json.dumps(truth, indent=2) + '\n')
    print(f'Complete: {len(index_counts)} indices, {truth["total_documents"]} documents, {len(snapshots)} snapshots. Ground truth: {args.ground_truth}')


if __name__ == '__main__':
    main()
