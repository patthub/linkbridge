"""python -m linkreview evaluate INPUT.csv [-o OUT_DIR] [--type TYPE] [--map field=column,...] [--types types.toml] [--limit N]

Reads entities with Wikidata links, checks each link against Wikidata (read-only) and writes OUT_DIR/results.csv
and OUT_DIR/summary.json. Set LINKREVIEW_CONTACT (e-mail or URL) for the Wikidata Query Service User-Agent.
"""
import argparse, json, os, sys
from . import core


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
    x = a.parse_args(argv)
    types = core.load_types(x.types)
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
