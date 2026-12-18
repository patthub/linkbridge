"""Linker: proposes a Wikidata item (or NONE) for an entity, from its context, the candidates' Wikidata data
and the model's own knowledge. The model may only choose among retrieved candidates; a person confirms
every proposal on the review page.

Proposals are appended to OUT_DIR/proposals.jsonl; the latest per entity counts.
"""
import hashlib, json, re, time
from pathlib import Path
from . import core, llm, review

MAX_CANDIDATES = 8
SYSTEM = """You link entities from a bibliographic dataset to Wikidata.
You get one entity with what the dataset knows about it, and a list of Wikidata candidates with their data.
Choose the candidate that is the same real-world entity, or NONE if no candidate is.
Use the entity's context, the candidates' data and your own knowledge of the subject.
A candidate of the wrong kind (for example a band or a town for a periodical) is never the answer.
Two candidates with the same name are told apart by dates, country, language, occupation or publisher.
If the data does not decide between candidates, answer NONE rather than guess.
Answer with one JSON object and nothing else:
{"qid": "Q... or NONE", "confidence": a number from 0 to 1, "evidence": "one or two sentences naming the facts that decided"}"""
PROMPT_VERSION = hashlib.sha1(SYSTEM.encode()).hexdigest()[:8]   # changes whenever the instructions change


def answer_schema(qids):
    """Constrained decoding: the model can only write one of the candidates or NONE."""
    return {'type': 'object', 'additionalProperties': False, 'required': ['qid', 'confidence', 'evidence'],
            'properties': {'qid': {'type': 'string', 'enum': list(qids) + ['NONE']},
                           'confidence': {'type': 'number', 'minimum': 0, 'maximum': 1},
                           'evidence': {'type': 'string', 'maxLength': 400}}}


def search_name(r, t):
    """Name as people search for it: 'Nowak, Jan' -> 'Jan Nowak' for last_first types."""
    if t.get('name_order') == 'last_first' and ',' in r['name']:
        last, first = r['name'].split(',', 1)
        return f'{first.strip()} {last.strip()}'
    return r['name']


def candidates(r, types, api=review._api, query=None, limit=MAX_CANDIDATES):
    """Current link and redirect target, items with the entity's identifiers, typed and name search
    in the entity's language and English. Items of the expected type first. [{qid, label, description, by, fits}]"""
    t = types['types'][r['type']]
    query = query or (lambda q: core.sparql(q, timeout=30, attempts=2))
    ids = [(types['identifiers'][c], v) for c, v in r['input']['ids'].items()]
    found = {}
    langs = list(dict.fromkeys([(r['input'].get('lang') or 'en').lower(), 'en']))
    for i, lang in enumerate(langs):
        for h in review.search(search_name(r, t), lang, ids if i == 0 else (), t['classes'], api, query):
            found.setdefault(h['qid'], h)
    extra = []
    if core.QID.fullmatch(r['qid']) and r['status'] not in ('missing', 'redirect'):
        extra.append((r['qid'], 'current link', r['status'] != 'wrong_type'))
    if r.get('redirect_to'):
        extra.append((r['redirect_to'], 'redirect target', None))
    for q, by, fits in extra:
        h = found.setdefault(q, {'qid': q, 'label': '', 'description': '', 'by': by, 'fits': fits})
        h['by'] = by
    hits = sorted(found.values(), key=lambda h: (h.get('fits') is False, h['by'] == 'name'))
    keep = [h for h in hits if h['by'] in ('current link', 'redirect target')]
    return keep + [h for h in hits if h not in keep][:limit - len(keep)]


def describe(qids, props, lang='en', query=core.sparql):
    """{qid: {'label', 'description', 'is_a': [..], 'sitelinks': n, 'facts': {property label: [values]}}}"""
    out = {q: {'label': '', 'description': '', 'is_a': [], 'sitelinks': 0, 'facts': {}, 'years': {}, '_l': {}, '_d': {}} for q in qids}
    if not qids:
        return out
    vals = ' '.join('wd:' + q for q in qids)
    langs = ', '.join(f'"{l}"' for l in dict.fromkeys([lang, 'en']))
    for r in query(f'''SELECT ?q ?l ?d (lang(?l) AS ?l_lang) (lang(?d) AS ?d_lang) ?clLabel ?links WHERE {{ VALUES ?q {{ {vals} }}
          OPTIONAL {{ ?q rdfs:label ?l FILTER(lang(?l) IN ({langs})) }}
          OPTIONAL {{ ?q schema:description ?d FILTER(lang(?d) IN ({langs})) }}
          OPTIONAL {{ ?q wdt:P31 ?cl . ?cl rdfs:label ?clLabel FILTER(lang(?clLabel) = "en") }}
          OPTIONAL {{ ?q wikibase:sitelinks ?links }} }}'''):
        i = out.get(core.qid_of(r['q']))
        if i is None:
            continue
        for k in ['l', 'd']:
            if r.get(k):
                i['_' + k][r[k + '_lang']] = r[k]
        if r.get('clLabel') and r['clLabel'] not in i['is_a']:
            i['is_a'].append(r['clLabel'])
        i['sitelinks'] = int(r.get('links', 0) or 0)
    for i in out.values():   # the entity's language first, then English
        l, d = i.pop('_l'), i.pop('_d')
        i['label'], i['description'] = l.get(lang) or l.get('en', ''), d.get(lang) or d.get('en', '')
    if props:
        for r in query(f'''SELECT ?q ?p ?pLabel ?v ?vLabel WHERE {{ VALUES ?q {{ {vals} }}
              VALUES ?p {{ {' '.join('wdt:' + p for p in props)} }} ?q ?p ?v .
              ?prop wikibase:directClaim ?p ; rdfs:label ?pLabel FILTER(lang(?pLabel) = "en")
              OPTIONAL {{ ?v rdfs:label ?vLabel FILTER(lang(?vLabel) = "en") }} }}'''):
            if core.qid_of(r['q']) not in out:
                continue
            v = r.get('vLabel') or r['v']
            y = core.year_of(r['v']) if re.match(r'-?\d{4}-\d\d-\d\dT', r['v']) else None
            v = str(y) if y is not None else core.qid_of(v) if v.startswith('http') else v
            if y is not None:
                out[core.qid_of(r['q'])]['years'].setdefault(core.qid_of(r['p']), []).append(y)
            facts = out[core.qid_of(r['q'])]['facts'].setdefault(r['pLabel'], [])
            if v not in facts:
                facts.append(v)
    return out


def prompt(r, t, cands, info):
    lines = [f'Entity: {r["name"]}', f'Type: {r["type"]}']
    if r['input']['ids']:
        lines.append('Identifiers in the dataset: ' + ', '.join(f'{k} {v}' for k, v in r['input']['ids'].items()))
    if r['input']['years']:
        lines.append('Years in the dataset: ' + ', '.join(f'{k.replace("_", " ")} {v}' for k, v in r['input']['years'].items()))
    if r['input'].get('lang'):
        lines.append(f'Language in the dataset: {r["input"]["lang"]}')
    if r['input'].get('context'):
        lines.append(f'Context: {r["input"]["context"]}')
    if r['qid']:
        lines.append(f'Currently linked to: {r["qid"]} ({r.get("classes") or "status: " + r["status"]})')
    lines += ['', 'Candidates:']
    for c in cands:
        i = info.get(c['qid'], {})
        bits = [i.get('description') or c.get('description') or 'no description']
        if i.get('is_a'):
            bits.append('instance of: ' + ', '.join(i['is_a'][:4]))
        bits += [f'{k}: {", ".join(v[:4])}' for k, v in i.get('facts', {}).items()]
        bits.append(f'Wikipedia articles: {i.get("sitelinks", 0)}')
        if c['by'] != 'name':
            bits.append(f'found by: {c["by"]}')
        lines.append(f'- {c["qid"]}: {i.get("label") or c.get("label") or "(no label)"}; ' + '; '.join(bits))
    return '\n'.join(lines)


def parse(reply, allowed):
    """(qid or 'NONE', confidence, evidence) from the model's reply; raises ValueError if unusable."""
    text = re.sub(r'<think>.*?</think>', '', reply, flags=re.S)
    for chunk in reversed(re.findall(r'\{[^{}]*\}', text)):
        try:
            j = json.loads(chunk)
        except json.JSONDecodeError:
            continue
        if 'qid' not in j:
            continue
        q = str(j['qid']).strip().upper()
        if q != 'NONE' and q not in allowed:
            raise ValueError(f'the model chose {q}, which is not among the candidates')
        try:
            conf = max(0.0, min(1.0, float(j.get('confidence', 0))))
        except (TypeError, ValueError):
            conf = 0.0
        return q, conf, str(j.get('evidence', ''))[:600]
    raise ValueError('no JSON answer with "qid" in the reply')


def years_agree(r, t, i):
    """(agreeing, conflicting) counts of the entity's years vs the candidate's (1 year tolerance)."""
    ok = bad = 0
    for col, v in r['input']['years'].items():
        have = i['years'].get(t['years'].get(col, ''), [])
        if have and v.lstrip('-').isdigit():
            if any(abs(int(v) - y) <= 1 for y in have):
                ok += 1
            else:
                bad += 1
    return ok, bad


def rule(r, t, cands, info):
    """Cases that need no model: (qid, evidence, rule name) or None.
    identifier: exactly one candidate of the expected type has an identifier from the dataset, no year conflict.
    name+year: exactly one candidate of the expected type has the same name, and a year agrees without conflict."""
    by_id = {c['qid'] for c in cands if c.get('fits') and re.match(r'P\d+ ', c['by'])}
    if len(by_id) == 1:
        q = by_id.pop()
        if not years_agree(r, t, info[q])[1]:
            c = next(c for c in cands if c['qid'] == q)
            return q, f'Same {c["by"]} as the dataset; instance of the expected type.', 'rule:identifier'
    same = [c['qid'] for c in cands if c.get('fits') and info[c['qid']]['label']
            and core.similarity(r['name'], {info[c['qid']]['label']}, t)[0] == 1.0]
    if len(same) == 1:
        ok, bad = years_agree(r, t, info[same[0]])
        if ok and not bad:
            return same[0], 'The only candidate of the expected type with this name; the years agree.', 'rule:name+year'
    return None


def propose(r, types, cfg, complete=llm.complete, api=review._api, query=core.sparql, max_candidates=MAX_CANDIDATES, rules=True):
    """One proposal dict for result row r. '_audit' (prompt and reply) is written to the log by run(), not kept."""
    t = types['types'][r['type']]
    p = {'id': r['id'], 'qid': '', 'label': '', 'confidence': '', 'evidence': '', 'error': '',
         'model': f'llm:{cfg["provider"]}/{cfg["model"]}', 'prompt_version': PROMPT_VERSION, 'llm': {}, 'candidates': []}
    cands = candidates(r, types, api, query, max_candidates)
    if not cands:
        p.update(qid='NONE', confidence=1.0, evidence='No Wikidata items found by name or identifiers.', model='rule:no-candidates')
    else:
        info = describe([c['qid'] for c in cands], t.get('context_properties', []), (r['input'].get('lang') or 'en').lower(), query)
        p['candidates'] = [{'qid': c['qid'], 'label': info[c['qid']]['label'] or c['label'],
                            'description': info[c['qid']]['description'] or c['description'],
                            'fits': c.get('fits'), 'by': c['by']} for c in cands]
        hit = rule(r, t, cands, info) if rules else None
        if hit:
            p.update(qid=hit[0], confidence=1.0, evidence=hit[1], model=hit[2])
        else:
            text, meta = prompt(r, t, cands, info), {}
            try:
                reply = complete(text, system=SYSTEM, cfg=cfg, schema=answer_schema([c['qid'] for c in cands]), info=meta)
                p['_audit'] = {'prompt': text, 'reply': reply}
                q, conf, ev = parse(reply, {c['qid'] for c in cands})
                p.update(qid=q, confidence=conf, evidence=ev)
            except (ValueError, llm.LLMError) as e:
                p['error'] = str(e)
            p['llm'] = meta
    p['label'] = next((c['label'] for c in p['candidates'] if c['qid'] == p['qid']), '')
    p['created_at'] = time.strftime('%Y-%m-%dT%H:%M:%S')
    return p


def load_proposals(out_dir):
    f = Path(out_dir) / 'proposals.jsonl'
    latest = {}
    if f.exists():
        for line in f.read_text(encoding='utf-8').splitlines():
            if line.strip():
                p = json.loads(line)
                latest[p['id']] = p
    return latest


def run(out_dir, types, cfg, statuses=None, limit=None, redo=False, complete=llm.complete, log=print, **kw):
    """Proposals for entities that need review (or the given statuses); skips those with a proposal unless redo.
    Writes proposals.jsonl and, for model calls, llm_log.jsonl (system prompt and its version, prompt, reply)."""
    done = {} if redo else load_proposals(out_dir)
    todo = [r for r in review.load_results(out_dir)
            if (r['status'] in statuses if statuses else r['status'] != 'ok') and r['id'] not in done][:limit]
    out = Path(out_dir)
    with (out / 'proposals.jsonl').open('a', encoding='utf-8') as f, (out / 'llm_log.jsonl').open('a', encoding='utf-8') as audit:
        for n, r in enumerate(todo, 1):
            p = propose(r, types, cfg, complete, **kw)
            if '_audit' in p:
                audit.write(json.dumps({'id': r['id'], 'created_at': p['created_at'], 'model': p['model'],
                                        'prompt_version': PROMPT_VERSION, 'system': SYSTEM, **p.pop('_audit')}, ensure_ascii=False) + '\n')
                audit.flush()
            f.write(json.dumps(p, ensure_ascii=False) + '\n'); f.flush()
            log(f'{n}/{len(todo)} {r["name"][:40]}: {p["error"] or p["qid"]} {p["confidence"]} ({p["model"]}, '
                f'{p["llm"].get("seconds", 0)} s)')
    return len(todo)


def truth(r, d):
    return {'keep': r['qid'], 'relink': d['new_qid']}.get(d['action'], 'NONE') or 'NONE'


def baseline(r, p, types):
    """Without a model: the first candidate of the expected type whose label matches the name (0.8), else NONE."""
    t = types['types'][r['type']]
    for c in p['candidates']:
        if c.get('fits') and core.similarity(r['name'], {c['label']}, t)[0] >= core.SIMILAR:
            return c['qid']
    return 'NONE'


def metrics(rows, pred):
    y = [(truth(r, d), pred(r, p)) for r, d, p in rows]
    said_none = [t for t, q in y if q == 'NONE']
    is_none = [q for t, q in y if t == 'NONE']
    return {'n': len(y), 'accuracy': round(sum(t == q for t, q in y) / len(y), 3) if y else None,
            'none_precision': round(sum(t == 'NONE' for t in said_none) / len(said_none), 3) if said_none else None,
            'none_recall': round(sum(q == 'NONE' for q in is_none) / len(is_none), 3) if is_none else None}


def score(results, decisions, proposals, types):
    """Proposals and the no-model baseline against human decisions: all, by source (each rule, the model),
    and decisions independent of the proposals ('blind': made with suggestions hidden or before the proposal)."""
    rows = [(r, decisions[r['id']], proposals[r['id']]) for r in results
            if r['id'] in decisions and r['id'] in proposals and not proposals[r['id']]['error']]
    s = {'compared': len(rows), 'accepted_from_proposal': sum(1 for _, d, _ in rows if d.get('suggested_by')),
         'errors': sum(1 for p in proposals.values() if p['error'])}
    if not rows:
        return s
    linker_pred, base_pred = (lambda r, p: p['qid']), (lambda r, p: baseline(r, p, types))
    s['linker'], s['baseline'] = metrics(rows, linker_pred), metrics(rows, base_pred)
    src = lambda p: p['model'] if p['model'].startswith('rule:') else 'model'
    s['by_source'] = {k: metrics([x for x in rows if src(x[2]) == k], linker_pred) for k in sorted({src(x[2]) for x in rows})}
    # independent of the proposal: made with suggestions hidden, or before the proposal existed
    blind = [x for x in rows if x[1].get('blind') or x[1]['created_at'] < x[2]['created_at']]
    s['blind'] = {'linker': metrics(blind, linker_pred), 'baseline': metrics(blind, base_pred)}
    found = [t in {c['qid'] for c in p['candidates']} for r, d, p in rows if (t := truth(r, d)) != 'NONE']
    s['candidate_recall'] = round(sum(found) / len(found), 3) if found else None
    llm_calls = [p['llm'] for p in proposals.values() if p.get('llm')]
    if llm_calls:
        s['model_calls'] = {'n': len(llm_calls), 'seconds_mean': round(sum(m.get('seconds', 0) for m in llm_calls) / len(llm_calls), 1),
                            'tokens_mean': round(sum((m.get('prompt_tokens') or 0) + (m.get('completion_tokens') or 0) for m in llm_calls) / len(llm_calls))}
    return s
