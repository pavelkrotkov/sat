# Build a private practice bank offline

Use only permitted, learner-independent bank material. Never start from a
learner database, corpus archive, Bluebook history or student export. Keep
all inputs and outputs outside Git. From the project environment, with the
private input and destination directories already present, run

```sh
uv run --extra bank python -m satprep.corpus.clean_bank imports/bank.json data/clean-bank.json
```

The `bank` extra installs Pillow for building and reading banks with raster
figures. Install dependencies before going offline. The default application
can run without Pillow.

The input is a nonempty JSON array of normalized bank records, as produced
by the Question Bank normalizer. Each record requires

- `domain` and `skill` from the same entry in `satprep.config.OFFICIAL_SKILLS`
- a nonempty `stem` and two to eight `choices` in letter order, starting at A
- `correct`, the uppercase letter of the answer key

Choices may be plain strings or objects with `letter`, `text` and an optional
boolean `is_correct` consistent with the key. String prefixes such as `A.` and
`(B)` must appear in order and are stripped as in the bank importer.
Use structured choices for multiline answers with labels.
Optional record fields are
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

Use trusted, reviewed figures. The builder decodes single-frame raster
images, applies EXIF orientation and saves the pixels as metadata-free RGBA
PNGs. It rejects animated images. It accepts a limited UTF-8 SVG subset for
static shapes, text, gradients and single-level clipping. Use presentation attributes
and local `url(#id)` references only. The builder rewrites identifiers and
rejects missing or unused IDs, declarations, comments, metadata, scripts,
styles, links and unsupported markup. Review permitted text, IDs, labels
and pixel content for personal details before building.

The command prints question and asset counts and a checksum. It atomically
replaces the destination after validation. Rebuilding with the same code, dependencies
and inputs produces identical bytes regardless of record order. The version
1 JSON contains fingerprint-sorted `questions`, base64 `assets` keyed by
content digest and extension, and a checksum over the canonical payload
including `version`. Use `satprep.corpus.clean_bank.read_bank(path)` before
provisioning. It recomputes the bank and rejects damaged or inconsistent
content. Rebuild from the permitted inputs if tagging rules change.
