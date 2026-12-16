"""Offline test of linkreview.review: decisions, exports, search, HTTP routes. Run: python tests/test_review.py"""
import json, sys, tempfile, threading, urllib.error, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from linkreview import core, review

types = core.load_types()
R = [  # results.json as written by evaluate
    {'id': 'p1', 'name': 'Nowak, Jan', 'type': 'person', 'qid': 'Q1', 'status': 'ok', 'issues': '',
     'input': {'ids': {'viaf': '111', 'isni': '0000 0001'}, 'years': {'birth_year': '1950'}, 'context': '', 'record_url': 'https://example.org/r/1', 'lang': ''},
     'wd': {'labels': ['Jan Nowak'], 'ids': {'viaf': ['111']}, 'years': {}}},
    {'id': 'm1', 'name': 'Panorama', 'type': 'periodical', 'qid': 'Q3', 'status': 'wrong_type', 'issues': 'wrong_type: x',
     'input': {'ids': {'issn': '1234-5678'}, 'years': {'start_year': '1957'}, 'context': '', 'record_url': '', 'lang': 'pl'}, 'wd': {}},
    {'id': 'm2', 'name': 'Old', 'type': 'periodical', 'qid': 'Q6', 'status': 'redirect', 'issues': '',
     'input': {'ids': {}, 'years': {}, 'context': '', 'record_url': '', 'lang': ''}, 'wd': {}},
]
ids = {r['id'] for r in R}
with tempfile.TemporaryDirectory() as d:
    (Path(d) / 'results.json').write_text(json.dumps(R))
    create = {'id': 'm1', 'action': 'create', 'label': 'Panorama', 'lang': 'pl', 'description': 'czasopismo',
              'source_url': 'https://example.org/m1', 'dup_check': 'none found (2026-12-16)', 'reviewer': 'A'}
    for bad, msg in [({'id': 'x', 'action': 'keep'}, 'unknown'), ({'id': 'p1', 'action': 'merge'}, 'action'),
                     ({'id': 'm2', 'action': 'relink', 'new_qid': 'Q0'}, 'QID'),
                     ({**create, 'source_url': ''}, 'source URL'), ({**create, 'dup_check': ''}, 'duplicates'),
                     ({**create, 'label': 'A "B"'}, 'label'), ({**create, 'lang': 'xx'}, 'language')]:
        assert msg in review.save_decision(d, bad, ids, types)[1], bad
    assert not (Path(d) / 'decisions.jsonl').exists()
    review.save_decision(d, {'id': 'm2', 'action': 'unlink'}, ids, types)
    review.save_decision(d, {'id': 'm2', 'action': 'relink', 'new_qid': 'Q7', 'note': 'redirect target'}, ids, types)
    review.save_decision(d, create, ids, types)
    review.save_decision(d, {'id': 'p1', 'action': 'keep'}, ids, types)
    assert len((Path(d) / 'decisions.jsonl').read_text().splitlines()) == 4          # history kept
    dec = review.load_decisions(d)
    assert dec['m2']['action'] == 'relink' and dec['m2']['new_qid'] == 'Q7'          # latest wins

    fixes = review.export_link_fixes(R, dec).splitlines()
    assert fixes == ['id,name,old_qid,action,new_qid,note', 'm1,Panorama,Q3,create,,', 'm2,Old,Q6,relink,Q7,redirect target'], fixes
    assert review.export_decisions(R, dec).count('\n') == 4
    ref = '\tS854\t"https://example.org/m1"\tS813\t+2026-12-16T00:00:00Z/11'
    qs = review.export_quickstatements(R, dec, types, today='2026-12-16').splitlines()
    assert qs == ['Q1\tP213\t"0000 0001"\tS854\t"https://example.org/r/1"\tS813\t+2026-12-16T00:00:00Z/11',   # kept: add missing ISNI
                  'CREATE', 'LAST\tLpl\t"Panorama"', 'LAST\tDpl\t"czasopismo"', 'LAST\tLen\t"Panorama"', 'LAST\tDen\t"periodical"',
                  f'LAST\tP31\tQ1002697{ref}', f'LAST\tP1476\tpl:"Panorama"{ref}', f'LAST\tP407\tQ809{ref}',
                  f'LAST\tP236\t"1234-5678"{ref}', f'LAST\tP571\t+1957-00-00T00:00:00Z/9{ref}'], qs

    def api(p):
        if p['action'] == 'query':
            return {'query': {'search': [{'title': 'Q9'}] if p['srsearch'] == 'haswbstatement:P236=1234-5678' else
                              [{'title': 'Q4'}] if p['srsearch'] == 'Panorama haswbstatement:P31=Q1002697' else []}}
        if p['action'] == 'wbsearchentities':
            return {'search': [{'id': 'Q9', 'label': 'Panorama', 'description': 'x'}, {'id': 'Q3', 'label': 'Panorama', 'description': 'city'}]}
        return {'entities': {q: {'labels': {'en': {'value': 'L' + q}}} for q in p['ids'].split('|')}}
    hits = review.search('Panorama', 'pl', [('P236', '1234-5678')], api=api)
    assert [(h['qid'], h['by']) for h in hits] == [('Q9', 'P236 1234-5678'), ('Q3', 'name')] and hits[0]['label'] == 'LQ9', hits
    hits = review.search('Panorama', 'pl', [], ['Q1002697'], api=api, query=lambda q: [{'q': 'http://www.wikidata.org/entity/Q3'}])
    assert [(h['qid'], h['fits']) for h in hits] == [('Q3', True), ('Q4', False), ('Q9', False)], hits

    review.Handler.out_dir, review.Handler.types = d, types
    review.search = lambda text, lang='en', ids=(), classes=(), api=None: [{'qid': 'Q5', 'label': text, 'description': '', 'by': 'name'}]
    srv = review.ThreadingHTTPServer(('127.0.0.1', 0), review.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{srv.server_port}'
    get = lambda p: urllib.request.urlopen(base + p).read().decode()
    assert '<title>Link review</title>' in get('/')
    data = json.loads(get('/api/data'))
    assert len(data['results']) == 3 and data['decisions']['p1']['action'] == 'keep' and data['types']['person']['name_order'] == 'last_first'
    assert json.loads(get('/api/search?q=Akcent&ids=P236:1,bad'))[0]['label'] == 'Akcent'
    assert get('/api/export/link_fixes.csv').startswith('id,name,old_qid')
    post = lambda body: urllib.request.urlopen(urllib.request.Request(base + '/api/decisions', json.dumps(body).encode(), {'Content-Type': 'application/json'}))
    assert json.load(post({'id': 'p1', 'action': 'unlink'}))['action'] == 'unlink'
    try:
        post({'id': 'p1', 'action': 'relink', 'new_qid': 'nope'}); raise AssertionError('accepted')
    except urllib.error.HTTPError as e:
        assert e.code == 400 and 'QID' in json.load(e)['error']
    srv.shutdown()
print('ok')
