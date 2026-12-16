"""Presentation-only projections. Never use a paginated result to authorize a task action."""
from contextlib import closing
import hashlib
import json
import sqlite3
import time

from archive import TaskScopeChanged


def disk_pauses(data):
    try:
        records = json.loads((data / 'disk-paused.json').read_text(encoding='utf-8'))
        return records if isinstance(records, dict) else {}
    except (OSError, ValueError):
        return {}


def disk_paused(resource, records):
    # The guard writes its intent before qB acknowledges the stop.
    record = records.get(resource['hash'])
    return (isinstance(record, dict) and resource['progress'] < 1 and
            resource['state'] in {'stoppedDL', 'pausedDL', 'stoppedUP', 'pausedUP'} and
            all(record.get(k) is not None and resource.get(k) == record[k]
                for k in ('category', 'save_path', 'added_on')))


def needs_check(job):
    return (job['state'] == 'failed' or
            job['state'] == 'queued' and job.get('terminal_proven') and bool(job.get('error')) or
            job['state'] not in {'published', 'cancelled'} and job.get('error') in {'upload_unconfirmed', 'move_pending'})


def action_warning(action):
    return action['state'] == 'blocked' or bool(action['error'])


def history_revision(group):
    """Detect changes since rendering a historical group, before previewing its current scope."""
    members = [(j['id'], j['state'], j.get('added_on'), j.get('dest')) for j in group['uploads']]
    current = [group['id'], group['series_id'], group.get('monitored'), members,
               [r['hash'] for r in group['resources']], group['action'], group['resource_actions']]
    return hashlib.sha256(json.dumps(current, sort_keys=True).encode()).hexdigest()[:24]


def alerts(data, recent):
    """A recent live count or a cheap local estimate, never an upstream fan-out from metrics."""
    now = time.time()
    if recent and 0 <= now - recent['at'] < 30:
        return recent
    path = data / 'uploads.sqlite3'
    if not path.exists():
        return None
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=.05)) as db:
            db.row_factory = sqlite3.Row
            columns = {r[1] for r in db.execute('PRAGMA table_info(jobs)')}
            groups = set()
            if columns:
                selected = ['j.'+k for k in ('state','error','terminal_proven') if k in columns]
                join = ''
                if 'parent_id' in columns:
                    join = ' LEFT JOIN jobs p ON p.id=j.parent_id' + (' AND p.hidden=0' if 'hidden' in columns else '')
                for key in ('id','torrent_hash','tvdb_id'):
                    if key in columns:
                        selected.append(f'COALESCE(p.{key},j.{key}) AS {key}' if join else 'j.'+key)
                visible = 'j.hidden=0 AND ' if 'hidden' in columns else ''
                sql = 'SELECT ' + ','.join(selected) + ' FROM jobs j' + join + ' WHERE ' + visible + "(j.state='failed' OR j.error IS NOT NULL)"
                for row in db.execute(sql):
                    job = dict(row)
                    if needs_check(job):
                        groups.add('series:'+str(job['tvdb_id']) if job.get('tvdb_id') else
                                   'torrent:'+job['torrent_hash'] if job.get('torrent_hash') else
                                   'job:'+job['id'])
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='task_actions'").fetchone():
                for row in db.execute("SELECT payload FROM task_actions WHERE state='blocked' OR "
                                      "(state!='released' AND error IS NOT NULL AND NOT (action='delete' AND state='done'))"):
                    groups.add(json.loads(row[0])['group'])
            return {'count':len(groups), 'at':now, 'local':True}
    except (sqlite3.Error, ValueError, OSError, KeyError, TypeError):
        return None


def classify(group):
    jobs = group['uploads']
    actions = list(group['resource_actions'].values())
    if group['action']:
        actions.append(group['action'])
    if any(action_warning(a) for a in actions) or any(needs_check(j) for j in jobs):
        return 'attention'
    if any(a['state'] == 'pending' for a in actions) or any(j['state'] not in {'published','cancelled'} for j in jobs):
        return 'active'
    if group['resources']:
        return 'active'
    return 'history'


def select(groups, scope, target, cursor, limit, order):
    if scope == 'detail':
        if target not in groups:
            raise TaskScopeChanged('任务归属已变化，请刷新任务列表。')
        return [groups[target]], {}
    if not scope:
        return list(groups.values()), {}
    active, history = [], []
    for group in groups.values():
        group['section'] = classify(group)
        if group['section'] == 'history':
            # The DB order is record order, not the time of publication. A cancelled
            # action with no remaining job sorts behind the jobs by its stable ID.
            latest = max((order[j['id']] for j in group['uploads']), default=0)
            history.append((latest, group['id'], len(group['uploads'])))
        else:
            active.append(group)
    history.sort(reverse=True)
    metadata = {'history_count':len(history),
                'history_version':hashlib.sha256(json.dumps(history).encode()).hexdigest()[:20]}
    if scope == 'active':
        return active, metadata
    start = 0
    if cursor:
        start = next((n+1 for n, (_, key, _) in enumerate(history) if key == cursor), None)
        if start is None:
            raise TaskScopeChanged('历史记录已变化，请重新加载。')
    page = history[start:start + limit]
    metadata['next_cursor'] = page[-1][1] if start + len(page) < len(history) else None
    return [groups[key] for _, key, _ in page], metadata


def summarize(group, expanded):
    resources, jobs = group['resources'], group['uploads']
    if any(r.get('files_unavailable') or r.get('disk_paused') or r['state'] in {'error','missingFiles'} for r in resources):
        group['section'] = 'attention'
    elif (group['section'] == 'active' and resources and not group['waiting_video']
          and all(r['progress'] >= 1 for r in resources)
          and all(j['state'] == 'published' for j in jobs)
          and not any(a and a['state'] == 'pending' for a in [group['action'], *group['resource_actions'].values()])):
        group['section'] = 'seeding'
    group['stats'] = {
        'total':len(jobs),
        'published':sum(j['state'] == 'published' for j in jobs),
        'videos':sum(j['state'] == 'published' and not j.get('parent_id') for j in jobs),
        'cancelled':sum(j['state'] == 'cancelled' for j in jobs),
        'failed':sum(j['state'] == 'failed' for j in jobs),
        'checks':sum(j['state'] != 'failed' and needs_check(j) for j in jobs),
    }
    # One inline file keeps its retry controls. A collapsed pack never includes
    # its full job and file arrays; an open pack refreshes inside the same poll.
    group['multiple'] = (group['file_count'] is None or group['file_count'] > 1
                         or len(resources) > 1 or any(len(r['files']) > 1 for r in resources))
    group['lazy'] = group['multiple'] and not expanded
    # A published, standalone, single-file transfer has no inline controls.
    # Avoid sending two copies of all paths, job fields and resource metadata.
    published = (not group['multiple'] and not group['tvdb_id'] and jobs and jobs[0]['state'] == 'published'
                 and group['section'] in {'seeding','history'} and not group['resource_actions'])
    if group['lazy'] or published:
        group['uploads'] = []
        group['resources'] = [{k:r[k] for k in ('hash','progress','state','size','dlspeed','disk_paused','files_unavailable')}
                              | {'files':[], 'uploads':[]}
                              for r in resources]
