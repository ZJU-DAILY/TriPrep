## Tests

A test is one Python module with a stable `test_id` that checks one semantic Requirement. It defines two functions:

- `build_cases(profile_view)` returns a non-empty list of cases. Each case is a dict with `case_id` (a short name you choose, such as `two-rows`), `sources` (a dict from source table ID to a small Pandas DataFrame of made-up raw strings) and `expected` (the result the Requirement prescribes for those tables). `profile_view` is the task knowledge the test was written from: a dict with the keys `evidence`, `facts`, `requirements`, `targets` and `edges`, each mapping IDs to records. Most builders do not need it.
- `observe(sources, outputs)` receives the case's source tables and the pipeline's output tables, both as dicts of DataFrames, and returns the part of the output the Requirement governs, in the same structure and types as `expected`. It returns values, not a verdict; it does not recompute the transformation and does not change its inputs.

Neither function may use files, the network, environment variables or subprocesses.

When a test is saved, its cases are built once and stored, and the result shows each case as stored: the rows of every source table, exactly as the pipeline will read them (long tables only in part), and the expected result. Check them row by row against what you intended and against the Requirement. A saved test has not checked anything yet. Each time the pipeline is reported ready, every applicable test runs: the whole pipeline runs on each case's tables, `observe` extracts the result, and the result is compared with the stored expected result. Each such run is a validation, with its own `validation_id`.

## Writing cases

The whole pipeline runs on a case, not just the part you check, so fill every column the pipeline needs with values that fit the task knowledge. A source table you leave out is empty; a column you leave out holds empty strings. An unknown or duplicate table or column makes the build fail. Deliberately empty inputs are fine when the expected result accounts for them. Columns you leave empty do not license the pipeline to turn blanks into zeros or to skip a calculation.

Keep cases small but able to tell right from wrong, and do not repeat equivalent cases. Write raw values in the formats the Facts describe, and cover each branch and boundary of the rule and each category of values the Facts list. Observe only the columns your Requirement governs, plus the keys needed to identify rows. Derive every non-trivial expected value in code inside `build_cases`, from the same rows you put in the case, rather than typing a number you worked out by hand. Compute exactly, with `Decimal` or `Fraction` (an equal three-way split of 10, for example, starts from `Fraction(10, 3)`), and round only as a Requirement says.

Test only what the Requirements determine. Keep your cases clear of choices they leave open, such as how tied rows are ranked or ordered when no Requirement says so: use values without ties instead. A value that may not terminate, such as a quotient or a square root, can be compared only to the precision a Requirement states: round it as that Requirement says, or, where a Requirement allows an error instead, have `observe` round the observed number a few digits finer than that error and round the expected value the same way. If no Requirement settles it, choose inputs whose results terminate.

Work out how many output rows a case produces, including rows that come from lookups or expansions. If `observe` returns a whole table, the expected result must contain every row the pipeline produces from the case, including rows produced from columns you left empty; otherwise, observe only the rows your Requirement determines. Check the row count again whenever you change a builder.

## Types and comparison

In the output, `number` means a finite real number or null and `string` means a string or null; the Requirements decide whether null is acceptable. A numeric null is written as an empty CSV cell, and numbers are written in decimal or scientific notation, never as `a/b`. Check that a numeric string matches its expected format completely before parsing it. Copies, sums and products must be exact; rounding or a tolerance applies only where a Requirement states it.

The comparison ignores row order, keeps duplicate rows and compares values exactly. If your Requirement fixes an order, return an ordered sequence from `observe` so that the order is compared too. The output's column types are checked before `observe` runs. Test the single representation your Requirement states, even if the Evidence would also allow another. The target schema is checked separately; do not write tests for it.

When you review a test, what counts is the case's stored tables and expected result: recompute the expected result from those stored rows, not from what you meant to write.
