"""Offline test of linkreview.core with a fake Wikidata Query Service. Run: python tests/test_core.py"""
import sys, tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from linkreview import core

W = 'http://www.wikidata.org/entity/'
ITEMS = {   # qid: (exists, redirect, {class: label}, coords, labels, {pid: values})
    'Q1': (True, '', {'Q5': 'human'}, False, ['Jan Nowak'], {'P214': ['111'], 'P569': ['1950-05-01T00:00:00Z']}),
    'Q2': (True, '', {'Q5': 'human'}, False, ['Piotr Pawłowski'], {}),
    'Q3': (True, '', {'Q515': 'city'}, True, ['Panorama'], {}),
    'Q10': (True, '', {'Q22806': 'national library'}, True, ['Biblioteka Narodowa'], {}),
    'Q4': (True, '', {'Q215380': 'musical group'}, False, ['Akcent'], {}),
    'Q55': None,
    'Q6': (False, 'Q7', {}, False, [], {}),
    'Q8': (True, '', {'Q1002697': 'periodical'}, False, ['Konteksty Społeczne', 'Konteksty'], {'P236': ['1234-5678']}),
    'Q9': (True, '', {'Q737498': 'academic journal'}, False, ['Pamiętnik Literacki'], {'P236': ['0031-0514']}),
}
SUPER = {'Q22806': ['Q43229'], 'Q5': ['Q5'], 'Q1002697': ['Q1002697'], 'Q737498': ['Q737498', 'Q1002697'], 'Q215380': ['Q43229'], 'Q515': []}
queries = []


def fake(q):
    queries.append(q)
    qids = [x for x in ITEMS if f'wd:{x} ' in q + ' ' and ITEMS[x]]
    if '?ver' in q:
        return [{'q': W + x, **({'ver': '1'} if ITEMS[x][0] else {}), **({'target': W + ITEMS[x][1]} if ITEMS[x][1] else {}),
                 **({'cl': W + c, 'clLabel': l} if c else {}), 'coords': str(ITEMS[x][3]).lower()}
                for x in qids for c, l in (ITEMS[x][2].items() or [('', '')])]
    if 'skos:altLabel' in q:
        return [{'q': W + x, 'l': l} for x in qids for l in ITEMS[x][4]]
    if 'VALUES ?p' in q:
        return [{'q': W + x, 'p': 'http://www.wikidata.org/prop/direct/' + p, 'v': v} for x in qids for p, vs in ITEMS[x][5].items() for v in vs]
    if 'wdt:P279*' in q:
        return [{'cl': W + c, 'k': W + k} for c, ks in SUPER.items() if f'wd:{c} ' in q for k in ks]
    raise AssertionError(q)


types = core.load_types()
with tempfile.TemporaryDirectory() as d:
    f = Path(d) / 'in.csv'
    f.write_text('ID;Nazwa;type;wikidata;viaf;birth_year;issn\n'
                 'p1;Nowak, Jan;person;Q1;111;1950;\n'                 # ok (last, first order; VIAF and year agree)
                 'p2;Pawłowski, Roman;person;http://www.wikidata.org/entity/Q2;;;\n'   # name mismatch
                 'p3;Nowak, Jan;person;Q1;999;1890;\n'                # conflicts: VIAF and birth year
                 'p4;Kowalski, Adam;person;;;;\n'                     # unlinked
                 'm1;Panorama;periodical;Q3;;;\n'                     # wrong type: place
                 'm2;Akcent;periodical;Q4;;;\n'                       # wrong type: organization
                 'm3;Gone;periodical;Q55;;;\n'                        # missing
                 'm4;Old;periodical;Q6;;;\n'                          # redirect
                 'm5;Konteksty;periodical;Q8;;;1234-5678\n'           # ok via alias
                 'm6;Pamiętnik Literacki;periodical;Q9;111;;\n'       # ok (subclass), VIAF can be added
                 'm8;Biblioteka Narodowa;periodical;Q10;;;\n'        # wrong type: organization, although it has coordinates
                 'm7;X;periodical;abc;;;\n', encoding='utf-8')       # invalid
    es = core.read_entities(f, types, {'id': 'ID', 'name': 'Nazwa', 'qid': 'wikidata'})
    assert es[1]['qid'] == 'Q2' and es[0]['ids'] == {'viaf': '111'} and es[0]['years'] == {'birth_year': '1950'}
    rs = {r['id']: r for r in core.run(es, types, query=fake, delay=0)}
    got = {k: r['status'] for k, r in rs.items()}
    assert got == {'p1': 'ok', 'p2': 'name_mismatch', 'p3': 'conflict', 'p4': 'unlinked', 'm1': 'wrong_type', 'm2': 'wrong_type',
                   'm3': 'missing', 'm4': 'redirect', 'm5': 'ok', 'm6': 'ok', 'm7': 'invalid', 'm8': 'wrong_type'}, got
    assert (rs['m1']['is_a'], rs['m2']['is_a'], rs['m8']['is_a']) == ('place', 'organization', 'organization')
    assert 'viaf 999' in rs['p3']['issues'] and 'birth_year 1890' in rs['p3']['issues']
    assert rs['m6']['suggestions'] == 'P214 111' and rs['m4']['redirect_to'] == 'Q7'
    assert rs['p1']['similarity'] == 1.0 and rs['m5']['wd_label'] == 'Konteksty'
    s = core.write(list(rs.values()), Path(d) / 'out')
    assert s['person'] == {'ok': 1, 'name_mismatch': 1, 'conflict': 1, 'unlinked': 1}
    assert (Path(d) / 'out' / 'results.csv').read_text().startswith('id,name,type,qid,status')
    for bad in ['id,name,type,qid\n1,A,book,Q1\n', 'id,name,type,qid\n,A,person,Q1\n']:
        f.write_text(bad)
        try:
            core.read_entities(f, types); raise AssertionError(bad)
        except ValueError:
            pass
print('ok')
