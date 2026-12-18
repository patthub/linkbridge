"""Review step: decisions per entity, exports, Wikidata search, and the local web server for the review page.

Decisions are appended to OUT_DIR/decisions.jsonl (one JSON object per line, never rewritten); the latest
decision per entity id counts. Exports are drafts for a human; writing to Wikidata happens only from the review page,
with the reviewer's own Wikimedia account, after a preview (see wikiedit.py).
"""
import csv, io, json, re, threading, time, urllib.parse, urllib.request
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from . import core, wikiedit

ACTIONS = ['keep', 'relink', 'unlink', 'create']
FIELDS = ['id', 'action', 'new_qid', 'label', 'lang', 'description', 'source_url', 'dup_check', 'note', 'reviewer',
          'suggested_by', 'blind', 'created_at', 'instance_of']
# instance_of: class (P31) of a new item; empty: the first class of the entity type
# suggested_by: model whose proposal the reviewer accepted; blind: '1' if suggestions were hidden while deciding
API = 'https://www.wikidata.org/w/api.php'
PAGE = Path(__file__).with_name('static') / 'index.html'
_lock = threading.Lock()   # ponytail: one lock per process; a database when several servers share one directory


def load_results(out_dir):
    return json.loads((Path(out_dir) / 'results.json').read_text(encoding='utf-8'))


def load_decisions(out_dir):
    """{entity id: latest decision}."""
    f = Path(out_dir) / 'decisions.jsonl'
    latest = {}
    if f.exists():
        for line in f.read_text(encoding='utf-8').splitlines():
            if line.strip():
                d = json.loads(line)
                latest[d['id']] = d
    return latest


def validate(d, ids, types):
    """Error message or ''. d: decision fields as sent by the page."""
    if d.get('id') not in ids:
        return 'unknown entity id'
    if d.get('action') not in ACTIONS:
        return f'action must be one of {", ".join(ACTIONS)}'
    if d['action'] == 'relink' and not core.QID.fullmatch(d.get('new_qid', '')):
        return 'new link: a QID such as Q42 is required'
    if d['action'] == 'create':
        if not d.get('label') or re.search(r'["\t\n]', d['label']):
            return 'new item: a label without quotation marks or tabs is required'
        if d.get('lang') not in types['languages']:
            return f'new item: language must be one of {", ".join(types["languages"])}'
        if re.search(r'["\t\n]', d.get('description', '')):
            return 'new item: the description must not contain quotation marks or tabs'
        if not re.fullmatch(r'https?://\S+', d.get('source_url', '')):
            return 'new item: a source URL (http or https) is required as reference'
        if not d.get('dup_check'):
            return 'new item: check Wikidata for duplicates first'
        if d.get('instance_of') and not core.QID.fullmatch(d['instance_of']):
            return 'new item: "instance of" must be a QID such as Q1002697'
    return ''


def save_decision(out_dir, d, ids, types):
    """Validate, add created_at, append. Returns (decision, error)."""
    d = {k: str(d.get(k, '')).strip() for k in FIELDS}
    err = validate(d, ids, types)
    if err:
        return None, err
    d['created_at'] = time.strftime('%Y-%m-%dT%H:%M:%S')
    with _lock, (Path(out_dir) / 'decisions.jsonl').open('a', encoding='utf-8') as f:
        f.write(json.dumps(d, ensure_ascii=False) + '\n')
    return d, ''


def _csv(rows, columns):
    buf = io.StringIO()
    w = csv.DictWriter(buf, columns, extrasaction='ignore')
    w.writeheader(); w.writerows(rows)
    return buf.getvalue()


def export_decisions(results, decisions):
    rows = [{**{'name': r['name'], 'type': r['type'], 'qid': r['qid'], 'status': r['status']}, **decisions[r['id']]}
            for r in results if r['id'] in decisions]
    return _csv(rows, ['id', 'name', 'type', 'qid', 'status'] + FIELDS[1:])


def export_link_fixes(results, decisions, created=None):
    """Changes for the source database: relink, unlink, create (new_qid: the item created from the review page, if any)."""
    created = created or {}
    rows = [{'id': r['id'], 'name': r['name'], 'old_qid': r['qid'], 'action': d['action'],
             'new_qid': d['new_qid'] or (created.get(r['id'], '') if d['action'] == 'create' else ''), 'note': d['note']}
            for r in results if (d := decisions.get(r['id'])) and d['action'] != 'keep']
    return _csv(rows, ['id', 'name', 'old_qid', 'action', 'new_qid', 'note'])


def quickstatements(r, d, types, today):
    """QuickStatements V1 lines for one decision: CREATE block, or identifiers to add to a kept item."""
    t = types['types'][r['type']]
    url = d['source_url'] or r['input'].get('record_url', '')
    ref = f'\tS854\t"{url}"\tS813\t+{today}T00:00:00Z/11' if url else ''
    statements = [(types['identifiers'][c], f'"{v}"') for c, v in r['input']['ids'].items()]
    statements += [(t['years'][c], f'+{int(v):04d}-00-00T00:00:00Z/9') for c, v in r['input']['years'].items()
                   if v.lstrip('-').isdigit()]
    if d['action'] == 'keep':
        have = r.get('wd', {}).get('ids', {})
        return [f'{r["qid"]}\t{types["identifiers"][c]}\t"{v}"{ref}' for c, v in r['input']['ids'].items() if c not in have]
    if d['action'] == 'relink':   # identifiers of the entity on the new item; values it already has are skipped when sent
        return [f'{d["new_qid"]}\t{types["identifiers"][c]}\t"{v}"{ref}' for c, v in r['input']['ids'].items()]
    if d['action'] != 'create':
        return []
    lang, label = d['lang'], d['label']
    out = ['CREATE', f'LAST\tL{lang}\t"{label}"']
    if d['description']:
        out.append(f'LAST\tD{lang}\t"{d["description"]}"')
    if lang != 'en':
        out.append(f'LAST\tLen\t"{label}"')
        if t.get('descriptions', {}).get('en'):
            out.append(f'LAST\tDen\t"{t["descriptions"]["en"]}"')
    out.append(f'LAST\tP31\t{d.get("instance_of") or t["classes"][0]}{ref}')
    if t.get('title_property'):
        out.append(f'LAST\t{t["title_property"]}\t{lang}:"{label}"{ref}')
    if t.get('language_property'):
        out.append(f'LAST\t{t["language_property"]}\t{types["languages"][lang]}{ref}')
    return out + [f'LAST\t{p}\t{v}{ref}' for p, v in statements]


def export_quickstatements(results, decisions, types, today=None):
    today = today or time.strftime('%Y-%m-%d')
    lines = []
    for r in results:
        if r['id'] in decisions:
            lines += quickstatements(r, decisions[r['id']], types, today)
    return '\n'.join(lines) + ('\n' if lines else '')


def _api(params):
    url = API + '?' + urllib.parse.urlencode({**params, 'format': 'json'})
    with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': core.user_agent()}), timeout=60) as r:
        j = json.load(r)
    if 'error' in j:
        raise RuntimeError(j['error'].get('info') or j['error'].get('code'))
    return j


def search(text, lang='en', ids=(), classes=(), api=_api, query=lambda q: core.sparql(q, timeout=15, attempts=1)):
    """Read-only. Items with any of the identifiers [(pid, value)], then items matching the text.
    With classes: 'fits' = instance of one of them (subclasses included); fitting items first.
    The type check is optional: if the Query Service does not answer in time, the items come unsorted.
    [{qid, label, description, by, fits}]"""
    found = {}
    for pid, v in ids:
        for h in api({'action': 'query', 'list': 'search', 'srsearch': f'haswbstatement:{pid}={v}', 'srlimit': 5})['query']['search']:
            found.setdefault(h['title'], {'qid': h['title'], 'label': '', 'description': '', 'by': f'{pid} {v}'})
    if text and classes:   # full-text search restricted to the type's classes (direct P31 only)
        cl = '|'.join(f'P31={c}' for c in classes)
        for h in api({'action': 'query', 'list': 'search', 'srsearch': f'{text} haswbstatement:{cl}', 'srlimit': 10})['query']['search']:
            found.setdefault(h['title'], {'qid': h['title'], 'label': '', 'description': '', 'by': 'name'})
    if text:
        for h in api({'action': 'wbsearchentities', 'search': text, 'language': lang, 'uselang': lang,
                      'type': 'item', 'limit': 20 if classes else 10})['search']:
            found.setdefault(h['id'], {'qid': h['id'], 'label': h.get('label', ''), 'description': h.get('description', ''), 'by': 'name'})
    missing = [q for q, h in found.items() if not h['label']]
    if missing:
        for q, e in api({'action': 'wbgetentities', 'ids': '|'.join(missing), 'props': 'labels|descriptions',
                         'languages': f'{lang}|en'})['entities'].items():
            pick = lambda k: (e.get(k, {}).get(lang) or e.get(k, {}).get('en') or {}).get('value', '')
            found[q].update(label=pick('labels'), description=pick('descriptions'))
    rows = None
    if classes and found:
        try:
            rows = query(f'''SELECT DISTINCT ?q WHERE {{ VALUES ?q {{ {' '.join('wd:' + q for q in found)} }}
                VALUES ?k {{ {' '.join('wd:' + k for k in classes)} }} ?q wdt:P31/wdt:P279* ?k }}''')
        except Exception:
            pass
    if rows is not None:
        fit = {core.qid_of(r['q']) for r in rows}
        for q, h in found.items():
            h['fits'] = q in fit
        fitting = [h for h in found.values() if h['fits']]
        return fitting + [h for h in found.values() if not h['fits']][:max(3, 10 - len(fitting))]
    return list(found.values())


SESSIONS, STATES = {}, set()   # ponytail: in memory, lost on restart (log in again); a store when hosted


class Handler(BaseHTTPRequestHandler):
    out_dir = types = cfg = None

    def session(self):
        """(token, username) of the reviewer, or (None, None). An owner-only token stands for its owner."""
        c = SimpleCookie(self.headers.get('Cookie', ''))
        s = SESSIONS.get(c['lb_session'].value) if 'lb_session' in c else None
        if s:
            return s['token'], s['user']
        if self.cfg['owner_token']:
            if 'owner' not in SESSIONS:
                SESSIONS['owner'] = {'token': self.cfg['owner_token'], 'user': wikiedit.username(self.cfg['owner_token'])}
            return SESSIONS['owner']['token'], SESSIONS['owner']['user']
        return None, None

    def redirect(self, url, cookie=None):
        self.send_response(302)
        self.send_header('Location', url)
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def send(self, code, body, ctype='application/json; charset=utf-8', filename=None):
        data = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        if filename:
            self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        results = load_results(self.out_dir)
        if u.path == '/':
            return self.send(200, PAGE.read_bytes(), 'text/html; charset=utf-8')
        if u.path == '/api/data':
            t = self.types
            from .linker import load_proposals
            return self.send(200, {'dataset': Path(self.out_dir).resolve().name, 'results': results,
                                   'decisions': load_decisions(self.out_dir), 'proposals': load_proposals(self.out_dir),
                                   'languages': t['languages'],
                                   'identifiers': t['identifiers'],
                                   'types': {k: {'identifiers': v.get('identifiers', []), 'years': v.get('years', {}),
                                                 'classes': v['classes'], 'class_labels': v.get('class_labels', {}),
                                                 'descriptions': v.get('descriptions', {}), 'name_order': v.get('name_order', '')}
                                             for k, v in t['types'].items()}})
        if u.path == '/api/me':
            try:
                user = self.session()[1]
            except Exception as e:
                return self.send(502, {'error': f'Wikimedia login check failed: {e}'})
            return self.send(200, {'wiki': self.cfg['wiki'], 'site': self.cfg['site'], 'user': user,
                                   'can_login': bool(self.cfg['client_id']), 'owner_token': bool(self.cfg['owner_token'])})
        if u.path in ('/api/item', '/api/item/search', '/api/property/search'):
            try:
                return self.send(200, self.item_get(u.path, q))
            except ValueError as e:
                return self.send(400, {'error': str(e)})
            except Exception as e:
                return self.send(502, {'error': f'Wikidata: {e}'})
        if u.path == '/auth/login':
            if not self.cfg['client_id']:
                return self.send(400, {'error': 'no OAuth consumer configured (WIKIMEDIA_CLIENT_ID)'})
            state = wikiedit.new_state()
            STATES.add(state)
            return self.redirect(wikiedit.login_url(self.cfg, state))
        if u.path == '/auth/callback':
            if q.get('state') not in STATES or 'code' not in q:
                return self.send(400, {'error': 'login failed: unknown state or no code; start again from the review page'})
            STATES.discard(q['state'])
            try:
                token = wikiedit.exchange(self.cfg, q['code'])
                sid = wikiedit.new_state()
                SESSIONS[sid] = {'token': token, 'user': wikiedit.username(token)}
            except Exception as e:
                return self.send(502, {'error': f'login failed: {e}'})
            return self.redirect('/', f'lb_session={sid}; HttpOnly; SameSite=Lax; Path=/')
        if u.path == '/api/search':
            ids = [tuple(p.split(':', 1)) for p in q.get('ids', '').split(',') if re.fullmatch(r'P\d+:[^\s:]+', p)]
            try:
                classes = self.types['types'].get(q.get('type'), {}).get('classes', ())
                return self.send(200, search(q.get('q', ''), q.get('lang', 'en'), ids, classes))
            except Exception as e:   # network or Wikidata error: the page shows it
                return self.send(502, {'error': f'Wikidata search failed: {e}'})
        exports = {'decisions.csv': lambda r, d: export_decisions(r, d),
                   'link_fixes.csv': lambda r, d: export_link_fixes(r, d, wikiedit.load_sent(self.out_dir)[1]),
                   'quickstatements.txt': lambda r, d: export_quickstatements(r, d, self.types)}
        name = u.path.removeprefix('/api/export/')
        if name in exports:
            body = exports[name](results, load_decisions(self.out_dir))
            return self.send(200, body, 'text/plain; charset=utf-8' if name.endswith('.txt') else 'text/csv; charset=utf-8', name)
        self.send(404, {'error': 'not found'})

    def do_POST(self):
        # only the review page itself: JSON body (a cross-site form cannot send it) and, if given, our own origin
        origin = urllib.parse.urlparse(self.headers.get('Origin') or '').netloc
        if not self.headers.get('Content-Type', '').startswith('application/json') or (origin and origin != self.headers.get('Host')):
            return self.send(403, {'error': 'requests only from the review page'})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)) or b'{}')
        except json.JSONDecodeError:
            return self.send(400, {'error': 'invalid JSON'})
        results = load_results(self.out_dir)
        if self.path == '/api/decisions':
            d, err = save_decision(self.out_dir, body, {r['id'] for r in results}, self.types)
            return self.send(400, {'error': err}) if err else self.send(200, d)
        if self.path == '/auth/logout':
            c = SimpleCookie(self.headers.get('Cookie', ''))
            if 'lb_session' in c:
                SESSIONS.pop(c['lb_session'].value, None)
            return self.send(200, {})
        if self.path in ('/api/wikidata/preview', '/api/wikidata/send'):
            site = self.cfg['site']
            items = wikiedit.plan(results, load_decisions(self.out_dir), self.types, self.cfg['wiki'], wikiedit.load_sent(self.out_dir)[0],
                                  existing=lambda qid: wikiedit.existing_values(wikiedit.get_item(site, qid)))
            if body.get('ids') is not None:
                items = [i for i in items if i['id'] in set(body['ids'])]
            if self.path.endswith('preview'):
                return self.send(200, {'wiki': self.cfg['wiki'], 'site': self.cfg['site'], 'items': items})
            try:
                token, user = self.session()
            except Exception as e:
                return self.send(502, {'error': f'Wikimedia login check failed: {e}'})
            if not token:
                return self.send(401, {'error': 'log in with Wikimedia first'})
            try:
                done = wikiedit.send(self.out_dir, items, wikiedit.Api(self.cfg['site'], token), user, self.cfg['wiki'])
            except Exception as e:
                return self.send(502, {'error': f'Wikidata: {e}'})
            return self.send(200, {'site': self.cfg['site'], 'results': done})
        if self.path in ('/api/item/preview', '/api/item/send'):
            qid = body.get('qid', '')
            if not core.QID.fullmatch(qid) or not isinstance(body.get('changes'), list):
                return self.send(400, {'error': 'qid and a list of changes are required'})
            try:
                item = wikiedit.get_item(self.cfg['site'], qid)
                wikiedit.changes_data(item, body['changes'])   # validates against the item as it is now
            except Exception as e:
                return self.send(400, {'error': str(e)})
            if self.path.endswith('preview'):
                names = wikiedit.labels(self.cfg['site'], [c['property'] for c in body['changes'] if c.get('op') == 'add'])
                return self.send(200, {'qid': qid, 'site': self.cfg['site'], 'lastrevid': item['lastrevid'],
                                       'lines': [wikiedit.describe_change(c, names) for c in body['changes']]})
            try:
                token, user = self.session()
            except Exception as e:
                return self.send(502, {'error': f'Wikimedia login check failed: {e}'})
            if not token:
                return self.send(401, {'error': 'log in with Wikimedia first'})
            ids = {r['id'] for r in results}
            entry = wikiedit.send_item(self.out_dir, qid, body['changes'], body.get('baserevid') or item['lastrevid'],
                                       wikiedit.Api(self.cfg['site'], token), user, self.cfg['wiki'],
                                       body.get('id') if body.get('id') in ids else '')
            return self.send(200 if entry['ok'] else 502, entry if entry['ok'] else {'error': entry['error']})
        self.send(404, {'error': 'not found'})

    def item_get(self, path, q):
        """Read-only Wikidata lookups of the item panel, on the configured wiki."""
        site = self.cfg['site']
        if path == '/api/item':
            qid = q.get('qid', '').strip().upper()
            if not core.QID.fullmatch(qid):
                raise ValueError('a QID such as Q42 is required')
            e = wikiedit.get_item(site, qid)
            claims = [c for cs in e.get('claims', {}).values() for c in cs]
            refs = {c['mainsnak']['property'] for c in claims} | {c['mainsnak']['datavalue']['value']['id'] for c in claims
                    if c['mainsnak'].get('datavalue', {}).get('type') == 'wikibase-entityid'}
            names = wikiedit.labels(site, refs)
            out = []
            for c in claims:
                m, dv = c['mainsnak'], c['mainsnak'].get('datavalue')
                v = wikiedit.qs_value(dv) if dv else None
                shown = (names.get(v, ('', ''))[0] + f' ({v})' if dv and dv['type'] == 'wikibase-entityid'
                         else v if v else m['snaktype'] if m['snaktype'] != 'value' else f'({dv["type"]})')
                out.append({'id': c['id'], 'property': m['property'], 'plabel': names.get(m['property'], ('', ''))[0],
                            'datatype': names.get(m['property'], ('', ''))[1], 'value': v or '', 'shown': shown, 'rank': c['rank'],
                            'qualifiers': len(c.get('qualifiers', {})), 'references': len(c.get('references', []))})
            return {'qid': qid, 'site': site, 'lastrevid': e['lastrevid'],
                    'labels': {k: v['value'] for k, v in e.get('labels', {}).items()},
                    'descriptions': {k: v['value'] for k, v in e.get('descriptions', {}).items()}, 'claims': out,
                    'value_types': wikiedit.VALUE_TYPES}
        typ = 'property' if path == '/api/property/search' else 'item'
        j = wikiedit._http(site + '/w/api.php?' + urllib.parse.urlencode({'action': 'wbsearchentities', 'search': q.get('q', ''),
                           'language': q.get('lang', 'en'), 'uselang': q.get('lang', 'en'), 'type': typ, 'limit': 12, 'format': 'json'}))
        hits = j.get('search', [])
        dt = wikiedit.labels(site, [h['id'] for h in hits]) if typ == 'property' and hits else {}
        return [{'qid': h['id'], 'label': h.get('label', ''), 'description': h.get('description', ''),
                 'datatype': dt.get(h['id'], ('', ''))[1]} for h in hits]

    def log_message(self, *a):
        pass


def serve(out_dir, types, host='127.0.0.1', port=8765):
    # ponytail: no accounts of our own; bind to localhost only. Wikimedia login only for writing to Wikidata.
    if not (Path(out_dir) / 'results.json').exists():
        raise SystemExit(f'{out_dir}/results.json not found: run "python -m linkbridge evaluate" first')
    Handler.out_dir, Handler.types, Handler.cfg = out_dir, types, wikiedit.config(port)
    server = ThreadingHTTPServer((host, port), Handler)
    print(f'review page: http://{host}:{port}/  (Ctrl+C to stop)')
    server.serve_forever()
