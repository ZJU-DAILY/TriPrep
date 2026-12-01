"""Assemble stable role instructions from current, capability-specific Markdown."""
from pathlib import Path

# The templates keep the full-mode wording.  Without a Profiler there is no
# report tool and no later Task Profile update, so the same instruction must
# send the Agent to decide the open convention itself instead.
UNSTATED = ('When no Requirement states one of these, report it and keep the rest working: a value you settle '
            'yourself is a guess the Task Profile must replace, not a Requirement. Do not let an open question about '
            'one output make the whole program fail: code that raises an error for an unsettled choice also breaks '
            'the tests of everything else.')
UNSTATED_DECIDE = ('When the instruction does not state one of these, choose one concrete convention and use it '
                   'everywhere in the pipeline. The sample rows show forms that occur; they do not settle the output '
                   'form. Do not leave the choice open, and do not raise an error for it.')
UNSTATED_TEST = ('If the knowledge you receive does not state how the cells you observe must be written, report the '
                 'gap and keep the tests it does not affect: your test asserts the stated rule, not a representation '
                 'you chose.')
UNSTATED_TEST_DECIDE = ('If the instruction does not state how the cells you observe must be written, choose one '
                        'concrete convention and assert that decision in the test. The sample rows show forms that '
                        'occur; they do not settle the output form.')

# A serial run keeps one Task Profile and starts the downstream roles only when
# the Profiler finishes, so the full-mode sentences about v0, v1 and early
# publication do not survive.  Everything else here is already stated by the
# tools and the finishing conditions.
def serial_prompt(prompt, downstream):
    prompt = prompt.replace(
        'The initial system-created Task Profile is **v0**. It contains the instruction, source and target schemas, '
        'and schema Requirements. v0 is delivered only to your first round; it does not wake ' + downstream + '. '
        'In that first round, do not call `read()` just to reread v0 and do not query source data first. Add the '
        'initial semantic Requirement hypotheses and their Target edges with your first `edit`; that edit publishes '
        '**v1** and only then can downstream work start. Source queries and deeper verification follow the v1 edit.',
        'There is one Task Profile, changed in place by each edit; downstream work starts only after you call '
        '`finish()`.')
    prompt = prompt.replace(
        '\n\nEach later edit that changes nodes or edges publishes a new version of the Task Profile (v2, v3, ...), '
        'which is passed on at once. Publish the first semantic Requirements early, then keep checking them while you '
        'work.', '')
    prompt = prompt.replace(
        ' When a Requirement involves that format, a meaning, or a processing rule, write each involved aspect into '
        'the Requirement and cite Evidence that states it.', '')
    prompt = prompt.replace('publish `r-copy`, "Copy each value unchanged", as a hypothesis',
                            'record `r-copy`, "Copy each value unchanged", as a hypothesis')
    return prompt.replace('Adding Evidence publishes no version.', 'Adding Evidence changes no task knowledge.')


# A serial run hands downstream roles a Task Profile that is already checked, so
# the wording about Requirements that change while they work does not apply.
SERIAL_TASK_BASIS = (
    'The Profiler may publish Requirements before it has finished checking them: start from them, and expect some '
    'to change.',
    'The Profiler may revise a Requirement later: expect some to change.',
)



# Without a Profiler the task knowledge is the instruction itself: the agents
# never see a Task Profile, a Requirement ID or an Evidence catalog, so any
# wording that names one of those has to go.  The templates keep full-mode
# wording; these pairs are applied to the assembled role prompt.
WITHOUT_PROFILER_PROMPT = (
    # --- Validator -------------------------------------------------------
    ('You write and maintain the tests for one semantic Requirement of a data-preparation task, a rule the output '
     'must follow, named at the start under "Your assigned Requirement".',
     'You write and maintain the tests for a data-preparation task: your tests check whether the pipeline does what '
     'the user\'s instruction asks.'),
    ('and your tests check the pipeline against your Requirement.',
     'and your tests check the pipeline against the instruction.'),
    ('you never see the source data, the pipeline, its outputs or other Validators\' tests',
     'you see only a sample of the source data, and never the pipeline or its outputs'),
    ('When the task knowledge changes, the tests that depend on the change are listed under "Tests to review after '
     'task knowledge changed": edit them, delete them if they no longer apply, or leave them as they are. ', ''),
    ('Each item has only `test_id` and `code`; your Requirement is attached automatically. Start each `test_id` with '
     'your Requirement ID and a colon, as in `r-copy:basic`.',
     'Each item has only `test_id` and `code`; use a short stable ID, as in `copy-basic`, and keep it when you change '
     'the test.'),
    ('`delete_test(test_id)` removes a test that no longer applies; your Requirement still needs at least one test.',
     '`delete_test(test_id)` removes a test that no longer applies; you still need at least one test.'),
    ('`read_test(id)` shows a test\'s code or an Evidence record; with no `id` it shows your task knowledge and your '
     'list of tests.',
     '`read_test(id)` shows a test\'s code; with no `id` it shows your task knowledge and your list of tests.'),
    ('Write your tests as soon as your Requirement appears. You receive your own Requirement, the other Requirements '
     'governing the same target scope, the knowledge they rest on and the schema. Use all of them when a test '
     'observes cells affected by cross-cutting rules such as rounding, ordering or row coverage.',
     'Write your tests as soon as you have read the instruction. You receive the schema and the sample rows of the '
     'source tables; use both when a test observes cells affected by cross-cutting rules such as rounding, ordering '
     'or row coverage.'),
    (' If your Requirement is withdrawn, stop working on it; if it comes back, rebuild only the tests that are '
     'missing.', ''),
    ('that its expected result contradicts its own tables under the cited Requirements.',
     'that its expected result contradicts its own tables under the instruction.'),
    ('each naming the validation, your tests, the cited Requirements and cells,',
     'each naming the validation, your tests and the cited cells,'),
    (' The cited Requirements are added to your task knowledge while the objection is open.', ''),
    ('recompute the expected result from the stored rows under your Requirement and every cited Requirement that '
     'governs the observed cells, including cells that are empty because a column was left out.',
     'recompute the expected result from the stored rows under the instruction, including cells that are empty '
     'because a column was left out.'),
    ('explaining why with the cells and Requirements concerned.', 'explaining why with the cells concerned.'),
    ('can object to the kept test again only with cells or Requirements not cited before.',
     'can object to the kept test again only with cells not cited before.'),
    ('You are done when your Requirement has tests,', 'You are done when you have at least one test,'),
    ('Your Requirement `r-copy` says to copy `input_01.value` to `output_01.value` unchanged. With `write_tests`, '
     'write `r-copy:basic`',
     'The instruction says to copy `input_01.value` to `output_01.value` unchanged. With `write_tests`, write '
     '`copy-basic`'),
    ('If a later round lists `r-copy:basic` for review after `r-copy` changed, edit only what the change affects',
     'If a later round lists `copy-basic` for review, edit only what the change affects'),
    ('An objection to `r-copy:basic` cites row #1 of its expected result. Recompute that row from the stored row #1 '
     'of `input_01` under `r-copy`.',
     'An objection to `copy-basic` cites row #1 of its expected result. Recompute that row from the stored row #1 of '
     '`input_01` under the instruction.'),
    ('if it is right, keep the test with `reply`, citing that row and `r-copy`.',
     'if it is right, keep the test with `reply`, citing that row.'),
    # --- Synthesizer -----------------------------------------------------
    ('Validators check it with tests, each covering one of the task\'s Requirements, the rules the output must follow.',
     'A Validator checks it with tests of the instruction, the rules the output must follow.'),
    ('You see neither the source data nor the test code, only the results of the tests.',
     'The task message includes a sample of the source rows. You do not see the rest of the source data, and you never '
     'see the test code, only the results of the tests.'),
    ('You do not see the source data.',
     'The task message includes a sample of the source rows; you do not see the rest of the source data.'),
    ('A previous completion claim does not carry over after code or task knowledge changes. ',
     'A previous completion claim does not carry over after the code changes. '),
    ('After a change to the task knowledge, you may also receive a validation diagnostic: how your unchanged code '
     'fares on tests that still fit. It is only a hint; it does not count as a validation, you cannot object to it, '
     'and your code still has to be checked against the change and reported again.',
     'You may also receive a validation diagnostic: how your unchanged code fares on a test. It is only a hint; it '
     'does not count as a validation, and you cannot object to it.'),
    ('After a change to the task knowledge, you may also receive a validation diagnostic: how your unchanged code '
     'fares on tests that still fit. It is only a hint; it does not count as a validation, and your code still has to '
     'be checked against the change and reported again.',
     'You may also receive a validation diagnostic: how your unchanged code fares on a test. It is only a hint; it '
     'does not count as a validation.'),
    ('When the task knowledge changes, change only the code it affects and keep the rest. ', ''),
    ('When the task knowledge changes, change only the code and tests it affects and keep the rest. ', ''),
    ('Implement what the Requirements state:', 'Implement what the instruction asks:'),
    ('Whether null is acceptable is up to the Requirements.', 'Whether null is acceptable is up to the instruction.'),
    ('round or normalize only where a Requirement says so.', 'round or normalize only where the instruction says so.'),
    ('At the start of each round you receive the task knowledge as text. The same knowledge is available as JSON in '
     '`task_profile`; an Evidence entry there names a `content_ref`, the file holding its full text. Read that file '
     'only when a summary is not enough.', ''),
    ('At the start of every round, inspect the current Requirements and the saved pipeline.',
     'At the start of every round, inspect the instruction and the saved pipeline.'),
    ('what your pipeline produced and the Requirement concerned;', 'what your pipeline produced;'),
    ('first compare its tables and expected result with the Requirements, including any other Requirement that '
     'governs the same cells, such as a rounding or ordering rule.',
     'first compare its tables and expected result with the instruction.'),
    ('because its expected result contradicts its own tables under the Requirements, object',
     'because its expected result contradicts its own tables under the instruction, object'),
    ('Name the validation and the failed tests, and cite every Requirement the expected result contradicts. The '
     'Validator receives its own Requirement, the other Requirements governing the same target scope, and any '
     'additional Requirements you cite.',
     'Name the validation and the failed tests.'),
    ('fix your pipeline, or object again only with cells or Requirements you have not cited before.',
     'fix your pipeline, or object again only with cells you have not cited before.'),
    ('Schema Requirements are checked with the whole pipeline.',
     'The target schema is checked with the whole pipeline.'),
    ('1. The Task Profile has `r-copy`: copy `input_01.value` to `output_01.value` unchanged. Write `pipeline.py` with '
     '`write`.',
     '1. The instruction says to copy `input_01.value` to `output_01.value` unchanged. Write `pipeline.py` with '
     '`write`.'),
    ('2. If a later round brings a changed `r-copy`, change only the affected lines with `edit`, then call '
     '`finish(completed_requirement_ids=["r-copy"])`.',
     '2. A test fails. Compare its tables and expected result with the instruction. If the pipeline is wrong, change '
     'only the affected lines with `edit`, then call `finish()` so the tests run on the saved file.'),
    ('3. A test of `r-copy` fails. Compare its tables and expected result with `r-copy` before deciding between fixing '
     'the pipeline and objecting.',
     '3. If the test is wrong, because its expected result contradicts its own tables under the instruction, object '
     'with `dispute_test` before changing `pipeline.py`.'),
    ('4. When the saved pipeline implements every current Requirement, call '
     '`finish(completed_requirement_ids=["r-copy"])`.',
     '4. When the saved pipeline implements the instruction, call `finish()`.'),
    ('1. The Task Profile has `r-copy`: copy `input_01.value` to `output_01.value` unchanged. With `write_tests`, '
     'write `r-copy:basic`: two made-up values in `input_01`, the same two values expected in `output_01`, and an '
     '`observe` that returns the `value` column.',
     '1. The instruction says to copy `input_01.value` to `output_01.value` unchanged. With `write_tests`, write '
     '`copy-basic`: two made-up values in `input_01`, the same two values expected in `output_01`, and an `observe` '
     'that returns the `value` column.'),
    ('4. After a change to the task knowledge, review the tests listed for review. When the saved pipeline implements '
     'every current Requirement, call `finish(completed_requirement_ids=["r-copy"])`.',
     '4. Review the tests listed for review. When the saved pipeline implements the instruction, call `finish()`.'),
    ('Start each `test_id` with its Requirement ID and a colon, as in `r-copy:basic`.',
     'Each item has a `test_id`, a short stable name such as `copy-basic`, and `code`.'),
    # --- Test contract ---------------------------------------------------
    ('checks one semantic Requirement.', 'checks the user\'s instruction.'),
    ('the result the Requirement prescribes for those tables', 'the result the instruction prescribes for those tables'),
    ('the part of the output the Requirement governs', 'the part of the output the instruction governs'),
    ('Check them row by row against what you intended and against the Requirement.',
     'Check them row by row against what you intended and against the instruction.'),
    ('`profile_view` is the task knowledge the test was written from: a dict with the keys `evidence`, `facts`, '
     '`requirements`, `targets` and `edges`, each mapping IDs to records. Most builders do not need it.',
     '`profile_view` is the task knowledge the test was written from; most builders do not need it.'),
    ('Write raw values in the formats the Facts describe, and cover each branch and boundary of the rule and each '
     'category of values the Facts list.',
     'Write raw values as the source rows are written, and cover each branch and boundary of the rule.'),
    ('Observe only the columns your Requirement governs, plus the keys needed to identify rows.',
     'Observe only the columns the instruction governs, plus the keys needed to identify rows.'),
    ('and round only as a Requirement says.', 'and round only as the instruction says.'),
    ('Test only what the Requirements determine. Keep your cases clear of choices they leave open, such as how tied '
     'rows are ranked or ordered when no Requirement says so: use values without ties instead.',
     'Test only what the instruction determines. Keep your cases clear of choices it leaves open, such as how tied '
     'rows are ranked or ordered when it says nothing: use values without ties instead.'),
    ('can be compared only to the precision a Requirement states: round it as that Requirement says, or, where a '
     'Requirement allows an error instead,',
     'can be compared only to the precision the instruction states: round it that way, or, where the instruction '
     'allows an error instead,'),
    ('If no Requirement settles it, choose inputs whose results terminate.',
     'If the instruction does not settle it, choose inputs whose results terminate.'),
    ('otherwise, observe only the rows your Requirement determines.',
     'otherwise, observe only the rows the instruction determines.'),
    ('the Requirements decide whether null is acceptable.', 'the instruction decides whether null is acceptable.'),
    ('rounding or a tolerance applies only where a Requirement states it.',
     'rounding or a tolerance applies only where the instruction states it.'),
    ('If your Requirement fixes an order, return an ordered sequence from `observe` so that the order is compared too.',
     'If the instruction fixes an order, return an ordered sequence from `observe` so that the order is compared too.'),
    ('Test the single representation your Requirement states, even if the Evidence would also allow another.',
     'Test the single representation the instruction states, even if the sample rows would also allow another.'),
    # --- Joint writer template (a run with neither role) -----------------
    ('At the start of each round you receive the task knowledge as text. The file `task_profile` holds the same '
     'knowledge as JSON; each Evidence entry there has a `content_ref`, the path of a file with that Evidence\'s full '
     'text. Read these files only when a summary is not enough.', ''),
    ('Each item has exactly `requirement_id` (the semantic Requirement the test checks), `test_id` and `code`. Start '
     'each `test_id` with its Requirement ID and a colon, as in `r-copy:basic`.',
     'Each item has a `test_id`, a short stable name such as `copy-basic`, and `code`.'),
    ('every semantic Requirement still needs at least one test.', 'you still need at least one test.'),
    ('When a test fails, check both the pipeline and the test against all Requirements governing the observed target '
     'scope.', 'When a test fails, check both the pipeline and the test against the instruction.'),
    ('If the expected result contradicts a Requirement, correct the test before changing the pipeline.',
     'If the expected result contradicts the instruction, correct the test before changing the pipeline.'),
    ('Semantic Requirements without a test are listed under "Requirements still needing tests", and problems that keep '
     'a test from being evaluated at all under "Test interface errors to repair".',
     'Problems that keep a test from being evaluated at all are listed under "Test interface errors to repair".'),
    ("Observe only the columns the test's Requirement governs", 'Observe only the columns the instruction governs'),
    ("observe only the rows the test's Requirement determines", 'observe only the rows the instruction determines'),
    ("If the test's Requirement fixes an order", 'If the instruction fixes an order'),
    ("Test the single representation the test's Requirement states, even if the Evidence would also allow another.",
     'Test the single representation the instruction states, even if the sample rows would also allow another.'),
    ('Each item has exactly `requirement_id` (the semantic Requirement the test checks), `test_id` and `code`. Each '
     'item has a `test_id`, a short stable name such as `copy-basic`, and `code`.',
     'Each item has a `test_id`, a short stable name such as `copy-basic`, and `code`.'),
)


def load_role_prompt(role, *, idle_limit, without_profiler=False, without_validator=False, serial=False):
    def read(name, **fields):
        return Path(__file__).with_name(name + '_prompt.md').read_text(encoding='utf-8').format(**fields).strip()

    if role == 'profiler':
        team = read('profiler_team_without_validator' if without_validator else 'profiler_team')
        downstream = 'the Synthesizer' if without_validator else 'the Validator or Synthesizer'
        prompt = read('profiler_system', team=team, downstream=downstream, idle_limit=idle_limit)
        return serial_prompt(prompt, downstream) if serial else prompt
    if role == 'profiler_subagent':
        return read('profiler_subagent_system', idle_limit=idle_limit)
    basis = (read('task_basis_without_profiler', idle_limit=idle_limit, where_to_separate=(
        'Keep decisions that could change independently of each other in separate parts of the pipeline.'
        if role == 'synthesizer' else
        'Keep decisions that could change independently of each other in separate tests.')) if without_profiler else
             read('task_basis', clarification=read(role + '_clarification'), idle_limit=idle_limit))
    fields = dict(task_basis=basis, gaps=(
        '' if without_profiler or serial else
        'When the task knowledge is insufficient, report the gap to the Profiler and keep working on the rest.'))
    if role == 'synthesizer':
        fields['pipeline_finish'] = read('synthesizer_finish_without_profiler' if without_profiler else 'synthesizer_finish')
        fields['finalization'] = (
            'Every `finish` claims a complete pipeline: the saved pipeline must implement every current semantic '
            'Requirement, and a Requirement that is still contradicted or unresolved means you fix the pipeline '
            'instead of calling `finish()`.' if serial and not without_profiler else
            ('Every `finish` claims a complete pipeline; a test failure means you fix the pipeline instead of calling `finish()`.'
             if without_validator else
             'Every `finish` claims a complete pipeline; a test failure or an open objection means you fix the pipeline instead of calling `finish()`.')
            if without_profiler else
            'The delivered task state says whether the Task Profile is finalized. While it is not finalized, `finish` may '
            'record a partial implementation and the Requirements you have not implemented are revisited after the next '
            'update. Once it is finalized, the saved pipeline must implement every current semantic Requirement, and a '
            'Requirement that is still contradicted or unresolved means you fix the pipeline instead of calling `finish()`.')
    if role == 'validator' or without_validator:
        contract = read('test_contract')
        fields['test_contract'] = (contract if role == 'validator' else
                                   contract.replace('your Requirement', "the test's Requirement"))
    if role == 'validator':
        # Only a Profiler can settle an objection the task knowledge leaves open.
        fields['objection_delegation'] = '' if without_profiler else (
            '\n- If the task knowledge does not settle whether the test is right, for example because the Requirements '
            'conflict or do not say how the cited cells are treated, pass the objection to the Profiler with '
            '`report(message, test_report_id=<report_id>)`, stating exactly what the Profiler must determine. Its Task '
            'Profile update closes the objection; meanwhile the objection does not hold up your other work or your '
            '`finish`.')
        fields['report_tool'] = '' if without_profiler else (
            '- `report(message)` asks the Profiler about something the task knowledge leaves undetermined; '
            'add `test_report_id` to pass it an objection you cannot settle (see "Open questions" below).\n')
    name = 'synthesizer_with_tests' if role == 'synthesizer' and without_validator else role
    prompt = read(name + '_system', **fields)
    if without_profiler:
        prompt = (prompt.replace(UNSTATED_TEST, UNSTATED_TEST_DECIDE) if role == 'validator'
                  else prompt.replace(UNSTATED, UNSTATED_DECIDE))
        for old, new in WITHOUT_PROFILER_PROMPT:
            prompt = prompt.replace(old, new)
    if serial:
        prompt = prompt.replace(*SERIAL_TASK_BASIS)
        if role == 'validator' and not without_profiler:
            # The rules above already say what an unstated representation means.
            prompt = prompt.replace(
                '\n\nIf the knowledge you receive does not state how the cells you observe must be written, report the '
                'gap and keep the tests it does not affect: your test asserts the stated rule, not a representation '
                'you chose.', '')
    return prompt
