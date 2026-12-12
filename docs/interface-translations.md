# Contributing interface translations

Application copy belongs in `frontend/messages/nl.json` and `en.json`. Use typed
whole-message functions from `src/paraglide/messages.js`, and subscribe with
`useLocale()` in each rendering component. Dutch is the fallback. Use complete
messages for counts and interpolations; do not assemble translated sentences by
lowercasing labels or translating fragments. Keep message functions in enum maps,
validators and async notices; evaluate them during render in the current locale.
`useFeedback`, `textNotice`, `errorNotice` and `FeedbackError` retain that contract.
Browser history stores serializable message codes, never functions or translated
text. The destination translates the code when rendering.

API feedback uses stable codes, safe parameters and field paths. Unknown errors
use the translated operation fallback; raw server/provider/JavaScript diagnostics
and submitted values are never interface messages. See [API errors](api-errors.md).

Never translate authored titles, Markdown, captions, alt text, filenames, places,
packing names/categories or templates. The text a visitor can receive may be *written* in both languages by the
owner (`<field>_nl`, `<field>_en`, stored as two texts; see [the domain model](domain-model.md)); the application
still never translates it itself. A visitor gets the version in their interface language and, where the owner
wrote only the other one, that text unchanged with a `<field>_lang` marker, so the page sets `lang` on the element
and a screen reader uses the right voice. The page (`ProjectionView`) marks every authored text it shows with
`lang`: the delivered `<field>_lang` where there is one, else the language the document is in (the language it
asked for, else the `Content-Language` the server answered with for the trip's own). Sentences the interface builds
around an authored name ("Stay: Hotel") stay in the interface language. A visitor with no language of their own
saved reads a trip in the trip's own language, interface included, without that becoming their choice; their own
choice (the language control) wins, is remembered, and makes the page ask for the document again with `?lang=`
while keeping what it shows. Index pages ask for the interface language. The owner's own record text is never
switched by the interface locale, and the owner's lists and details mark each authored text with its language the
same way (`AuthoredText`, `lang` from the record's `<field>_nl`/`<field>_en` and the trip's content language).
A place's **local name** (`local_name`, #376) is not a third language version: it is the name as written where the
place is, in a language the application cannot know, so no `lang` is set on it anywhere (the input, the owner's
lists and details, the place-search results, the visitor page; `LocalName` and `LocalNameField` add `dir="auto"`
only, and the input turns off spell checking). The provider's own Dutch and English names are the exception: they
come from the tags `name:nl` and `name:en`, so they carry `lang="nl"` and `lang="en"` where they are offered
(`SuggestedNamesNotice`). An owner editor shows the two versions of a field behind a Dutch | English switch (`LocalizedField`), and a new
trip or collection is written in the interface language it was opened in. App-created defaults and snippets use the
locale only at creation/insertion. Never recognize saved authored text by matching
it to a default. Keep ISO input values, endpoint timezones, date precision, numeric
payloads and integer grams unchanged. Display formatting uses `locale.tsx`/Day.js.
Keep route paths, anchors, auth callbacks, ownership, projection allowlists and
share privacy unchanged. Use the existing Travel tokens and Base UI controls.

## Repeatable audit

From `frontend/`, using `.node-version` and the pnpm version in `package.json`:

```sh
pnpm install --frozen-lockfile
pnpm locale:audit
pnpm locale:audit --all > /tmp/travel-interface-literals.txt
pnpm typecheck
pnpm lint
pnpm format:check
pnpm test --maxWorkers=2
pnpm build
```

The audit compares catalogue keys, interpolation names, plural declarations,
selectors and each match branch with `scripts/check-message-parity.mjs`, which
Worktime, Daynest, Champagne Festival and Bordertax also run in CI as
`pnpm check-message-parity`; keep its logic in step across them. The audit also
catches visible JSX, copy attributes, prose literals, template fragments and eager
module-level `m` calls. `scripts/locale-audit.mjs` is shared with those projects and
holds no project data; each project keeps its own `scripts/locale-audit-exclusions.mjs`.
Exact source/value exclusions state their reason; do not approve a component wholesale.
`excludedFiles` lists the few files that hold no interface copy (authored data,
development fixtures) and `diagnosticCallees` names logging helpers. Class-name
helpers (`cn`, `cva`), `console`/`logger` calls, `new …Error(…)` messages, directives,
colours and media queries are ignored by design, so an application that renders
`error.message` must route it through a translated fallback. CI runs this audit, generated type checks and
the full regression suite. Negative TypeScript assertions ensure generated
message keys and interpolation inputs remain typed. Plural regression tests
cover every plural message at 0, 1 and multiple, including authored interpolation.

The audit also reads the catalogue itself. A key that no source names fails as
unused: `src/` (without generated `paraglide/`), `e2e/` and `scripts/` are
tokenised, so `m.key`, a quoted key and a property all count as references. Delete
the message when it is dead. A message read through a computed lookup (`m[name]`)
cannot be seen by name; list it in `computedMessageKeys` in
`scripts/locale-audit-exclusions.mjs` with the reason. Prefer a map of direct `m.key`
references, which needs no entry. A one-word connective (`of`, `on`, `van`, `op`,
...) or a word joined to other text by a leading or trailing separator or space
(`· on`) fails as a sentence fragment: write a whole message with interpolation
instead. A label ending in a colon is a whole label. A fragment that cannot be
replaced yet is listed in `fragmentMessages` in the same file with a reason; the list
is empty, only shrinks and is never extended for new copy. Both lists are optional, so
a project sharing the script without them is checked without exceptions.

Name a key after the area it belongs to (`trips_`, `stays_`, `routes_`, `visits_`,
`areas_`, `locations_`, `updates_`, `tasks_`, `capture_`, `map_`, `merge_`,
`alternatives_`, `packing_`, `media_`, `publication_`, `sharing_`, `library_`,
`offline_`, `live_`, `precision_`, `common_`, ...), not after the file that happens to
render it. A key that starts with a prefix listed in `retiredKeyPrefixes` (`assets_`,
`owner_`) fails the audit. A key used by several areas takes the area of most of its
call sites, or `common_` when none leads.

Name the rest of the key after the place and purpose of the message
(`areas_delete_blocked_hint`, `locations_address_edit_hint`, `stays_intro`), never after
the English sentence: reworded copy would leave a key that says something else. Keep a
key short (about 60 characters at most) and give two messages that need the same text a
name that says where each is used, not a numeric suffix (`_2`). Use the suffixes
`_hint`, `_intro`, `_notice`, `_error`, `_warning`, `_empty`, `_title`, `_description`,
`_label` and `_action` for the kind of text.

Identical English and Dutch values under two keys are merged unless a noun and a
button must be able to diverge. Kept on purpose: the `visitor_*` messages next to their
owner-side nouns (a visitor view may be reworded without touching the editor), the
`audit_*` record nouns, the `preset_*` and `sharing_` role labels, and values that
match in English only (the Dutch differs, so the contexts differ).

Messages that show a count take plural variants (`input count` plus
`local countPlural = count: plural`) with a `one` and an `other` branch in every
locale, so "1 day" never reads "1 days". Name parameters after what they hold
(`{name}`, `{count}`, `{visits}`), not by position (`{p0}`); the plural regression
test covers every plural message at 0, 1 and several.

Copy that lives outside the catalogue follows the same rule: the PDF renderer's label
tables (`backend/app/services/pdf_renderer.py`) and the Home Assistant translations
(`custom_components/travel/translations/`) are checked by
`backend/tests/test_label_parity.py`, which requires the same keys and placeholders in
every locale. The frontend parity script is shared with other apps and is left alone.

The scanner is a review aid. The `--all` output includes single-word enum values,
CSS, selectors, ISO/Day.js patterns, URL/path fragments and other protocol literals.
Review it against the [source inventory](decisions/281-interface-translations.md),
including newly added production files. Trace dynamic strings through JSX,
attributes, validators, async fallbacks, stored notices, enum maps and offline
snapshots. A literal-free component can still render stale translated data.
Check module-level spreads of translated getter maps and writes to state/history.
Fix application copy; explicitly document authored/provider/static/protocol
exclusions. Test the audit itself when changing candidate detection or contracts.

Browser review uses fictional data, removed afterwards. Review signed-out/owner
shells, settings, record/discard dialogs, capture, library/media/publication, maps,
packing/offline reopening, public index/story/gallery and unlisted routes in both
locales and themes. Check 375 px layouts, keyboard entry/Escape/focus return,
accessible labels and status text. Switch with dirty editors, pending feedback,
selected uploads and focus. Verify authored data and submitted dates/numbers.
Record the checks performed and distinguish browser review from automated coverage.
No operational travel content belongs in Git.

## Exclusions

Catalogues contain application copy only. Authored fields, provider brands and
attribution, language autonyms, diagnostic-only text, legacy enum lookup keys,
styles, identifiers, formatting patterns and protocol examples are excluded.
The retired static archive archive is excluded and never published.

Generated `paraglide/` output is ignored and must compile from a clean checkout.
Paraglide v3 uses groups of 100 physical messages per module in Vite development
and tests. This bounds fresh-document requests for reloads and session-renewal
callbacks; one module per message otherwise produces thousands of requests.
Production writes one physical module per message. Both write real files into
`src/paraglide`, so a build can run beside the dev server. Check the existing
bundle budgets when changing either output mode.
Test fixtures/helpers and styling/type infrastructure contain no production copy.
Static Dutch entry titles/descriptions are intentional no-JS fallback metadata;
runtime metadata changes in place. The manifest keeps `Travel`, `/admin/` start
URL/scope and fixed icons; locale switches do not rename an installed app.
The service worker caches the locale bootstrap for offline reopening.

Legacy emergency labels are compatibility lookup keys evaluated through messages.
Authored snapshot labels and text remain unchanged.
