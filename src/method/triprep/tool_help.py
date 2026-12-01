"""Executable, case-independent examples for the model-facing tool contracts."""
from copy import deepcopy
import json
import re
SOURCE = 'input_01'
TARGET = 'output_01'
RULE = 'r-copy'
PIPELINE = "def transform(sources):\n    return {'output_01': sources['input_01'][['value']].copy()}\n"
TEST = ("import pandas as pd\n\ndef build_cases(profile_view):\n    return [{'case_id': 'two-rows', "
        "'sources': {'input_01': pd.DataFrame({'value': ['a', 'b']})}, 'expected': pd.DataFrame({'value': ['a', 'b']})}]\n\n"
        "def observe(sources, outputs):\n    return outputs['output_01'][['value']].copy()\n")
ROUND_END = 'Call on its own, with no arguments, to end your round; it has no visible result.'
# Only a Profiler can settle an objection the Validator passes on.
VALIDATOR_FINISH = (ROUND_END + ' If anything arrived meanwhile, your next round starts with it. Otherwise it confirms that your '
                    'unchanged tests still apply to the current task knowledge, keeps the saved version of a test with '
                    'conflicting versions, and you rest until something relevant arrives. It is not accepted while your '
                    'Requirement has no test, an objection to your tests is still open, or a test\'s `observe` returns a '
                    'structure different from its expected result; your next round then lists what is open.')
FINISHED = 'a finished query or answer'
# The Evidence that can establish a Fact and a Requirement.
ORIGINS = ('the instruction, a source schema, a successful query result or a user answer',
           'the instruction, a user answer or the target schema')


def _profiler_finish(arrivals):
    return ('Call on its own, with no arguments, when nothing useful can be done until something arrives; it has no visible '
            'result. ' + arrivals + ' arrive at the start of your next turn without it. When nothing is outstanding, `finish()` '
            'means you are finished; if something is still open, your next turn lists it.', [dict()])


def _profile_read(finished):
    return ('Read the Task Profile. With no `id` you get the whole Task Profile. An `id` selects one Fact, Requirement, Target, '
            'edge or Evidence record, or ' + finished + '. `id="coverage"` shows each source column\'s row count with '
            'the counts reported by its format Facts and the counts they explain; `id="conflicts"` shows the items that have '
            'conflicting versions. Long content comes in pages: pass the returned `next_offset` as `offset`. A query\'s '
            'result is readable once its own call has returned. Reading never adds Evidence.',
            [dict(), dict(id='query-1', offset=0), dict(id='coverage'), dict(id='conflicts')])


def _profile_edit(finished, origins):
    fact_origins, requirement_origins = origins
    return ('Apply a list of operations to the Task Profile, all of them or none; an error says what to fix. Each operation '
            'has `op`, `kind` and `id`.\n\n'
            '- Evidence: `add` with no fields besides `op`, `kind` and the `id` of ' + finished + '. Add it before '
            'you use it as a parent or an edge endpoint, which may be earlier in the same list.\n'
            '- Facts and Requirements: `add` needs `subject`, `text` and `parents`; `status` defaults to `hypothesis`. Set '
            '`established` only when the cited Evidence states every aspect the node involves among format, meaning and a '
            'processing rule; write each involved aspect, and leave an aspect out only when the node does not involve it. An '
            'established Fact needs ' + fact_origins + ' among its parents. An established Requirement needs '
            + requirement_origins + ' among its parents, since Facts alone cannot establish it, and every Fact among its '
            'parents must be established first. A format '
            'Fact also needs `type="format"`, `table`, `columns` and `count`, where `count` is the number of cells in the category '
            'in each listed column. `update` changes the fields you supply; `parents` replaces all parents. A Requirement\'s parents '
            'are Evidence or Facts, never other Requirements.\n'
            '- Edges: `add` needs `source`, `target`, `relation` and `text`.\n'
            '- `delete` needs only `op`, `kind` and `id`, and also removes the node\'s edges.\n\n'
            'An edit that changes nodes or edges publishes a new version and returns its number with the changed IDs. '
            '`report_ids` names the open task reports this edit settles: only those are resolved, their senders receive the '
            'changed IDs, and reports you do not name stay open. Adding '
            'only Evidence returns `added_evidence_ids` and publishes nothing. If another version of an item was recorded '
            'meanwhile, the result lists `conflicts` with `retained` and `incoming`; changes without a conflict are saved. '
            'Resolve the conflicts with explicit edits.',
            [dict(changes=[dict(op='add', kind='evidence', id='query-1'),
                           dict(op='add', kind='evidence', id='query-2'),
                           dict(op='add', kind='facts', id='f-digits', subject='Digit strings in input_01.value',
                                text='8 cells of input_01.value are strings of decimal digits.', status='established',
                                parents=['query-1'], type='format', table=SOURCE, columns=['value'], count=8),
                           dict(op='add', kind='facts', id='f-blank-notes', subject='Empty notes',
                                text='All 10 cells of input_01.note_a and of input_01.note_b are empty strings.', status='established',
                                parents=['query-2'], type='format', table=SOURCE, columns=['note_a', 'note_b'], count=10)]),
             dict(changes=[dict(op='add', kind='requirements', id=RULE, subject='Copy values',
                                text=f'Copy each {SOURCE}.value to {TARGET}.value unchanged.', parents=['instruction-1']),
                           dict(op='add', kind='edges', id='e-copy-value', source=RULE, target=TARGET + '.value',
                                relation='directed', text=f'{RULE} defines {TARGET}.value.')]),
             dict(changes=[dict(op='update', kind='requirements', id=RULE, parents=['instruction-1', 'f-digits'])]),
             dict(changes=[dict(op='delete', kind='facts', id='f-digits')])])


GUIDES = {
    'report': ('Ask the Profiler about something the task knowledge leaves undetermined. Write the complete question in `message`, '
               'naming the Requirements, Facts or columns concerned. Returns a `report_id`. Keep working on whatever does not depend on '
               'the answer; a Task Profile update arrives in a later round and resolves the report. If the updated profile still leaves '
               'the question open, file a new report. Never include code, test results or outputs.',
               [dict(message=f'{RULE} does not say whether rows of {SOURCE} with an empty value appear in {TARGET}. Should they be kept or dropped?')]),
    'validator_reply': ('Keep the tests of an open objection unchanged, and say why. Use it when you have recomputed the cited '
                        'expected result from the test\'s own stored tables under the Requirements and found the test right. In '
                        '`message`, cite the input and expected cells and the Requirements concerned. The Synthesizer receives your '
                        'explanation, the failure stays on its list, and it can object to the kept test again only with cells or '
                        'Requirements not cited before. If the test is wrong, correct it with `edit_test` or `write_tests` instead: '
                        'installing the corrected test closes the objection. A test whose `observe` returns a structure different '
                        'from its expected result cannot be kept; fix it first. Returns `delivered=true` and `kept_tests=true`. A '
                        'reply to an objection that is already closed only delivers the message and returns `kept_tests=false`.',
                        [dict(report_id='report-1', message=f'Row #1 of {SOURCE} holds 7, and {RULE} copies each value '
                                                            'unchanged, so row #1 of the expected result also holds 7.')]),
    'validator_report': ('Ask the Profiler about something your task knowledge leaves undetermined. Write the complete question in '
                         '`message`, naming the Requirements, Facts or columns concerned; never include test code. Returns a '
                         '`report_id`. A Task Profile update arrives in a later round and resolves the report; if the updated task '
                         'knowledge still leaves the question open, file a new report. When you cannot tell whether a test under '
                         'objection is right, because the Requirements conflict or do not say how the cited cells are treated, also '
                         'set `test_report_id` to the objection\'s `report_id` and state exactly what the Profiler must determine. The '
                         'Profiler\'s update then closes that objection and the equivalent objections listed with it; meanwhile they '
                         'do not hold up your other work or your `finish`.',
                         [dict(message=f'{RULE} does not say whether surrounding spaces in {SOURCE}.value are kept. Should '
                                       f'{TARGET}.value keep them or remove them?', test_report_id='report-1'),
                          dict(message=f'{RULE} does not say whether rows of {SOURCE} with an empty value appear in {TARGET}. '
                                       'Should they be kept or dropped?')]),
    'synthesizer_finish': ('End your round. List in `completed_requirement_ids` the current semantic Requirements that the saved '
                           '`pipeline.py` implements; the tests of those Requirements then run on it. While "Task Profile finalized" '
                           'is not shown as yes, the Profiler may still add or change Requirements, and the list may leave some out; '
                           'once it is shown as yes, the list must name every current semantic Requirement. Schema Requirement IDs '
                           'may be included or left out; an unknown ID rejects the call. While a report of yours is still open, you '
                           'may call it even before `pipeline.py` exists, to wait for the Profiler\'s update. A list covers only the '
                           'code and Requirements it was given for: after either changes, check the Requirements again and list them '
                           'again.',
                           [dict(completed_requirement_ids=[RULE])]),
    'joint_finish': ('End your round. List in `completed_requirement_ids` the current semantic Requirements that the saved '
                     '`pipeline.py` implements; your tests of those Requirements then run on it. While "Task Profile finalized" is '
                     'not shown as yes, the Profiler may still add or change Requirements, and the list may leave some out; once it '
                     'is shown as yes, the list must name every current semantic Requirement. Schema Requirement IDs may be '
                     'included or left out; an unknown ID rejects the call. While a report of yours is still open, you may call it '
                     'even before `pipeline.py` exists, to wait for the Profiler\'s update. The call also confirms that the tests you '
                     'left unchanged still apply to the current task knowledge.',
                     [dict(completed_requirement_ids=[RULE])]),
    'validator_finish': (VALIDATOR_FINISH + ' An objection you passed to the Profiler does not hold it back, and while a report '
                         'of yours is open, neither does a missing test.', [dict()]),
    'profiler_finish': _profiler_finish("Subagent reports and the others' reports"),
    'dispute_test': ('Object to a failed test whose expected result contradicts its own tables under the Requirements. Call it before you '
                     'change `pipeline.py`: once the file changes, the failure no longer applies. Give the `validation_id`, the failed '
                     '`test_ids` and, in `requirement_ids`, every Requirement the expected result contradicts, including other '
                     'Requirements that govern the same cells: the Validator sees its own Requirement, the other Requirements '
                     'governing the same target scope, and the ones you cite. In '
                     '`focus`, list the cells that are wrong, by the `#` row positions shown in the failure, counted from 0: cells of '
                     'the test\'s own tables (`part="input"` with `table_id`) or of its expected '
                     'result (`part="expected"`); use `[]` if no particular cell is concerned. The system attaches the cited values; never '
                     'cite your own output or code. Returns `requested=true` and one `report_id` for the Validator of each cited test. If a newer '
                     'validation replaced the failure while you were working, it returns `superseded=true` and `requested=false`, and '
                     'nothing is filed. Objecting again to a kept test requires cells or Requirements you have not cited before.',
                     [dict(validation_id='validation-1', test_ids=[RULE + ':basic'], requirement_ids=[RULE], focus=[]),
                      dict(validation_id='validation-1', test_ids=[RULE + ':basic'], requirement_ids=[RULE],
                           focus=[dict(test_id=RULE + ':basic', part='input', table_id=SOURCE, row=1, column='value'),
                                  dict(test_id=RULE + ':basic', part='expected', row=1, column='value')])]),

    'profile_read': _profile_read(FINISHED),
    'profile_edit': _profile_edit(FINISHED, ORIGINS),
    'query': ('Run one read-only DuckDB `SELECT` or `WITH` statement on the source tables. Quote table and column names with double '
              'quotes; every cell is the original string. The row-position column named in the source metadata is `_row_id` in these '
              'examples. The call returns only after the query has finished, with its `query_id` and result or error. Long results are '
              'read with `read(id=<query_id>, offset=<next_offset>)`. A result becomes Evidence only when you add it with `edit`.',
              [dict(sql='SELECT "value", count(*) AS count FROM "input_01" GROUP BY "value" ORDER BY "value"'),
               dict(sql='SELECT "value", count(*) AS count, list("_row_id" ORDER BY "_row_id") AS positions FROM "input_01" GROUP BY "value"'),
               dict(sql='SELECT l."_row_id" AS source_row, count(r."_row_id") AS matches FROM "input_01" l LEFT JOIN "input_02" r ON l."key" = r."key" GROUP BY l."_row_id"'),
               dict(sql='SELECT CASE WHEN "value" = \'\' THEN \'empty\' WHEN "value" = \' \' THEN \'single space\' '
                        'WHEN regexp_full_match("value", \'[0-9]+\') THEN \'digits\' ELSE \'other\' END AS category, count(*) AS count '
                        'FROM "input_01" GROUP BY category')]),
    'ask_user': ('Ask the user one question with at least two different, complete options; the user may also answer in their own '
                 'words. Each option describes the whole treatment, including edge cases. Use it also when the instruction does not '
                 'say how a target column\'s values are written. The call returns only after the user answer '
                 'arrives, with its `answer_id`; the current tool call stays open while the user answers. If the same question is already '
                 'waiting, the call is rejected so you can continue from the existing question. An answer becomes Evidence only when you '
                 'add it with `edit`.',
                 [dict(question=f'Should rows of {SOURCE} whose value is empty or only spaces appear in {TARGET}?',
                       options=['Keep every such row and copy its value unchanged.',
                                'Drop every such row; copy the other rows unchanged.'])]),
    'spawn_agent': ('Start a Subagent to answer one question about the source data, such as formats and counts, meanings, keys, '
                    'duplicates or how tables relate. Put the question and its scope in `message`. The call returns an `agent_id` '
                    'immediately so the Subagent can work in parallel; its report and the IDs of the Evidence it selected arrive at the '
                    'start of a later turn. Starting a Subagent with exactly the '
                    'same question again returns the first one, with `reused=true`. Only you record Facts and Requirements, so read its '
                    'Evidence before you record them.',
                    [dict(message='Does every orders.customer_id match exactly one customers.id? Count unmatched rows and duplicate '
                                   'keys, and select the query results as Evidence.')]),
    'send_message': ('Send a follow-up question to one of your Subagents by its `agent_id`. Returns `delivered=true`; a Subagent that '
                     'has finished resumes and reports again. A Subagent that failed or was cancelled cannot receive messages; start a '
                     'new one with `spawn_agent`.',
                     [dict(agent_id='sub-1', message='Also count the unmatched rows whose customer_id has surrounding spaces.')]),

    'evidence_edit': ('Select finished queries of yours as Evidence. Each item has only `op="add"`, `kind="evidence"` and the `id` '
                      'of one of your queries. Returns `added_evidence_ids`. Select the queries your answer relies on before you call '
                      '`finish`; only successful queries count.',
                      [dict(changes=[dict(op='add', kind='evidence', id='query-1')])]),
    'assistant_read': ('Read your task view (omit `id`), a record in it by its ID, or one of your finished queries in full by its '
                       '`query_id`. Long content comes in pages: pass the returned `next_offset` as `offset`. Reading does not select '
                       'Evidence.', [dict(), dict(id='query-1', offset=0)]),
    'assistant_query': ('Run one read-only DuckDB `SELECT` or `WITH` statement on the source tables. Quote table and column names with '
                        'double quotes; every cell is the original string. The row-position column named in the source metadata is '
                        '`_row_id` in these examples. The call returns when the query has finished, with its `query_id` and its result '
                        'or error. Include `count(*)` when you count categories. Long results are read with '
                        '`read(id=<query_id>, offset=<next_offset>)`.',
                        [dict(sql='SELECT "value", count(*) AS count FROM "input_01" GROUP BY "value" ORDER BY "value"')]),
    'assistant_finish': ('Send your report to the Profiler and end the assignment. In `message`, give your findings with the counts that '
                         'support them, the IDs of the Evidence you selected, and what remains uncertain. Call it on its own, after your '
                         'queries have finished and you have selected at least one successful query as Evidence. It has no visible result '
                         'when accepted; if something is missing, it is rejected with the reason. A follow-up question from the Profiler '
                         'resumes this conversation.',
                         [dict(message='Evidence query-1: every orders.customer_id matches exactly one customers.id; 0 unmatched rows '
                                       'and 0 duplicate customer keys. The data does not show how unmatched rows should be treated if '
                                       'they occur.')]),

    'validator_read_test': ('Read one of your tests\' code by its `test_id`, or an Evidence record from your task knowledge by its ID. '
                            'With no `id` you get your task knowledge and your list of tests; `id="task_profile"` gives the task '
                            'knowledge alone. Long content comes in pages: pass the returned `next_offset` as `offset`. The code you '
                            'wrote is already in your conversation; read it only if it is missing there or was cut off.',
                            [dict(), dict(id=RULE + ':basic', offset=0), dict(id='instruction-1')]),
    'joint_read_test': ('Read one of your tests\' code by its `test_id`. With no `id` you get the task knowledge and your list of tests. '
                        'Long content comes in pages: pass the returned `next_offset` as `offset`. The code you wrote is already in your '
                        'conversation; read it only if it is missing there or was cut off. Read Evidence files and `task_profile` with '
                        '`read`.', [dict(), dict(id=RULE + ':basic', offset=0)]),
    'validator_write_tests': ('Save one or more tests. Each item has only `test_id` and `code`; your Requirement is attached '
                              'automatically. Start each new `test_id` with your Requirement ID and a colon. The whole call is checked '
                              'first, and nothing is saved if any item is invalid; then each test\'s cases are built separately. For each '
                              'test, the result says whether its cases were built and shows each case as stored: the rows of every source '
                              'table, as the pipeline will read them, and the expected result. To replace a saved test, write it again '
                              'under the same `test_id`.',
                              [dict(tests=[dict(test_id=RULE + ':basic', code=TEST)])]),
    'joint_write_tests': ('Save one or more tests. Each item has `requirement_id` (the semantic Requirement it checks), `test_id` and '
                          '`code`. Start each new `test_id` with its Requirement ID and a colon. Derive every expected result from the '
                          'task knowledge, never from what your pipeline does. The whole call is checked first, and nothing is saved if '
                          'any item is invalid; then each test\'s cases are built separately. For each test, the result says whether its '
                          'cases were built and shows each case as stored: the rows of every source table, as the pipeline will read '
                          'them, and the expected result. To replace a saved test, write it again under the same `test_id`.',
                          [dict(tests=[dict(requirement_id=RULE, test_id=RULE + ':basic', code=TEST)])]),
    'validator_edit_test': ('Replace exact pieces of one of your tests\' code. The edits apply in order, and each `old` must occur '
                            'exactly once when it is applied; if one does not, nothing is saved and the error includes the current code. '
                            'If you change only `observe` and the task knowledge it relies on is unchanged, the stored cases are kept; '
                            'otherwise the cases are built again. For repeated lines or wide changes, write the whole test again with '
                            '`write_tests` under the same `test_id`.',
                            [dict(test_id=RULE + ':basic', edits=[dict(old="outputs['output_01'][['value']].copy()",
                                                                       new="outputs['output_01'].loc[:, ['value']].copy()")])]),
    'validator_delete_test': ('Delete one of your tests that no longer applies. Its Requirement still needs at least one test. If a test '
                              'listed under "Tests with conflicting versions" is already gone from your tests, `delete_test` confirms '
                              'that it stays deleted.', [dict(test_id=RULE + ':basic')]),

    'pipeline_write': ('Save the complete content of `pipeline.py`, creating or replacing the file. Returns `saved=true`; saving runs '
                       'nothing. Saving code that differs from the version reported at your last `finish` withdraws that version, so tests '
                       'run on your pipeline again only after your next `finish(completed_requirement_ids=[...])`; check every current '
                       'Requirement before you call it.', [dict(path='pipeline.py', content=PIPELINE)]),
    'pipeline_edit': ('Replace exact pieces of `pipeline.py`, which must already exist; create it with `write`. The edits apply in order, '
                      'and each `old` must occur exactly once when it is applied; if one does not, nothing is saved and the error '
                      'includes the current `pipeline.py`: copy the text from there, or write the whole file. Returns `saved=true`; '
                      'saving runs nothing. As with `write`, a change withdraws the version reported at your last `finish` until your next '
                      '`finish(completed_requirement_ids=[...])`.',
                      [dict(path='pipeline.py', edits=[dict(old="sources['input_01'][['value']].copy()",
                                                            new="sources['input_01'].loc[:, ['value']].copy()")])]),
    'read': ('Read lines of a file in your workspace: `start_line` counts from 1, and `num_lines` says how many lines to read. Returns '
             'the lines with `next_line` and `total_lines`; continue at `next_line`. The files are `pipeline.py`, once you have written '
             'it; `task_profile`, the task knowledge you received, as JSON; the Evidence files named by its `content_ref` entries; and, '
             'for Facts not linked to any Requirement, the file at each Fact\'s `read_path`. Reading such a Fact file makes your work '
             'depend on that Fact.',
             [dict(path='pipeline.py', start_line=1, num_lines=80), dict(path='task_profile', start_line=1, num_lines=80)]),
}


# A serial run keeps one Task Profile, so an edit publishes no version.
GUIDES['profile_edit_serial'] = (
    GUIDES['profile_edit'][0]
    .replace('publishes a new version and returns its number with the changed IDs',
             'changes the Task Profile at once and returns the changed IDs')
    .replace('and publishes nothing', 'and changes no task knowledge'), GUIDES['profile_edit'][1])


# Without a Profiler the roles have no Requirement, no Evidence catalog and no
# `task_profile` file: no description may mention one of them, and no call may
# ask for an ID the role cannot know.
GUIDES['pipeline_write_without_profiler'] = (
    'Save the complete content of `pipeline.py`, creating or replacing the file. Returns `saved=true`; saving runs '
    'nothing. Saving code that differs from the version reported at your last `finish` withdraws that version, so '
    'tests run on your pipeline again only after your next `finish()`.', GUIDES['pipeline_write'][1])
GUIDES['pipeline_edit_without_profiler'] = (
    GUIDES['pipeline_edit'][0].replace('finish(completed_requirement_ids=[...])', 'finish()'),
    GUIDES['pipeline_edit'][1])
GUIDES['dispute_test_without_profiler'] = (
    'Object to a failed test whose expected result contradicts its own tables under the instruction. Call it before you '
    'change `pipeline.py`: once the file changes, the failure no longer applies. Give the `validation_id` and the failed '
    '`test_ids`. In `focus`, list the cells that are wrong, by the `#` row positions shown in the failure, counted '
    'from 0: cells of the test\'s own tables (`part="input"` with `table_id`) or of its expected result '
    '(`part="expected"`); use `[]` if no particular cell is concerned. The system attaches the cited values; never '
    'cite your own output or code. Returns `requested=true` and one `report_id` for the Validator of each cited test. '
    'If a newer validation replaced the failure while you were working, it returns `superseded=true` and '
    '`requested=false`, and nothing is filed. Objecting again to a kept test requires cells you have not cited before.',
    [dict(validation_id='validation-1', test_ids=['copy-basic'], focus=[]),
     dict(validation_id='validation-1', test_ids=['copy-basic'],
          focus=[dict(test_id='copy-basic', part='input', table_id=SOURCE, row=1, column='value'),
                 dict(test_id='copy-basic', part='expected', row=1, column='value')])])
GUIDES['validator_read_test_without_profiler'] = (
    'Read one of your tests\' code by its `test_id`. With no `id` you get your task knowledge and your list of tests. '
    'Long content comes in pages: pass the returned `next_offset` as `offset`. The code you wrote is already in your '
    'conversation; read it only if it is missing there or was cut off.',
    [dict(), dict(id='copy-basic', offset=0)])
GUIDES['validator_write_tests_without_profiler'] = (
    'Save one or more tests. Each item has only `test_id` and `code`; use a short stable ID and keep it when you change '
    'the test. The whole call is checked first, and nothing is saved if any item is invalid; then each test\'s cases '
    'are built separately. For each test, the result says whether its cases were built and shows each case as stored: '
    'the rows of every source table, as the pipeline will read them, and the expected result. To replace a saved test, '
    'write it again under the same `test_id`.', [dict(tests=[dict(test_id='copy-basic', code=TEST)])])
GUIDES['validator_delete_test_without_profiler'] = (
    'Delete one of your tests that no longer applies. You still need at least one test. If a test listed under "Tests '
    'with conflicting versions" is already gone from your tests, `delete_test` confirms that it stays deleted.',
    [dict(test_id='copy-basic')])
GUIDES['validator_edit_test_without_profiler'] = (
    GUIDES['validator_edit_test'][0],
    [dict(test_id='copy-basic', edits=[dict(old="outputs['output_01'][['value']].copy()",
                                           new="outputs['output_01'].loc[:, ['value']].copy()")])])
GUIDES['validator_reply_without_profiler'] = (
    'Keep the tests of an open objection unchanged, and say why. Use it when you have recomputed the cited expected '
    'result from the test\'s own stored tables under the instruction and found the test right. In `message`, cite the '
    'input and expected cells concerned. The Synthesizer receives your explanation, the failure stays on its list, '
    'and it can object to the kept test again only with cells not cited before. If the test is wrong, correct it with '
    '`edit_test` or `write_tests` instead: installing the corrected test closes the objection. A test whose `observe` '
    'returns a structure different from its expected result cannot be kept; fix it first. Returns `delivered=true` and '
    '`kept_tests=true`. A reply to an objection that is already closed only delivers the message and returns '
    '`kept_tests=false`.',
    [dict(report_id='report-1', message=f'Row #1 of {SOURCE} holds 7, and the instruction copies each value unchanged, '
                                        'so row #1 of the expected result also holds 7.')])
GUIDES['validator_finish_without_profiler'] = (
    ROUND_END + ' If anything arrived meanwhile, your next round starts with it. Otherwise it confirms that your '
    'unchanged tests still apply to the current task knowledge, keeps the saved version of a test with conflicting '
    'versions, and you rest until something relevant arrives. It is not accepted while you have no test, an objection '
    'to your tests is still open, or a test\'s `observe` returns a structure different from its expected result; your '
    'next round then lists what is open.', [dict()])
GUIDES['synthesizer_finish_without_profiler'] = (
    'Call on its own, with no arguments, to end your round; it has no visible result. Every `finish` claims that the '
    'saved `pipeline.py` implements the instruction, and its tests then run on it. It is rejected while `pipeline.py` '
    'does not exist; your next round then says so.', [dict()])
GUIDES['joint_finish_without_profiler'] = (
    GUIDES['synthesizer_finish_without_profiler'][0] + ' The call also confirms that the tests you left unchanged still '
    'apply to the current task knowledge.', [dict()])
GUIDES['joint_read_test_without_profiler'] = GUIDES['validator_read_test_without_profiler']
GUIDES['joint_write_tests_without_profiler'] = (
    'Save one or more tests. Each item has `test_id` and `code`; use a short stable ID and keep it when you change the '
    'test. Derive every expected result from the task knowledge, never from what your pipeline does. The whole call is '
    'checked first, and nothing is saved if any item is invalid; then each test\'s cases are built separately. For each '
    'test, the result says whether its cases were built and shows each case as stored: the rows of every source table, '
    'as the pipeline will read them, and the expected result. To replace a saved test, write it again under the same '
    '`test_id`.', [dict(tests=[dict(test_id='copy-basic', code=TEST)])])


GUIDES['read_without_profiler'] = (
    'Read lines of a file in your workspace: `start_line` counts from 1, and `num_lines` says how many lines to read. '
    'Returns the lines with `next_line` and `total_lines`; continue at `next_line`. The only file is `pipeline.py`, '
    'once you have written it.',
    [dict(path='pipeline.py', start_line=1, num_lines=80)])
WITHOUT_PROFILER_GUIDES = {
    'write': 'pipeline_write_without_profiler', 'edit': 'pipeline_edit_without_profiler',
    'read': 'read_without_profiler',
    'dispute_test': 'dispute_test_without_profiler', 'read_test': 'validator_read_test_without_profiler',
    'write_tests': 'validator_write_tests_without_profiler', 'edit_test': 'validator_edit_test_without_profiler',
    'delete_test': 'validator_delete_test_without_profiler',
    'reply': 'validator_reply_without_profiler', 'finish': 'synthesizer_finish_without_profiler',
}
WITHOUT_PROFILER_JOINT_GUIDES = {'write_tests': 'joint_write_tests_without_profiler',
                                 'read_test': 'joint_read_test_without_profiler',
                                 'finish': 'joint_finish_without_profiler'}


def without_profiler_tools(items, *, joint=False, finish_guide=None):
    """Strip Requirement and Profile identifiers from a run without a Profiler.

    Such a run has no Requirement catalog and no `task_profile`, so no tool may
    ask the model for an ID it could not know or point it at a file that does
    not exist.  The role's own `finish` description is supplied by the caller.
    """
    result = []
    for item in items:
        entry = deepcopy(item)
        function = entry['function']
        name, schema = function['name'], function['parameters']
        properties = schema.get('properties', {})
        if name == 'finish':
            properties.pop('completed_requirement_ids', None)
            if 'completed_requirement_ids' in schema.get('required', []):
                schema['required'].remove('completed_requirement_ids')
        if name == 'dispute_test':
            properties.pop('requirement_ids', None)
            if 'requirement_ids' in schema.get('required', []):
                schema['required'].remove('requirement_ids')
            properties['focus']['description'] = properties['focus']['description'].replace(
                ' requires cells or Requirements not cited before.', ' requires cells not cited before.')
        if name == 'write_tests':
            items_schema = properties['tests']['items']
            items_schema['properties'].pop('requirement_id', None)
            if 'requirement_id' in items_schema.get('required', []):
                items_schema['required'].remove('requirement_id')
            items_schema['properties']['test_id']['description'] = (
                'A short stable name for the test; keep it when you change the test.')
        if name == 'read_test':
            properties['id']['description'] = (
                'One of your test IDs; omit to see your task knowledge and your list of tests.')
        if name == 'reply':
            properties['message']['description'] = (
                'Why the test is right, citing its input and expected cells.')
        guide = (WITHOUT_PROFILER_JOINT_GUIDES.get(name) if joint else None) or WITHOUT_PROFILER_GUIDES.get(name)
        if name == 'finish' and finish_guide is not None:
            guide = finish_guide
        if guide:
            entry = with_guide(entry, guide)
        result.append(entry)
    return result


def with_guide(item, guide):
    result = deepcopy(item)
    function = result['function']
    function['description'] = describe_tool(function['name'], function['parameters'], guide)
    return result


def wire_example(schema, value):
    """Preserve optional omission; spell out required nullable fields."""
    if 'anyOf' in schema:
        return None if value is None else wire_example(next((s for s in schema['anyOf'] if s.get('type') != 'null')), value)
    if schema.get('type') == 'object':
        return {key: wire_example(child, value[key]) if key in value else None
                for key, child in schema['properties'].items() if key in value or key in schema.get('required', [])}
    if schema.get('type') == 'array':
        return [wire_example(schema['items'], item) for item in value]
    return deepcopy(value)

def describe_tool(name, schema, guide=None):
    text, examples = GUIDES[guide or name]
    rendered = [f'### Example {i}\n' + '\n'.join(argument_lines(wire_example(schema, value))) for i, value in enumerate(examples, 1)]
    return text + '\n\nExample arguments (made-up IDs and names; use the real ones):\n\n' + '\n\n'.join(rendered)

def argument_lines(value, indent=0):
    """Markdown fields with exact typed literals, never prose aliases for null."""
    from method.triprep.context import render_generic

    def typed_literal(item):
        token = json.dumps(item, ensure_ascii=False)
        fence = '`' * (1 + max((len(part) for part in re.findall('`+', token)), default=0))
        return fence + token + fence
    prefix = ' ' * indent
    if isinstance(value, dict):
        if not value:
            yield (prefix + '- No arguments: `{}`')
        for key, item in value.items():
            if key == 'code' and isinstance(item, str):
                yield from render_generic({key: item}, indent)
            elif key == 'sql' and isinstance(item, str):
                yield f'{prefix}- **sql:** string containing the SQL below; quotes belong to SQL identifiers.'
                yield f'{prefix}  ```sql'
                for line in item.splitlines():
                    yield prefix + '  ' + line
                yield prefix + '  ```'
            elif key in {'content', 'old', 'new'} and isinstance(item, str) and '\n' in item:
                yield f'{prefix}- **{key}:** string containing the following literal lines, including the final newline when shown.'
                fence = '`' * max(3, 1 + max((len(part) for part in re.findall('`+', item)), default=0))
                yield fence + 'text'
                yield from item.split('\n')
                yield fence
            elif isinstance(item, (dict, list)) and item:
                yield f'{prefix}- **{key}:**'
                yield from argument_lines(item, indent + 2)
            else:
                yield (f'{prefix}- **{key}:** ' + typed_literal(item))
    elif isinstance(value, list):
        for number, item in enumerate(value, 1):
            if isinstance(item, (dict, list)) and item:
                yield f'{prefix}{number}.'
                yield from argument_lines(item, indent + 3)
            else:
                yield (f'{prefix}{number}. ' + typed_literal(item))
