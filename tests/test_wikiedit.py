"""Offline test of linkbridge.wikiedit and its HTTP routes: QuickStatements -> wbeditentity, plan, send, log, guards.
Run: python tests/test_wikiedit.py"""
import json, os, sys, tempfile, threading, urllib.error, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for k in ('WIKIMEDIA_CLIENT_ID', 'WIKIMEDIA_CLIENT_SECRET', 'WIKIMEDIA_ACCESS_TOKEN', 'LINKBRIDGE_WIKI'):
    os.environ.pop(k, None)
from linkbridge import core, review, wikiedit

types = core.load_types()

# QuickStatements V1 -> edits -> wbeditentity data
lines = ['CREATE', 'LAST\tLpl\t"Panorama"', 'LAST\tDpl\t"czasopismo"', 'LAST\tP31\tQ1002697\tS854\t"https://e.org/m"\tS813\t+2026-12-17T00:00:00Z/11',
         'LAST\tP1476\tpl:"Panorama"', 'LAST\tP571\t+1957-00-00T00:00:00Z/9', 'LAST\tP236\t"1234-5678"',
         'Q1\tP214\t"111"', 'Q1\tP213\t"0000 0001"']
e = wikiedit.parse(lines)
assert [x['qid'] for x in e] == [None, 'Q1'] and e[0]['labels'] == {'pl': 'Panorama'} and len(e[0]['claims']) == 4 and len(e[1]['claims']) == 2
d = wikiedit.entity(e[0])
c = {x['mainsnak']['property']: x for x in d['claims']}
assert c['P31']['mainsnak']['datavalue']['value']['id'] == 'Q1002697'
ref = c['P31']['references'][0]['snaks']   # QuickStatements S854/S813 are P854/P813 in the API
assert set(ref) == {'P854', 'P813'} and ref['P854'][0]['property'] == 'P854' and ref['P813'][0]['datavalue']['value']['precision'] == 11
assert c['P1476']['mainsnak']['datavalue'] == {'type': 'monolingualtext', 'value': {'language': 'pl', 'text': 'Panorama'}}
assert c['P571']['mainsnak']['datavalue']['value']['precision'] == 9 and 'references' not in c['P571']
assert c['P236']['mainsnak']['datavalue'] == {'type': 'string', 'value': '1234-5678'}
assert 'claims' not in wikiedit.entity(e[0], statements=False) and d['descriptions']['pl']['value'] == 'czasopismo'

R = [{'id': 'p1', 'name': 'Nowak, Jan', 'type': 'person', 'qid': 'Q1', 'status': 'ok', 'issues': '',
      'input': {'ids': {'viaf': '111', 'isni': '0000 0001'}, 'years': {}, 'context': '', 'record_url': 'https://e.org/r/1', 'lang': ''},
      'wd': {'labels': ['Jan Nowak'], 'ids': {'viaf': ['111']}, 'years': {}}},
     {'id': 'm1', 'name': 'Panorama', 'type': 'periodical', 'qid': 'Q3', 'status': 'wrong_type', 'issues': '',
      'input': {'ids': {'issn': '1234-5678'}, 'years': {'start_year': '1957'}, 'context': '', 'record_url': '', 'lang': 'pl'}, 'wd': {}}]
D = {'p1': {'action': 'keep', 'new_qid': '', 'created_at': '2026-12-17T10:00:00', 'source_url': ''},
     'm1': {'action': 'create', 'new_qid': '', 'label': 'Panorama', 'lang': 'pl', 'description': 'czasopismo', 'note': '',
            'source_url': 'https://e.org/m1', 'created_at': '2026-12-17T10:01:00'}}
D2 = {'m1': {**D['m1'], 'instance_of': 'Q737498'}}   # chosen class replaces the type's default
assert any(l.startswith('LAST\tP31\tQ737498') for l in wikiedit.plan(R, D2, types, 'wikidata', {}, '2026-12-17')[0]['lines'])
assert 'instance of' in review.validate({**D['m1'], 'id': 'm1', 'dup_check': 'x', 'instance_of': 'journal'}, {'m1'}, types)
full = wikiedit.plan(R, D, types, 'wikidata', {}, '2026-12-17')
assert [i['id'] for i in full] == ['p1', 'm1'] and full[0]['edits'][0]['qid'] == 'Q1' and not full[0]['skipped']
test = wikiedit.plan(R, D, types, 'test', {}, '2026-12-17')
assert [i['id'] for i in test] == ['m1'] and 'claims' not in test[0]['edits'][0]['data'] and any('P31' in l for l in test[0]['skipped'])
assert wikiedit.plan(R, D, types, 'test', {'m1': '2026-12-17T10:01:00'}) == []   # already sent for this decision


class FakeHttp:   # the action API as seen by Api
    def __init__(self, fail_on=None): self.calls, self.n, self.fail_on, self.lag = [], 0, fail_on, 1
    def __call__(self, url, data=None, token=None):
        self.calls.append((url, data, token))
        if data is None:
            return {'query': {'tokens': {'csrftoken': 'T+\\'}}}
        if self.lag:   # one maxlag answer first: Api waits and retries
            self.lag -= 1
            return {'error': {'code': 'maxlag', 'info': 'lagged'}}
        if self.fail_on and data.get('id') == self.fail_on:
            return {'error': {'code': 'failed-save', 'info': 'boom'}}
        self.n += 1
        return {'entity': {'id': data.get('id') or f'Q{1000 + self.n}'}}


with tempfile.TemporaryDirectory() as out:
    http, waits = FakeHttp(), []
    api = wikiedit.Api('https://test.wikidata.org', 'tok', http, waits.append)
    done = wikiedit.send(out, full, api, 'Tester', 'wikidata')
    assert [x['ok'] for x in done] == [True, True] and done[0]['edited'] == ['Q1'] and done[1]['created'] == ['Q1002'] and waits == [5]
    post = [c for c in http.calls if c[1]]
    assert all(c[2] == 'tok' and c[1]['token'] == 'T+\\' and c[1]['maxlag'] == 5 for c in post) and post[-1][1]['new'] == 'item'
    assert json.loads(post[-1][1]['data'])['labels']['pl']['value'] == 'Panorama'
    sent, created = wikiedit.load_sent(out)
    assert sent == {'p1': '2026-12-17T10:00:00', 'm1': '2026-12-17T10:01:00'} and created == {'m1': 'Q1002'}
    assert 'Q1002' in review.export_link_fixes(R, D, created)
    # stops at the first error, logs it
    http2 = FakeHttp(fail_on='Q1'); http2.lag = 0
    bad = wikiedit.send(out, full, wikiedit.Api('x', 't', http2), 'Tester', 'wikidata')
    assert len(bad) == 1 and not bad[0]['ok'] and 'boom' in bad[0]['error']

# relink: identifiers go to the new item, values it already has are left out
D3 = {'m1': {**D['m1'], 'action': 'relink', 'new_qid': 'Q77'}}
rl = wikiedit.plan(R, D3, types, 'wikidata', {}, '2026-12-17', existing=lambda q: {'P236': {'"1234-5678"'}} if q == 'Q77' else {})
assert rl == [] , rl   # the only identifier is already there
rl = wikiedit.plan(R, D3, types, 'wikidata', {}, '2026-12-17', existing=lambda q: {})
assert rl[0]['edits'][0]['qid'] == 'Q77' and [c['mainsnak']['property'] for c in rl[0]['edits'][0]['data']['claims']] == ['P236']
assert wikiedit.plan(R, D3, types, 'test', {}, '2026-12-17') == []   # no existing items on the test wiki

# existing items: changes keep qualifiers and references; removals, ranks, terms
ITEM = {'id': 'Q9', 'lastrevid': 55, 'labels': {'en': {'language': 'en', 'value': 'Old'}}, 'descriptions': {},
        'claims': {'P236': [{'id': 'Q9$a', 'type': 'statement', 'rank': 'normal',
                             'mainsnak': {'snaktype': 'value', 'property': 'P236', 'datavalue': {'type': 'string', 'value': '1111-1111'}},
                             'qualifiers': {'P580': [{'x': 1}]}, 'references': [{'snaks': {'P854': []}}]}],
                   'P571': [{'id': 'Q9$b', 'type': 'statement', 'rank': 'normal',
                             'mainsnak': {'snaktype': 'value', 'property': 'P571', 'datavalue': {'type': 'time', 'value': {'time': '+1957-00-00T00:00:00Z', 'precision': 9}}}}]}}
assert wikiedit.existing_values(ITEM) == {'P236': {'"1111-1111"'}, 'P571': {'+1957-00-00T00:00:00Z/9'}}
data = wikiedit.changes_data(ITEM, [{'op': 'label', 'lang': 'pl', 'value': 'Nowy'}, {'op': 'label', 'lang': 'en', 'value': ''},
                                    {'op': 'set', 'claim': 'Q9$a', 'value': '"2222-2222"'}, {'op': 'rank', 'claim': 'Q9$a', 'rank': 'preferred'},
                                    {'op': 'remove', 'claim': 'Q9$b'}, {'op': 'add', 'property': 'P407', 'value': 'Q809', 'source_url': 'https://e.org'}], '2026-12-17')
assert data['labels'] == {'pl': {'language': 'pl', 'value': 'Nowy'}, 'en': {'language': 'en', 'remove': ''}}
a, b, c = data['claims']
assert a['id'] == 'Q9$a' and a['mainsnak']['datavalue']['value'] == '2222-2222' and a['rank'] == 'preferred' and a['qualifiers'] and a['references']
assert b == {'id': 'Q9$b', 'remove': ''} and c['mainsnak']['property'] == 'P407' and set(c['references'][0]['snaks']) == {'P854', 'P813'}
assert ITEM['claims']['P236'][0]['rank'] == 'normal'   # the item read from Wikidata is not changed
for bad in [{'op': 'set', 'claim': 'Q9$zz', 'value': '"x"'}, {'op': 'add', 'property': 'X1', 'value': '"x"'}, {'op': 'rank', 'claim': 'Q9$a', 'rank': 'top'}, {'op': 'nuke'}]:
    try:
        wikiedit.changes_data(ITEM, [bad]); raise AssertionError(bad)
    except ValueError:
        pass
assert wikiedit.qs_value({'type': 'monolingualtext', 'value': {'language': 'pl', 'text': 'T'}}) == 'pl:"T"'


class ItemHttp(FakeHttp):
    def __call__(self, url, data=None, token=None):
        if data is None and 'wbgetentities' in url:
            return {'entities': {'Q9': ITEM}}
        self.lag = 0
        return super().__call__(url, data, token)


with tempfile.TemporaryDirectory() as out:
    http = ItemHttp()
    e = wikiedit.send_item(out, 'Q9', [{'op': 'label', 'lang': 'pl', 'value': 'Nowy'}], 55, wikiedit.Api('https://w', 'tok', http), 'Tester', 'wikidata', 'm1')
    edit = [c[1] for c in http.calls if c[1] and c[1].get('action') == 'wbeditentity'][0]
    assert e['ok'] and e['edited'] == ['Q9'] and edit['baserevid'] == 55 and edit['id'] == 'Q9'
    assert wikiedit.load_sent(out) == ({}, {})   # item edits do not mark a decision as sent
    e = wikiedit.send_item(out, 'Q9', [{'op': 'remove', 'claim': 'nope'}], 55, wikiedit.Api('https://w', 'tok', http), 'Tester', 'wikidata')
    assert not e['ok'] and 'reload' in e['error']

# HTTP routes: preview, send without login, guards against requests from other pages
with tempfile.TemporaryDirectory() as out:
    (Path(out) / 'results.json').write_text(json.dumps(R))
    review.save_decision(out, {'id': 'm1', 'action': 'create', 'label': 'Panorama', 'lang': 'pl', 'description': 'czasopismo',
                               'source_url': 'https://e.org/m1', 'dup_check': 'none found', 'reviewer': 'A'}, {'p1', 'm1'}, types)
    review.Handler.out_dir, review.Handler.types, review.Handler.cfg = out, types, wikiedit.config(0)
    srv = review.ThreadingHTTPServer(('127.0.0.1', 0), review.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{srv.server_port}'

    def post(path, body, headers={'Content-Type': 'application/json'}):
        try:
            with urllib.request.urlopen(urllib.request.Request(base + path, json.dumps(body).encode(), headers)) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as err:
            return err.code, json.load(err)

    me = json.load(urllib.request.urlopen(base + '/api/me'))
    assert me == {'wiki': 'test', 'site': 'https://test.wikidata.org', 'user': None, 'can_login': False, 'owner_token': False}
    code, pv = post('/api/wikidata/preview', {})
    assert code == 200 and [i['id'] for i in pv['items']] == ['m1']
    assert post('/api/wikidata/send', {'ids': ['m1']})[0] == 401
    assert post('/api/wikidata/send', {}, {'Content-Type': 'text/plain'})[0] == 403
    assert post('/api/decisions', {}, {'Content-Type': 'application/json', 'Origin': 'https://evil.example'})[0] == 403
    try:
        urllib.request.urlopen(base + '/auth/login')
        raise AssertionError('login without a consumer must fail')
    except urllib.error.HTTPError as err:
        assert err.code == 400
    srv.shutdown()
print('ok')

assert wikiedit.error_text({'code': 'failed-save', 'info': 'The save has failed.', 'messages': [
    {'name': 'wikibase-error-x', 'parameters': [], 'html': {'*': 'Edit conflict on <b>Q9</b>.'}}]}) == 'The save has failed. [failed-save]: Edit conflict on Q9.'
assert wikiedit.error_text({'code': 'failed-save', 'info': 'The save has failed.', 'messages': [
    {'name': 'x', 'parameters': [], 'html': 'Blocked by <i>filter</i>.'}, 'plain']}) == 'The save has failed. [failed-save]: Blocked by filter.; plain'
assert 'autoconfirmed' in wikiedit.error_text({'code': 'failed-save', 'info': 'The save has failed.', 'messages': [{'html': 'Incorrect or missing CAPTCHA.'}]})
assert wikiedit.error_text({'code': 'badtoken', 'info': 'Invalid CSRF token.'}) == 'Invalid CSRF token. [badtoken]'
print('ok')
