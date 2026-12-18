# linkbridge

Connect your data to Wikidata: check existing links, find links for unlinked entities (with an LLM),
review the proposals, create and edit Wikidata items, and export or send the fixes.

Formerly `linkreview` (repository `wikidata-link-review`).

Status: early. Evaluation, review and LLM-assisted linking work; LLM-assisted data entry for new
Wikidata items comes next. Fixes are exported for a human (QuickStatements, CSV), or sent to Wikidata
from the review page with the reviewer's own Wikimedia account, after a preview (see below).

## Evaluate a CSV file

```bash
export LINKBRIDGE_CONTACT="you@example.org"        # Wikimedia asks for a contact in the User-Agent
python -m linkbridge evaluate entities.csv -o out/ --limit 50
```

Input columns (use `--map name=Title,qid=wikidata` for other header names; `,` `;` or tab separated):

| column | |
|---|---|
| `id`, `name`, `type`, `qid` | required; `qid` may be empty or a full entity URI; `type` may be set for the whole file with `--type` |
| `viaf`, `isni`, `gnd`, `lc`, `nkc`, `bn`, `bne`, `orcid`, `issn` | optional identifiers, compared with the linked item |
| `birth_year`, `death_year` (person), `start_year` (periodical) | optional years, compared with ±1 year tolerance |
| `context`, `record_url`, `lang` | optional, for review and the LLM step |

Entity types, their expected Wikidata classes and identifiers are in `linkbridge/types.toml` (`person`, `periodical`).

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

## Review the results

```bash
python -m linkbridge serve out/          # http://127.0.0.1:8765/
python -m linkbridge export out/         # or the export links on the page
```

The review page is a worklist: one row per entity that needs review, most severe first, with what the
linked item is according to Wikidata. The interface is available in English and Polish (switch in the header).
Selecting a row opens it in place: the entity's data and the Wikidata item side by side, with
differing values and identifiers missing in Wikidata highlighted, and the decision form. Keys: `↑` `↓`
(or `j` `k`) move, `1`–`4` choose the decision, `Enter` saves and opens the next open entity, `/` filters.
Decisions per entity:

| decision | |
|---|---|
| keep link | the link is correct; identifiers missing in Wikidata go to QuickStatements |
| change link | another QID, entered or chosen from a Wikidata search (items of the expected type first) |
| remove link | no Wikidata item fits and none should be created |
| create item | label, language, description, source URL; saving first searches Wikidata for duplicates by label and identifiers, and requires a choice: link to a found item, or confirm that none is the same |

Decisions are appended to `out/decisions.jsonl`; the latest per entity counts, earlier ones stay as history.
Exports: `decisions.csv` (all decisions), `link_fixes.csv` (changes for your database: relink, unlink,
create), `quickstatements.txt` (CREATE blocks with references, identifiers to add to kept items).
QuickStatements output is a draft: review it before running it under your Wikidata account.

The server binds to 127.0.0.1 and has no login; it is meant for one machine. Hosting for several
reviewers needs accounts and is planned.

## Linking with an LLM (optional)

```bash
python -m linkbridge link out/ --limit 10     # proposals for entities that need review
python -m linkbridge score out/               # proposals vs. decisions made so far
```

For each entity the linker collects Wikidata candidates (the current link and its redirect target, items
with the entity's identifiers, full-text search restricted to the type's classes, name search in the
entity's language and English), adds their data (description, classes, the type's `context_properties`
such as dates, country, occupation or publisher, number of Wikipedia articles), and asks the model to
choose one candidate or NONE, with confidence and evidence. The model cannot propose an item outside
the candidate list. Proposals go to `out/proposals.jsonl` and appear on the review page with
"Use this suggestion"; a decision saved from a suggestion records the model in `suggested_by`.

The linker is built for a small local model (tested: Gemma 4 E2B, 4-bit, llama.cpp on a laptop):

- Rules first, no model call: exactly one candidate of the expected type has an identifier from the
  dataset (`rule:identifier`), or has the same name with an agreeing year (`rule:name+year`). A year
  conflict blocks a rule. Each proposal records what decided it.
- Constrained output: the reply must follow a JSON schema whose `qid` can only be one of the candidates
  or NONE (llama.cpp, Ollama, vLLM, OpenAI-compatible servers; a server that rejects the schema is asked
  again without it, and the reply is still checked against the list).
- Audit: each proposal records the model, the prompt version (hash of the instructions), time and tokens;
  `out/llm_log.jsonl` keeps the full prompt and reply of every model call.
- `--candidates N` limits the candidates shown to the model; `--no-rules` sends every entity to the model.
- Server-specific options go to `[llm.extra]`, e.g. Gemma's thinking off (see `config/llm.example.toml`).
  On a first test, thinking off was about 7 times faster, but the model then guessed an item where with
  thinking it answered NONE; measure both on your data.

Blind review: with "Show suggestions" unchecked on the review page, proposals are hidden and the decisions
saved are marked `blind`. Decisions made before the linker ran count as blind too. `score` reports these
separately: they are the independent measure of the linker.

`score` reports accuracy, precision and recall of NONE for the linker and for a baseline without a
model (first candidate of the expected type whose label matches the name), and candidate recall (how
often the item chosen by the reviewer was among the candidates). Results are given for all
decisions, by source (each rule, the model) and for blind decisions, with mean time and tokens per model call.

The `context` column of the input is passed to the model: for bibliographic data, for example the
record title, co-authors, journal, year and source bibliography.

## Writing to Wikidata (optional)

The review page can send the edits that the decisions imply (new items, identifiers added to kept items;
the same content as `quickstatements.txt`) to Wikidata with the reviewer's own Wikimedia account. Each
send shows a preview first, edits go out one item at a time with `maxlag`, and every attempt is logged in
`OUT/edits.jsonl` (user, wiki, lines, created or edited QIDs, error). QIDs of created items are filled in
`link_fixes.csv`. Large batches belong to a bot account with a bot flag, after discussion on Wikidata.

Account (environment variables only; nothing is stored on disk):

- Testing, one person: register an owner-only OAuth 2.0 consumer on meta.wikimedia.org
  (`Special:OAuthConsumerRegistration/propose/oauth2`, "This consumer is for use only by …") and set
  `WIKIMEDIA_ACCESS_TOKEN` to its access token, or `WIKIMEDIA_ACCESS_TOKEN_FILE` to a file holding it
  (outside any repository, `chmod 600`; the server refuses a file others can read).
- Several reviewers: register a consumer for others (reviewed by Wikimedia OAuth admins), with
  "Client is confidential", callback `http://localhost:8765/auth/callback` (or `LINKBRIDGE_CALLBACK`),
  grants "Edit existing pages" and "Create, edit, and move pages"; set `WIKIMEDIA_CLIENT_ID` and
  `WIKIMEDIA_CLIENT_SECRET`. The page shows "Log in with Wikimedia".

The account must be exempt from CAPTCHA, which the API cannot answer: on Wikidata autoconfirmed (4 days and
50 edits) or the `confirmed` right from an administrator; on test.wikidata.org 4 days and 10 edits. Otherwise
Wikidata refuses each edit with "Incorrect or missing CAPTCHA".

Target: `LINKBRIDGE_WIKI=test` (default, test.wikidata.org) or `LINKBRIDGE_WIKI=wikidata`. Property and item
ids on test.wikidata.org differ from Wikidata, so there only labels and descriptions of new items are sent.

```bash
WIKIMEDIA_ACCESS_TOKEN=... python -m linkbridge serve out/        # test.wikidata.org
LINKBRIDGE_WIKI=wikidata WIKIMEDIA_ACCESS_TOKEN=... python -m linkbridge serve out/
```

### Editing an existing item

"Edit an item in Wikidata" in the entity panel opens an item by QID or by search, on the configured wiki
(the linked item, or the new link of a relink decision, opens directly). It shows labels and descriptions
and the item's statements, and allows:

- adding, changing or removing a label or description in any language;
- changing the value or rank of a statement, or removing it (qualifiers and references of a changed
  statement are kept); values of item, string, identifier, URL, monolingual text and date properties;
- adding statements, with a source URL and retrieval date as reference; the entity's identifiers and years
  that the item lacks are offered as checkboxes.

The preview lists the changes; the edit is sent with the revision that was read, so Wikidata refuses it if
the item changed in the meantime. Edits are logged in `OUT/edits.jsonl` with the item and the changes.

Relink decisions add the entity's identifiers to the new item; statements the item already has are skipped.

## LLM configuration

`linkbridge/llm.py` connects any model: local (Ollama, LM Studio, llama.cpp, vLLM), Hugging Face Inference
Providers, OpenAI-compatible services, Anthropic. Configuration: `config/llm.example.toml`.

## Tests

```bash
python tests/test_core.py && python tests/test_review.py && python tests/test_linker.py && python tests/test_llm.py && python tests/test_wikiedit.py
```

## Example

`examples/entities.csv` mixes correct and wrong links: p3 has a wrong death year, p4 points to another person,
p5 is not linked, m2–m3 point to a municipality and a band, m4 to a redirect.

## License

MIT, see `LICENSE`.
