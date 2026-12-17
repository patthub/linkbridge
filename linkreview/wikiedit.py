"""Write reviewed decisions to Wikidata with the reviewer's own Wikimedia account (OAuth 2.0).

The edits are the QuickStatements lines of review.quickstatements(), turned into one wbeditentity call per item:
CREATE blocks make new items, lines on an existing QID add statements to it. Nothing is sent without a preview
confirmed in the review page; every attempt is appended to OUT_DIR/edits.jsonl.

Configuration (environment only; tokens and secrets are never written to disk):
  LINKREVIEW_WIKI           test (default: test.wikidata.org) or wikidata (www.wikidata.org)
  WIKIMEDIA_CLIENT_ID       OAuth 2.0 consumer registered on meta.wikimedia.org (confidential client)
  WIKIMEDIA_CLIENT_SECRET
  LINKREVIEW_CALLBACK       callback registered with the consumer, default http://localhost:PORT/auth/callback
  WIKIMEDIA_ACCESS_TOKEN    instead of the login flow: access token of an owner-only consumer (one person, testing)
  WIKIMEDIA_ACCESS_TOKEN_FILE  the same, read from a file (keep it outside any repository, readable only by you)

On test.wikidata.org property and item ids differ from Wikidata, so only labels and descriptions of new items are
sent there; statements are listed as skipped.
"""
import json, os, re, secrets, time, urllib.parse, urllib.request
from pathlib import Path
from . import core

WIKIS = {'test': 'https://test.wikidata.org', 'wikidata': 'https://www.wikidata.org'}
META = 'https://meta.wikimedia.org/w/rest.php/oauth2/'
SUMMARY = 'linkreview: reviewed decision ({id})'


def config(port=8765):
    wiki = os.environ.get('LINKREVIEW_WIKI', 'test')
    if wiki not in WIKIS:
        raise SystemExit(f'LINKREVIEW_WIKI must be one of {", ".join(WIKIS)}')
    return {'wiki': wiki, 'site': WIKIS[wiki], 'client_id': os.environ.get('WIKIMEDIA_CLIENT_ID', ''),
            'client_secret': os.environ.get('WIKIMEDIA_CLIENT_SECRET', ''),
            'callback': os.environ.get('LINKREVIEW_CALLBACK', f'http://localhost:{port}/auth/callback'),
            'owner_token': os.environ.get('WIKIMEDIA_ACCESS_TOKEN', '') or _read(os.environ.get('WIKIMEDIA_ACCESS_TOKEN_FILE', ''))}


def _read(path):
    if not path:
        return ''
    f = Path(path).expanduser()
    if f.stat().st_mode & 0o077:
        raise SystemExit(f'{f} is readable by other users: chmod 600 {f}')
    return f.read_text(encoding='utf-8').strip()


# ---- QuickStatements V1 -> wbeditentity data

def _value(v):
    if m := re.fullmatch(r'Q([1-9]\d*)', v):
        return {'type': 'wikibase-entityid', 'value': {'entity-type': 'item', 'numeric-id': int(m[1]), 'id': v}}
    if m := re.fullmatch(r'([a-z][a-z-]*):"(.*)"', v):
        return {'type': 'monolingualtext', 'value': {'language': m[1], 'text': m[2]}}
    if m := re.fullmatch(r'([+-]\d{4,}-\d\d-\d\dT00:00:00Z)/(\d+)', v):
        return {'type': 'time', 'value': {'time': m[1], 'precision': int(m[2]), 'timezone': 0, 'before': 0, 'after': 0,
                                          'calendarmodel': 'http://www.wikidata.org/entity/Q1985727'}}
    if m := re.fullmatch(r'"(.*)"', v):
        return {'type': 'string', 'value': m[1]}
    raise ValueError(f'unsupported QuickStatements value: {v}')


def _snak(p, v):
    return {'snaktype': 'value', 'property': p, 'datavalue': _value(v)}


def parse(lines):
    """QuickStatements V1 lines -> [{'qid': None for a new item, 'labels', 'descriptions', 'claims': [(p, v, refs)]}]."""
    edits = []
    for line in lines:
        f = line.split('\t')
        if f == ['CREATE']:
            edits.append({'qid': None, 'labels': {}, 'descriptions': {}, 'claims': []})
            continue
        subj, prop, val, refs = f[0], f[1], f[2], list(zip(f[3::2], f[4::2]))
        if subj == 'LAST':
            e = edits[-1]
        elif edits and edits[-1]['qid'] == subj:
            e = edits[-1]
        else:
            e = {'qid': subj, 'labels': {}, 'descriptions': {}, 'claims': []}
            edits.append(e)
        if prop[0] in 'LD' and not prop.startswith('P'):
            e['labels' if prop[0] == 'L' else 'descriptions'][prop[1:]] = _value(val)['value']
        else:
            e['claims'].append((prop, val, refs))
    return edits


def entity(edit, statements=True):
    data = {'labels': {l: {'language': l, 'value': v} for l, v in edit['labels'].items()},
            'descriptions': {l: {'language': l, 'value': v} for l, v in edit['descriptions'].items()}}
    if statements and edit['claims']:
        data['claims'] = [{'type': 'statement', 'rank': 'normal', 'mainsnak': _snak(p, v),
                           **({'references': [{'snaks': {'P' + sp[1:]: [_snak('P' + sp[1:], sv)] for sp, sv in refs}}]} if refs else {})}
                          for p, v, refs in edit['claims']]
    return {k: v for k, v in data.items() if v}


# ---- OAuth 2.0 and the action API

def _http(url, data=None, token=None, timeout=60):
    headers = {'User-Agent': core.user_agent()}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    with urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=timeout) as r:
        return json.load(r)


def login_url(cfg, state):
    return META + 'authorize?' + urllib.parse.urlencode({'response_type': 'code', 'client_id': cfg['client_id'],
                                                          'redirect_uri': cfg['callback'], 'state': state})


def exchange(cfg, code, http=_http):
    """Authorization code -> access token (confidential client: the secret stays in the server)."""
    return http(META + 'access_token', {'grant_type': 'authorization_code', 'code': code, 'client_id': cfg['client_id'],
                                        'client_secret': cfg['client_secret'], 'redirect_uri': cfg['callback']})['access_token']


def username(token, http=_http):
    return http(META + 'resource/profile', token=token)['username']


class Api:
    def __init__(self, site, token, http=_http, sleep=time.sleep):
        self.url, self.token, self.http, self.sleep = site + '/w/api.php', token, http, sleep

    def call(self, params, post=False, attempts=4):
        p = {**params, 'format': 'json', 'formatversion': 2, 'maxlag': 5}
        for i in range(attempts):
            j = self.http(self.url, p, self.token) if post else self.http(self.url + '?' + urllib.parse.urlencode(p), token=self.token)
            err = j.get('error')
            if err and err.get('code') == 'maxlag' and i < attempts - 1:   # servers busy: wait as Wikimedia asks
                self.sleep(5 * (i + 1))
                continue
            if err:
                raise RuntimeError(err.get('info') or err.get('code'))
            return j
        raise RuntimeError('Wikidata is lagging; try again later')

    def csrf(self):
        return self.call({'action': 'query', 'meta': 'tokens'})['query']['tokens']['csrftoken']


def plan(results, decisions, types, wiki, sent, today=None):
    """Edits that the current decisions imply and that were not sent yet. One entry per decision."""
    from .review import quickstatements
    today = today or time.strftime('%Y-%m-%d')
    out = []
    for r in results:
        d = decisions.get(r['id'])
        if not d or sent.get(r['id']) == d['created_at']:
            continue
        lines = quickstatements(r, d, types, today)
        if not lines:
            continue
        edits, skipped = parse(lines), []
        if wiki == 'test':   # ids differ on test.wikidata.org: send labels and descriptions of new items only
            skipped = [l for l in lines if not re.match(r'(CREATE|LAST\t[LD][a-z])', l)]
            edits = [e for e in edits if e['qid'] is None]
        if edits:
            out.append({'id': r['id'], 'name': r['name'], 'decided_at': d['created_at'], 'lines': lines, 'skipped': skipped,
                        'edits': [{'qid': e['qid'], 'data': entity(e, statements=wiki != 'test')} for e in edits]})
    return out


def load_sent(out_dir):
    """id -> created_at of the decision last sent successfully; id -> QID of the item created for it."""
    sent, created = {}, {}
    f = Path(out_dir) / 'edits.jsonl'
    for line in (f.read_text(encoding='utf-8').splitlines() if f.exists() else []):
        e = json.loads(line)
        if e.get('ok'):
            sent[e['id']] = e['decided_at']
            created.update({e['id']: q for q in e.get('created', [])})
    return sent, created


def send(out_dir, items, api, user, wiki, log=print):
    """Send planned items; append one line per item to edits.jsonl. Stops at the first error."""
    token, done = api.csrf(), []
    with (Path(out_dir) / 'edits.jsonl').open('a', encoding='utf-8') as f:
        for it in items:
            entry = {'time': time.strftime('%Y-%m-%dT%H:%M:%S'), 'user': user, 'wiki': wiki, 'id': it['id'],
                     'decided_at': it['decided_at'], 'lines': it['lines'], 'skipped': it['skipped'], 'created': [], 'edited': []}
            try:
                for e in it['edits']:
                    p = {'action': 'wbeditentity', 'data': json.dumps(e['data'], ensure_ascii=False), 'token': token,
                         'summary': SUMMARY.format(id=it['id'])}
                    p.update({'new': 'item'} if e['qid'] is None else {'id': e['qid']})
                    q = api.call(p, post=True)['entity']['id']
                    entry['created' if e['qid'] is None else 'edited'].append(q)
                entry['ok'] = True
            except Exception as err:
                entry.update(ok=False, error=str(err))
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')
            f.flush()
            done.append(entry)
            if not entry['ok']:
                break
    return done


def new_state():
    return secrets.token_urlsafe(24)
