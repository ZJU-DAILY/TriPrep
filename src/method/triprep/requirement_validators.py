"""Persistent independent Validator contexts, one per semantic Requirement."""
from __future__ import annotations
from runtime.content import content_id, content_key

import copy

from method.triprep.cancellation import BranchCancellation
from method.triprep.common import AgentSession
from method.triprep.profile_graph import save_json
from method.triprep.task_data import agent_task
from method.triprep.prompts import load_role_prompt


def validator_role(requirement_id):
    return 'validator/' + requirement_id


def role_kind(role):
    return 'validator' if role.startswith('validator/') else role


TEST_CONFLICT_CHOICES = ('Save the version you intend with write_tests, delete the test with delete_test, or call finish '
                         'to keep the saved version. If the test is currently deleted, delete_test keeps it deleted.')


class RequirementValidators:
    def __init__(self, scheduler):
        self.scheduler = scheduler

    def logger(self, state, role):
        return self.scheduler.logger.agent('validator', state.branch_id,
                                           subagent_id=state.validator_agents[role]['requirement_id'])

    def sync(self, state):
        if state.without_validator or not state.profile_started:
            return
        graph = state.graph.working()
        required = set(graph['requirements']) - state.framework_requirement_ids()
        for role, item in list(state.validator_agents.items()):
            if item['requirement_id'] not in required and not item['removed']:
                item['removed'] = True
                state.awake[role] = False
                item['cancellation'].cancel()
                for work in self.scheduler.running.values():
                    for consumer in work.consumers:
                        if consumer['state'] is state and consumer['role']==role and consumer['retire']:
                            consumer['retire']()
                for pool, queue in self.scheduler.queues.items():
                    for work in queue:
                        if work.state is state and work.role == role:
                            self.scheduler.retire_execution(work)
                    self.scheduler.queues[pool] = type(queue)(w for w in queue
                        if not (w.state is state and w.role == role))
                self.scheduler.busy.discard((state.branch_id, role))
                self.scheduler.tool_batches.pop((state.branch_id, role), None)
                state.events[role] = []
                state.end_round(role)
                for test in list((state.tests or {}).get('tests', [])):
                    if test['requirement_id'] == item['requirement_id']:
                        state.delete_test(dict(test_id=test['test_id']))
                for record in state.validations.values():
                    ids = [tid for tid in record.get('disputed', [])
                           if state.test_owners.get(tid) == item['requirement_id']]
                    if ids:
                        state.close_objection(dict(validation_id=record['validation_id'], test_ids=ids,
                            reason='The disputed test Requirement was withdrawn', via='requirement_withdrawn'))
                state.log('requirement_validator_removed', requirement_id=item['requirement_id'])
                self.save(state, role)
        for rid in sorted(required):
            role = validator_role(rid)
            if role not in state.validator_agents:
                state.add_validator(rid)
            if (state.branch_id, role) not in self.scheduler.sessions:
                item = state.validator_agents[role]
                prompt = load_role_prompt(
                    'validator',
                    idle_limit=self.scheduler.settings['max_idle_reminders'],
                    without_profiler=state.without_profiler,
                    serial=state.serial,
                )
                self.scheduler.sessions[(state.branch_id, role)] = AgentSession(prompt,
                    agent_task(self.scheduler.data, source_columns=self.scheduler.source_columns,
                               source_file_access=False,
                               source_metadata=self.scheduler.sample_metadata() if state.without_profiler else {}),
                    self.logger(state, role), self.scheduler.token_counter,
                    prefix_key=str(self.scheduler.data['task_id']) + ':v:' + rid,
                    max_result_chars=self.scheduler.config['tools']['max_result_chars'])
                # A Requirement without a Target edge is not actionable yet.
                # Keep its Validator parked until the Profiler publishes the
                # target linkage; otherwise the first round can only produce
                # the predictable "no Target edge" write_tests error.
                if state.validator_basis(role, graph).get('targets'):
                    if state.without_profiler:
                        # Nothing to announce: the tests it does not have yet are
                        # the whole assignment, and the round says so.
                        state.awake[role] = True
                    else:
                        state.notify(role, 'requirement_assigned', requirement_id=rid)
                state.log('requirement_validator_created', requirement_id=rid)
            item = state.validator_agents[role]
            restored = item['removed']
            if item['removed']:
                token = BranchCancellation()
                state.cancellation.register(token.cancel)
                item.update(removed=False, cancellation=token, steps=0, generation=item['generation']+1)
                self.scheduler.sessions[(state.branch_id, role)] = self.scheduler.sessions[(state.branch_id, role)].fork(self.logger(state, role))
                state.notify(role, 'requirement_restored', requirement_id=rid,
                    note='Unfinished test constructions were cancelled. Rebuild any still-needed missing tests.')
            current = state.validator_basis(role, graph)
            previous_targets = bool((item['watched_content'] or {}).get('targets'))
            current_targets = bool(current.get('targets'))
            if item['watched_content'] is not None and current != item['watched_content'] \
                    and (current_targets or previous_targets):
                item['steps'] = 0
                state.notify(role, 'profile_changed', requirement_id=rid, profile_version=graph['version'])
                state.log('requirement_validator_awakened', requirement_id=rid, reason='Requirement or read premises changed')
            if restored or current != item['watched_content']:
                item['watched_content'] = current
                self.save(state, role)
            pending = state.pending_test_work(role)
            fingerprint = content_key(pending)
            if item['pending_work_content'] != fingerprint:
                if item['pending_work_content'] is not None and any(pending.values()):
                    # New dependency blockers are actionable immediately, even
                    # after a test review consumed unchanged task content.
                    state.notify(role, 'test_work_remaining', **pending)
                item['pending_work_content'] = fingerprint
                self.save(state, role)
        pending = state.events['validator']
        state.events['validator'] = []
        state.awake['validator'] = False
        for event in pending:
            state.notify('validator', event['event'], **{k:v for k,v in event.items() if k != 'event'})

    def save(self, state, role):
        item = state.validator_agents[role]
        save_json(state.root / 'validators' / content_id(item['requirement_id']) / 'status.json',
            {k:copy.deepcopy(item[k]) for k in ('requirement_id','basis_ids','target_ids','watched_content','pending_work_content','removed','steps','generation')})

    def inherit(self, parent, child):
        for role, item in parent.validator_agents.items():
            if item['removed']:
                continue
            child.add_validator(item['requirement_id'])
            child.validator_agents[role].update({k:copy.deepcopy(v) for k,v in item.items() if k != 'cancellation'})
            child.events[role] = copy.deepcopy(parent.events[role])
            child.communication_seen[role]=set(parent.communication_seen.get(role,set()))
            child.awake[role] = parent.awake[role] or (parent.branch_id, role) in self.scheduler.busy
            session = self.scheduler.sessions[(parent.branch_id, role)].fork(self.logger(child, role))
            self.scheduler.sessions[(child.branch_id, role)] = session
            child.delivered_profiles[role] = copy.deepcopy(session.memory.profile)
        child.test_owners = copy.deepcopy(parent.test_owners)
        self.sync(child)
