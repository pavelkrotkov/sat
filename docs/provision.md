# Prepare practice for one learner

[Build a clean bank](clean-bank.md) and [create a profile](profiles.md).
Use the full ID from `satprep profile list`.

    uv run --extra bank python -m satprep.provision init "$id" data/clean-bank.json

Initialization accepts an empty profile or one with imported history.
It requires at least one usable fresh training question. Check the printed
counts by domain before practice. They exclude inactive questions, missing
figures, previous attempts and previously benchmarked items.
The protected column is reserved for benchmarks.

After rebuilding the bank, update the same learner in place.

    uv run --extra bank python -m satprep.provision refresh "$id" data/clean-bank.json

Refresh is additive. It preserves prior answers, exposure and retired items.
Omitting a question from the bank does not retire it. Run separately for each
learner. Rebuild a damaged or empty bank from permitted inputs before retrying.

## Preview the untimed introduction

    uv run satprep profile introduction "$id" --seed first

This checks the learner's own inventory without starting a session. Each of
the four Reading and Writing domains needs six unseen training questions.
The preview prefers three easy and three medium questions in each domain.
Other difficulties, including unlabeled questions, can fill remaining places
without changing their labels. The same seed repeats the order while the
inventory stays the same. If a domain is short, add items for that domain
and refresh the bank. Ordinary practice can continue with available items.
