"""python -m linkreview evaluate INPUT.csv [-o OUT_DIR] [--type TYPE] [--map field=column,...] [--types types.toml] [--limit N]
python -m linkreview serve OUT_DIR [--port 8765]
python -m linkreview export OUT_DIR

evaluate: checks each link against Wikidata (read-only), writes OUT_DIR/results.csv, results.json, summary.json.
serve: review page for OUT_DIR; decisions go to OUT_DIR/decisions.jsonl.
export: decisions.csv, link_fixes.csv, quickstatements.txt in OUT_DIR from the current decisions.
Set LINKREVIEW_CONTACT (e-mail or URL) for the Wikimedia User-Agent.
"""
import argparse, json, os, sys
from pathlib import Path
from . import core, review


def main(argv=None):
    a = argparse.ArgumentParser(prog='linkreview')
    sub = a.add_subparsers(dest='cmd', required=True)
    ev = sub.add_parser('evaluate', help='evaluate the Wikidata links of a CSV file')
    ev.add_argument('input')
    ev.add_argument('-o', '--out', default='out')
    ev.add_argument('--type', help='entity type for rows without a type column')
    ev.add_argument('--map', default='', help='field=column pairs, e.g. name=Nazwa,qid=wikidata')
    ev.add_argument('--types', help='types file (default: linkreview/types.toml)')
    ev.add_argument('--limit', type=int, help='first N rows only (test runs)')
    sv = sub.add_parser('serve', help='open the review page for an evaluated directory')
    sv.add_argument('out')
    sv.add_argument('--port', type=int, default=8765)
    sv.add_argument('--types')
    ex = sub.add_parser('export', help='write the exports of the current decisions')
    ex.add_argument('out')
    ex.add_argument('--types')
    x = a.parse_args(argv)
    types = core.load_types(x.types)
    if x.cmd == 'serve':
        return review.serve(x.out, types, port=x.port)
    if x.cmd == 'export':
        results, decisions = review.load_results(x.out), review.load_decisions(x.out)
        for name, body in [('decisions.csv', review.export_decisions(results, decisions)),
                           ('link_fixes.csv', review.export_link_fixes(results, decisions)),
                           ('quickstatements.txt', review.export_quickstatements(results, decisions, types))]:
            (Path(x.out) / name).write_text(body, encoding='utf-8')
            print(f'-> {x.out}/{name}', file=sys.stderr)
        return
    mapping = dict(p.split('=', 1) for p in x.map.split(',') if p)
    entities = core.read_entities(x.input, types, mapping, x.type)[:x.limit]
    if not os.environ.get('LINKREVIEW_CONTACT'):
        print('note: LINKREVIEW_CONTACT is not set; Wikimedia asks for a contact in the User-Agent', file=sys.stderr)
    n = len({e['qid'] for e in entities if e['qid']})
    print(f'{len(entities)} entities, {n} distinct QIDs, about {4 * (n // core.BATCH + 1)} Wikidata queries', file=sys.stderr)
    summary = core.write(core.run(entities, types), x.out)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    print(f'-> {x.out}/results.csv', file=sys.stderr)


if __name__ == '__main__':
    main()
