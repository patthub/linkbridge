"""Offline test of linkreview.linker with fake Wikidata and a fake model. Run: python tests/test_linker.py"""
import json, sys, tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from linkreview import core, linker, review

W = 'http://www.wikidata.org/entity/'
types = core.load_types()
cfg = {'provider': 'ollama', 'model': 'gemma-test'}

# parse
assert linker.parse('<think>maybe Q1 {"qid": "Q1"}</think>{"qid": "NONE", "confidence": 0.7, "evidence": "x"}', {'Q1'}) == ('NONE', 0.7, 'x')
assert linker.parse('Answer: {"qid": "q2", "confidence": "high"}', {'Q2'}) == ('Q2', 0.0, '')
for bad in ['{"qid": "Q9"}', 'Q1', '{"answer": "Q1"}']:
    try:
        linker.parse(bad, {'Q1'}); raise AssertionError(bad)
    except ValueError:
        pass


def api(p):   # Wikidata API: Q20 has the ISSN, name search finds Q21 (periodical) and Q22 (town)
    if p['action'] == 'query':
        s = p['srsearch']
        return {'query': {'search': [{'title': 'Q20'}] if s == 'haswbstatement:P236=1234-5678' else
                          [{'title': 'Q21'}] if 'haswbstatement:P31=' in s else []}}
    if p['action'] == 'wbsearchentities':
        return {'search': [{'id': 'Q22', 'label': 'Panorama', 'description': 'town'}, {'id': 'Q21', 'label': 'Panorama', 'description': ''}]}
    return {'entities': {q: {'labels': {'en': {'value': 'Panorama'}}} for q in p['ids'].split('|')}}


def query(q):
    if 'wdt:P279*' in q:   # type check
        return [{'q': W + x} for x in ['Q20', 'Q21'] if f'wd:{x} ' in q]
    if 'schema:description' in q:
        return [{'q': W + 'Q21', 'l': 'Panorama', 'l_lang': 'en', 'd': 'Polish weekly', 'd_lang': 'en', 'clLabel': 'magazine', 'links': '3'},
                {'q': W + 'Q21', 'l': 'Panorama', 'l_lang': 'pl', 'd': 'tygodnik', 'd_lang': 'pl', 'clLabel': 'magazine', 'links': '3'},
                {'q': W + 'Q20', 'l': 'Panorama (Katowice)', 'l_lang': 'en', 'clLabel': 'periodical'}]
    if 'wikibase:directClaim' in q:
        return [{'q': W + 'Q21', 'pLabel': 'inception', 'v': '1954-01-01T00:00:00Z'},
                {'q': W + 'Q21', 'pLabel': 'country', 'v': W + 'Q36', 'vLabel': 'Poland'}]
    return []


r = {'id': 'm1', 'name': 'Panorama', 'type': 'periodical', 'qid': 'Q3', 'status': 'wrong_type', 'classes': 'city',
     'redirect_to': '', 'wd_label': 'Panorama',
     'input': {'ids': {'issn': '1234-5678'}, 'years': {'start_year': '1954'}, 'context': 'Article in a Polish literary bibliography, 1960',
               'record_url': '', 'lang': 'pl'}}
cands = linker.candidates(r, types, api, query)
assert [(c['qid'], c['by'], c['fits']) for c in cands] == [
    ('Q3', 'current link', False), ('Q20', 'P236 1234-5678', True), ('Q21', 'name', True), ('Q22', 'name', False)], cands

info = linker.describe(['Q20', 'Q21'], ['P571', 'P495'], 'pl', query)
assert info['Q21']['label'] == 'Panorama' and info['Q21']['description'] == 'tygodnik' and info['Q20']['description'] == ''
assert info['Q21']['facts'] == {'inception': ['1954'], 'country': ['Poland']} and info['Q21']['sitelinks'] == 3

seen = {}
def model(text, system=None, cfg=None):
    seen['prompt'], seen['system'] = text, system
    return 'I think {"qid": "Q21", "confidence": 0.85, "evidence": "Polish weekly founded 1954."}'
p = linker.propose(r, types, cfg, model, api, query)
assert (p['qid'], p['confidence'], p['label'], p['model'], p['error']) == ('Q21', 0.85, 'Panorama', 'llm:ollama/gemma-test', ''), p
for s in ['Entity: Panorama', 'Context: Article in a Polish', 'start year 1954', 'Currently linked to: Q3 (city)',
          '- Q21: Panorama; tygodnik; instance of: magazine; inception: 1954; country: Poland; Wikipedia articles: 3',
          'found by: P236 1234-5678', 'found by: current link']:
    assert s in seen['prompt'], (s, seen['prompt'])
assert 'NONE' in seen['system']
p = linker.propose(r, types, cfg, lambda *a, **k: '{"qid": "Q99"}', api, query)
assert p['qid'] == '' and 'not among the candidates' in p['error']
nothing = lambda p: {'query': {'search': []}} if p['action'] == 'query' else {'search': []} if p['action'] == 'wbsearchentities' else {'entities': {}}
p = linker.propose({**r, 'qid': '', 'status': 'unlinked', 'input': {**r['input'], 'ids': {}}}, types, cfg, model, nothing, query)
assert p['qid'] == 'NONE' and p['candidates'] == []      # no candidates: no model call

with tempfile.TemporaryDirectory() as d:
    R = [r, {**r, 'id': 'm2', 'qid': 'Q21', 'status': 'ok'}, {**r, 'id': 'm3', 'name': 'Akcent', 'qid': 'Q4'}]
    (Path(d) / 'results.json').write_text(json.dumps(R))
    calls = []
    n = linker.run(d, types, cfg, complete=lambda *a, **k: calls.append(1) or '{"qid": "NONE", "confidence": 0.6}',
                   log=lambda m: None, api=api, query=query)
    assert n == 2 and len(calls) == 2                                          # ok entity skipped
    assert linker.run(d, types, cfg, complete=model, log=lambda m: None, api=api, query=query) == 0   # already proposed
    assert linker.run(d, types, cfg, redo=True, limit=1, complete=model, log=lambda m: None, api=api, query=query) == 1
    props = linker.load_proposals(d)
    assert props['m1']['qid'] == 'Q21' and props['m3']['qid'] == 'NONE'

    # score: m1 relinked to Q21, m3 created (truth NONE)
    review.save_decision(d, {'id': 'm1', 'action': 'relink', 'new_qid': 'Q21', 'suggested_by': 'llm:ollama/gemma-test'}, {'m1', 'm2', 'm3'}, types)
    review.save_decision(d, {'id': 'm3', 'action': 'create', 'label': 'Akcent', 'lang': 'pl', 'source_url': 'https://x.org',
                             'dup_check': 'none found'}, {'m1', 'm2', 'm3'}, types)
    s = linker.score(R, review.load_decisions(d), props, types)
    assert s['compared'] == 2 and s['accepted_from_proposal'] == 1 and s['candidate_recall'] == 1.0, s
    assert s['linker'] == {'accuracy': 1.0, 'none_precision': 1.0, 'none_recall': 1.0}, s
    assert s['baseline']['accuracy'] == 0.5, s   # m1: baseline takes the first fitting 'Panorama (Katowice)', not Q21
print('ok')
