# linkreview

Check the Wikidata links of your data, see what needs fixing, and prepare the fixes for review.

Status: early. Step 1 (input + evaluation) works; review, LLM-assisted decisions and LLM-assisted
data entry for new Wikidata items come next. Nothing is ever written to Wikidata by this tool: fixes
are exported for a human (QuickStatements, CSV).

## Evaluate a CSV file

```bash
export LINKREVIEW_CONTACT="you@example.org"        # Wikimedia asks for a contact in the User-Agent
python -m linkreview evaluate entities.csv -o out/ --limit 50
```

Input columns (use `--map name=Title,qid=wikidata` for other header names; `,` `;` or tab separated):

| column | |
|---|---|
| `id`, `name`, `type`, `qid` | required; `qid` may be empty or a full entity URI; `type` may be set for the whole file with `--type` |
| `viaf`, `isni`, `gnd`, `lc`, `nkc`, `bn`, `bne`, `orcid`, `issn` | optional identifiers, compared with the linked item |
| `birth_year`, `death_year` (person), `start_year` (periodical) | optional years, compared with ±1 year tolerance |
| `context`, `record_url`, `lang` | optional, for review and the LLM step |

Entity types, their expected Wikidata classes and identifiers are in `linkreview/types.toml` (`person`, `periodical`).

Output: `out/results.csv` (one row per entity) and `out/summary.json`. Status per entity, most severe first:

| status | meaning |
|---|---|
| `invalid` | the qid value is not a QID |
| `missing` | the item is deleted or does not exist |
| `wrong_type` | the item is not an instance of the expected classes (subclasses included); `is_a` says what it is: human, organization, place, other, no class |
| `conflict` | an identifier or year differs from Wikidata |
| `redirect` | the item redirects; `redirect_to` is the target |
| `name_mismatch` | no label or alias is similar to the name (below 0.8) |
| `unlinked` | no QID in the input |
| `ok` | none of the above |

`suggestions` lists identifiers from the input that the Wikidata item lacks.

## LLM (optional)

`linkreview/llm.py` connects any model: local (Ollama, LM Studio, llama.cpp, vLLM), Hugging Face Inference
Providers, OpenAI-compatible services, Anthropic. Configuration: `config/llm.example.toml`.

## Tests

```bash
python tests/test_core.py && python tests/test_llm.py
```

## Example

`examples/entities.csv` mixes correct and wrong links: p3 has a wrong death year, p4 points to another person,
p5 is not linked, m2–m3 point to a municipality and a band, m4 to a redirect.

## License

MIT, see `LICENSE`.
