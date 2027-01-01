# Build a private practice bank offline

Use only permitted, learner-independent bank material. Never start from a
learner database, corpus archive, Bluebook history or student export. Keep
all inputs and outputs outside Git. From the project environment, with the
private input and destination directories already present, run

```sh
python -m satprep.corpus.clean_bank imports/bank.json data/clean-bank.json
```

The input is a nonempty JSON array of normalized bank records, as produced
by the Question Bank normalizer. Each record requires

- `domain` and `skill` from the same entry in `satprep.config.OFFICIAL_SKILLS`
- a nonempty `stem` and two to eight `choices` in letter order, starting at A
- `correct`, the uppercase letter of the answer key

Choices may be plain strings or objects with `letter`, `text` and an optional
boolean `is_correct` consistent with the key. Optional record fields are
`passage`, `rationale`, `ext_id` (the original bank ID using ASCII letters,
digits, underscores or hyphens), `difficulty` (easy, medium or hard, otherwise
unknown), `visuals` and `images`. Extra fields, duplicate fingerprints and
repeated nonempty IDs reject the entire build. Reasoning tags are derived
from the content alone.

List visuals in display order. Each has either `kind` equal to `table` with
`html` for the table sanitizer, or `kind` equal to `image` with `file` naming
a regular sibling file. Use bare names with a lowercase png, jpg, jpeg,
gif, webp or svg extension. If supplied, `images` must match the filenames
in visual order. Only referenced files enter the bank.

Review text, IDs and figures before use. The builder checks image signatures
or the SVG root and preserves the bytes, including embedded metadata. It
cannot detect personal details inside permitted content or certify that an
SVG is safe. Use trusted, reviewed assets only.

The command prints question and asset counts and a checksum. It atomically
replaces the destination after validation. Rebuilding with the same code
and inputs produces identical bytes regardless of record order. The version
1 JSON contains fingerprint-sorted `questions`, base64 `assets` keyed by
content digest and extension, and a checksum over the canonical payload
including `version`. Use `satprep.corpus.clean_bank.read_bank(path)` before
provisioning. It recomputes the bank and rejects damaged or inconsistent
content. Rebuild from the permitted inputs if tagging rules change.
