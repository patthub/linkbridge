"""Read entities with Wikidata links from CSV, fetch the linked items (read-only), evaluate each link.

Input CSV columns (other names via a mapping, see read_entities):
  id, name, type, qid           required (qid may be empty: entity not linked yet)
  identifier columns            as listed in types.toml [identifiers], e.g. viaf, issn, orcid
  year columns                  as listed per type, e.g. birth_year, death_year, start_year
  context, record_url, lang     optional, kept for review and for the LLM step
"""
import csv, difflib, io, json, os, re, sys, time, tomllib, unicodedata, urllib.error, urllib.parse, urllib.request
from pathlib import Path

TYPES_FILE = Path(__file__).with_name('types.toml')
WDQS = 'https://query.wikidata.org/sparql'
QID = re.compile(r'Q[1-9]\d*')
ORGANIZATION = 'Q43229'
BATCH = 50
SIMILAR = 0.8          # name vs best Wikidata label/alias below this -> name_mismatch
SEVERITY = ['invalid', 'missing', 'wrong_type', 'conflict', 'redirect', 'name_mismatch', 'unlinked', 'ok']


def load_types(path=None):
    cfg = tomllib.loads(Path(path or TYPES_FILE).read_text(encoding='utf-8'))
    for name, t in cfg['types'].items():
        unknown = set(t.get('identifiers', [])) - set(cfg['identifiers'])
        if unknown:
            raise ValueError(f'type {name}: identifiers not in [identifiers]: {sorted(unknown)}')
    return cfg


def read_entities(path, types, mapping=None, default_type=None):
    """mapping: {field: column in the file}, e.g. {'name': 'Nazwa', 'qid': 'wikidata'}. Returns a list of dicts."""
    mapping = mapping or {}
    text = Path(path).read_text(encoding='utf-8-sig')
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=',;\t')
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.DictReader(io.StringIO(text), dialect=dialect))
    out = []
    for n, r in enumerate(rows, 2):
        get = lambda k: (r.get(mapping.get(k, k)) or '').strip()
        e = {k: get(k) for k in ['id', 'name', 'type', 'qid', 'context', 'record_url', 'lang']}
        e['type'] = e['type'] or default_type or ''
        if e['type'] not in types['types']:
            raise ValueError(f'line {n}: type {e["type"]!r} is not one of {sorted(types["types"])}')
        if not e['id'] or not e['name']:
            raise ValueError(f'line {n}: id and name are required')
        e['qid'] = e['qid'].rsplit('/', 1)[-1]          # full entity URIs are accepted
        t = types['types'][e['type']]
        e['ids'] = {k: get(k) for k in t.get('identifiers', []) if get(k)}
        e['years'] = {k: get(k) for k in t.get('years', {}) if get(k)}
        out.append(e)
    return out


def user_agent():
    contact = os.environ.get('LINKBRIDGE_CONTACT', '')
    return f'linkbridge/0.1 ({contact or "contact not set: LINKBRIDGE_CONTACT"})'


def sparql(query, timeout=120, attempts=4):
    """Wikidata Query Service, POST, retries on 429 and 5xx."""
    data = urllib.parse.urlencode({'query': query, 'format': 'json'}).encode()
    for attempt in range(attempts):
        req = urllib.request.Request(WDQS, data, {'User-Agent': user_agent(), 'Accept': 'application/sparql-results+json'})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return [{k: v['value'] for k, v in b.items()} for b in json.load(r)['results']['bindings']]
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == attempts - 1:
                raise
            time.sleep(int(e.headers.get('Retry-After') or 0) or 10 * (attempt + 1))
    return []


def chunks(xs, n=BATCH):
    return [xs[i:i + n] for i in range(0, len(xs), n)]


def qid_of(uri):
    return uri.rsplit('/', 1)[-1]


def year_of(value):
    m = re.match(r'(-?\d{1,4})-', value)
    return int(m.group(1)) if m else None


def fetch(qids, types, query=sparql, delay=1.0):
    """{qid: {exists, redirect, labels, classes{qid: label}, coords, props{pid: set(values)}}} and {class: set(ancestors among checked)}."""
    pids = sorted(set(types['identifiers'].values()) | {p for t in types['types'].values() for p in t.get('years', {}).values()})
    info = {q: {'exists': False, 'redirect': '', 'labels': set(), 'classes': {}, 'coords': False, 'props': {}} for q in qids}
    for b in chunks(qids):
        vals = ' '.join('wd:' + q for q in b)
        for r in query(f'''SELECT ?q ?ver ?target ?cl ?clLabel ?coords WHERE {{ VALUES ?q {{ {vals} }}
              OPTIONAL {{ ?q schema:version ?ver }} OPTIONAL {{ ?q owl:sameAs ?target }}
              OPTIONAL {{ ?q wdt:P31 ?cl . OPTIONAL {{ ?cl rdfs:label ?clLabel FILTER(lang(?clLabel) = "en") }} }}
              BIND(EXISTS {{ ?q wdt:P625 [] }} AS ?coords) }}'''):
            i = info[qid_of(r['q'])]
            i['exists'] |= 'ver' in r
            i['redirect'] = qid_of(r['target']) if 'target' in r else i['redirect']
            if 'cl' in r:
                i['classes'][qid_of(r['cl'])] = r.get('clLabel', '')
            i['coords'] |= r.get('coords') == 'true'
        for r in query(f'SELECT ?q ?l WHERE {{ VALUES ?q {{ {vals} }} ?q rdfs:label|skos:altLabel ?l }}'):
            info[qid_of(r['q'])]['labels'].add(r['l'])
        if pids:
            for r in query(f'''SELECT ?q ?p ?v WHERE {{ VALUES ?q {{ {vals} }}
                  VALUES ?p {{ {' '.join('wdt:' + p for p in pids)} }} ?q ?p ?v }}'''):
                info[qid_of(r['q'])]['props'].setdefault(qid_of(r['p']), set()).add(r['v'])
        time.sleep(delay)
    # superclasses: which checked classes (expected per type + organization) each linked class belongs to (P279*)
    targets = sorted({c for t in types['types'].values() for c in t['classes']} | {ORGANIZATION})
    classes = sorted({c for i in info.values() for c in i['classes']})
    ancestors = {c: set() for c in classes}
    for b in chunks(classes):
        for r in query(f'''SELECT ?cl ?k WHERE {{ VALUES ?cl {{ {' '.join('wd:' + c for c in b)} }}
              VALUES ?k {{ {' '.join('wd:' + k for k in targets)} }} ?cl wdt:P279* ?k }}'''):
            ancestors[qid_of(r['cl'])].add(qid_of(r['k']))
        time.sleep(delay)
    return info, ancestors


def norm(s):
    s = re.sub(r'\(.*?\)', ' ', s).replace('ł', 'l').replace('Ł', 'L')
    s = ''.join(c for c in unicodedata.normalize('NFKD', s) if not unicodedata.combining(c))
    return ' '.join(re.sub(r'[\W_]+', ' ', s).casefold().split())


def name_forms(name, t):
    forms = {norm(name)}
    if t.get('name_order') == 'last_first' and ',' in name:
        last, first = name.split(',', 1)
        forms.add(norm(f'{first} {last}'))
    return forms - {''}


def similarity(name, labels, t):
    """Best (score, label). Ties go to the label closest to the name as written (diacritics, case)."""
    best, best_label = (0.0, 0.0), ''
    raw = {name.casefold()} | ({f'{name.split(",", 1)[1]} {name.split(",", 1)[0]}'.strip().casefold()}
                               if t.get('name_order') == 'last_first' and ',' in name else set())
    for f in name_forms(name, t):
        for l in sorted(labels):
            n = norm(l)
            s = 1.0 if f == n or sorted(f.split()) == sorted(n.split()) else difflib.SequenceMatcher(None, f, n).ratio()
            key = (s, max(difflib.SequenceMatcher(None, r, l.casefold()).ratio() + (l == l.strip() and l[:1].isupper()) * .01 for r in raw))
            if key > best:
                best, best_label = key, l
    return round(best[0], 3), best_label


def clean_id(v):
    return re.sub(r'\s+', '', v).upper()


def evaluate(e, info, ancestors, types):
    """One result row: status (most severe issue), issues, suggestions, what the linked item is."""
    t, issues, suggestions = types['types'][e['type']], [], []
    out = {'id': e['id'], 'name': e['name'], 'type': e['type'], 'qid': e['qid'], 'wd_label': '', 'classes': '',
           'is_a': '', 'similarity': '', 'redirect_to': ''}
    # for the review page (results.json only): the input fields and what Wikidata has for the same fields
    out['input'] = {k: e.get(k, '') for k in ['ids', 'years', 'context', 'record_url', 'lang']}
    out['wd'] = {}
    if not e['qid']:
        issues.append(('unlinked', 'no QID in the input'))
    elif not QID.fullmatch(e['qid']):
        issues.append(('invalid', f'not a QID: {e["qid"]}'))
    else:
        i = info[e['qid']]
        if i['redirect']:
            out['redirect_to'] = i['redirect']
            issues.append(('redirect', f'{e["qid"]} redirects to {i["redirect"]}'))
        elif not i['exists']:
            issues.append(('missing', 'item deleted or does not exist'))
        else:
            out['classes'] = '; '.join(l or c for c, l in i['classes'].items())
            out['wd'] = {'labels': sorted(i['labels'])[:20],
                         'ids': {c: sorted(i['props'].get(p, ())) for c, p in types['identifiers'].items() if i['props'].get(p)},
                         'years': {c: sorted({y for y in map(year_of, i['props'].get(p, ())) if y is not None})
                                   for c, p in t.get('years', {}).items() if i['props'].get(p)}}
            ok = any(set(t['classes']) & (ancestors.get(c, set()) | {c}) for c in i['classes'])
            if not ok:
                # organization before place: libraries, companies and the like often have coordinates too
                out['is_a'] = ('human' if 'Q5' in i['classes'] else
                               'organization' if any(ORGANIZATION in ancestors.get(c, ()) for c in i['classes']) else
                               'place' if i['coords'] else
                               'no class' if not i['classes'] else 'other')
                issues.append(('wrong_type', f'expected {e["type"]}, linked item is {out["is_a"]}: {out["classes"] or "no P31"}'))
            sim, label = similarity(e['name'], i['labels'], t)
            out['similarity'], out['wd_label'] = sim, label
            if sim < SIMILAR:
                issues.append(('name_mismatch', f'best Wikidata label {label!r} ({sim})'))
            for col, v in e['ids'].items():
                pid = types['identifiers'][col]
                wd = {clean_id(x) for x in i['props'].get(pid, ())}
                if not wd:
                    suggestions.append(('add_id', f'{pid} {v}'))
                elif clean_id(v) not in wd:
                    issues.append(('conflict', f'{col} {v} vs Wikidata {pid} {"|".join(sorted(wd))}'))
            for col, v in e['years'].items():
                pid = t['years'][col]
                wd = {y for y in map(year_of, i['props'].get(pid, ())) if y is not None}
                if wd and v.lstrip('-').isdigit() and all(abs(int(v) - y) > 1 for y in wd):
                    issues.append(('conflict', f'{col} {v} vs Wikidata {pid} {"|".join(map(str, sorted(wd)))}'))
    status = min((c for c, _ in issues), key=SEVERITY.index, default='ok')
    return {**out, 'status': status, 'issues': ' | '.join(f'{c}: {d}' for c, d in issues),
            'suggestions': ' | '.join(d for _, d in suggestions)}


def run(entities, types, query=sparql, delay=1.0):
    qids = sorted({e['qid'] for e in entities if QID.fullmatch(e['qid'])})
    info, ancestors = fetch(qids, types, query, delay)
    return [evaluate(e, info, ancestors, types) for e in entities]


COLUMNS = ['id', 'name', 'type', 'qid', 'status', 'issues', 'suggestions', 'wd_label', 'similarity', 'is_a', 'classes', 'redirect_to']


def write(results, out_dir):
    """results.csv (flat), results.json (with input and Wikidata values, read by the review page), summary.json."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / 'results.json').write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding='utf-8')
    with (out / 'results.csv').open('w', encoding='utf-8', newline='') as f:
        w = csv.DictWriter(f, COLUMNS, extrasaction='ignore')
        w.writeheader(); w.writerows(results)
    summary = {}
    for r in results:
        summary.setdefault(r['type'], {}).setdefault(r['status'], 0)
        summary[r['type']][r['status']] += 1
    (out / 'summary.json').write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding='utf-8')
    return summary
