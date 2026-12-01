"""Scheduler-owned feedback and immutable artifact revisions."""

from __future__ import annotations
from runtime.content import content_key, named_id

import ast
import copy
from pathlib import Path

from method.triprep.artifacts import write_code, write_pipeline
from method.triprep.cancellation import BranchCancellation
from method.triprep.profile_graph import ProfileGraph, save_json, schema_requirement_ids, target_nodes, node_read_path
from method.triprep.source_coverage import SourceCoverage
from method.triprep.requirement_validators import TEST_CONFLICT_CHOICES, role_kind, validator_role


def code_shape(code):
    """Syntax-tree form of a test module; comments and formatting are not a change."""
    return ast.dump(ast.parse(code))


ROLES = ("profiler", "validator", "synthesizer")
COMMUNICATION_EVENTS = {'user_answer_received', 'query_completed',
                        'execution_cancelled', 'assistant_finished', 'assistant_failed',
                        'report_received', 'report_replied', 'report_resolved_by_profile'}


class CollaborationState:
    def __init__(self, root: Path, task: dict, logger, *, branch_id="main", parent=None,
                 initial=None, assumptions=None, without_profiler=False, without_validator=False,
                 parent_graph=None, serial=False):
        self.root, self.task, self.logger = root, task, logger
        self.without_profiler, self.without_validator = without_profiler, without_validator
        self.serial = serial
        # One Task Profile without published versions: serial runs rotate the
        # three Agent groups and a run without a Profiler has no edits at all.
        self.unversioned = serial or without_profiler
        self.roles = tuple(r for r in ROLES if not (r == "profiler" and without_profiler)
                           and not (r == "validator" and without_validator))
        self.test_writer = "synthesizer" if without_validator else "validator"
        # The single internal scope a run without a Profiler hangs its tests on;
        # the agents never see it.
        self.instruction_scope = 'public-instruction'
        self.profile_started = initial is not None
        self.branch_id, self.parent = branch_id, parent
        self.assumptions = dict(assumptions or {})
        self.graph = ProfileGraph(root / "profile", target_nodes(task), logger, initial,
                                  parent_graph=parent_graph, unversioned=self.unversioned)
        self.reports = {}
        self.pipeline = None
        self.tests = None
        self.test_merge_conflicts = set()
        self.validator_agents = {}
        self.test_owners = {}
        self.joint_test_work_content = None
        self.pipeline_counter = self.tests_counter = 0
        self.validations = {}
        self.round_failure_ids = set()
        self.source_coverage = SourceCoverage()
        self.profile_done = without_profiler
        self.active = True
        self.cancellation = BranchCancellation()
        self.events = {role: [] for role in ROLES}
        self.communication_history = {role: {} for role in ROLES}
        self.communication_seen = {role: set() for role in ROLES}
        self.communication_counter = 0
        self.round_views = {role: None for role in ROLES}
        self.round_sources = {role: None for role in ROLES}
        self.delivered_profiles = {role: None for role in ROLES}
        self.observations = {}
        self.answer_aliases = {}
        self.awake = {r: r == "profiler" and not without_profiler for r in ROLES}
        self.waiting_requests = {}
        self.pending_queries = set()
        self.subagents = {}
        self.unmatched_requests = {}
        self.deferred_questions = []
        self.completed = False
        self.first_work_started = None
        self.waited_request_id = None
        self.last_work_content = None

    def agent_workspace(self,role):
        if role_kind(role)=='validator':
            raise ValueError('Validators have no workspace')
        return self.root / 'agents' / Path(role)

    def answer_id(self, evidence_id):
        """Keep an already delivered answer reference valid after confirmation."""
        seen = set()
        while evidence_id in self.answer_aliases:
            if evidence_id in seen:
                raise ValueError('Cyclic answer reference: ' + evidence_id)
            seen.add(evidence_id)
            target = self.answer_aliases[evidence_id]
            if target == evidence_id:
                break
            evidence_id = target
        return evidence_id

    def confirm_answer_aliases(self, actual_id, predicted_ids):
        """Make the real answer the terminal ID, including its public short label."""
        # Before confirmation the public label points to a private prediction.
        # Redirecting that prediction back without removing the first link
        # would create label -> prediction -> label and hang the dispatch loop.
        self.answer_aliases.pop(actual_id, None)
        self.answer_aliases.update({eid: actual_id for eid in predicted_ids if eid != actual_id})
        for eid in list(self.answer_aliases):
            self.answer_aliases[eid] = self.answer_id(eid)

    def answer_changes(self, changes):
        """Translate only graph references, never source values or model prose."""
        changes = copy.deepcopy(changes)
        for change in changes:
            if change['kind'] == 'evidence':
                change['id'] = self.answer_id(change['id'])
            if 'parents' in change:
                change['parents'] = list(dict.fromkeys(self.answer_id(n) for n in change['parents']))
            for field in ('source', 'target'):
                if field in change:
                    change[field] = self.answer_id(change[field])
        return changes

    def answer_graph(self, graph):
        """Rebind the assumed answer Evidence in a profile to the real answer."""
        graph = copy.deepcopy(graph)
        for old_id in list(graph['evidence']):
            actual_id = self.answer_id(old_id)
            if actual_id != old_id:
                graph['evidence'][actual_id] = copy.deepcopy(self.observations[actual_id])
                del graph['evidence'][old_id]
        seen = set()
        for edge_id, edge in list(graph['edges'].items()):
            for field in ('source', 'target'):
                edge[field] = self.answer_id(edge[field])
            key = (edge['source'], edge['target'], edge['kind'])
            if key in seen:
                del graph['edges'][edge_id]
            else:
                seen.add(key)
        return graph

    def framework_requirement_ids(self):
        """Requirements generated mechanically from the declared target schema."""
        return schema_requirement_ids(self.task)

    def log(self, event, **detail):
        # Events belong to the snapshot that the round/work item actually
        # consumed.  Most state mutations use the current graph version, but
        # an in-flight Agent round may finish after Profiler has published a
        # newer version.  Callers can therefore override the version without
        # losing the default for ordinary state events.
        version = detail.pop('profile_version', self.graph.version)
        self.logger.log_state(event, dict(branch_id=self.branch_id,
                                          profile_version=version, **detail))

    def active_roles(self):
        return tuple(r for r in self.roles if r != 'validator') + tuple(
            r for r, item in self.validator_agents.items() if not item['removed'])

    def add_validator(self, requirement_id):
        role = validator_role(requirement_id)
        token = BranchCancellation()
        self.cancellation.register(token.cancel)
        self.validator_agents[role] = dict(requirement_id=requirement_id, basis_ids=[], target_ids=[],
            watched_content=None, pending_work_content=None, removed=False, steps=0, generation=0, cancellation=token)
        for field, value in (('events', []), ('round_views', None), ('round_sources', None),
                             ('delivered_profiles', None), ('awake', False)):
            getattr(self, field)[role] = value
        return role

    def tests_for_validator(self, role, view=None):
        if role not in self.validator_agents or self.tests is None:
            result = copy.deepcopy(self.tests)
            if view is not None:
                self._refresh(result, view)
            return result
        rid = self.validator_agents[role]['requirement_id']
        tests = [t for t in self.tests['tests'] if t['requirement_id'] == rid]
        ids = {t['test_id'] for t in tests}
        result = copy.deepcopy(dict(self.tests, tests=tests,
            cases=[c for c in self.tests['cases'] if set(c['test_ids']) <= ids],
            needs_review=any(t['needs_review'] for t in tests)))
        if view is not None:
            self._refresh(result, view)
        return result

    def validator_basis(self, role, graph):
        item = self.validator_agents[role]
        rid = item['requirement_id']
        tests = [t for t in (self.tests or {}).get('tests', []) if t['requirement_id'] == rid]
        read_ids = {rid} | set(item['basis_ids']) | {i for a in tests for i in a['basis_ids']}
        # The Requirement's own R->T edges define its target scope even before
        # the first test exists. Without them the Validator saw only itself on
        # its first round and missed sibling rules such as rounding.
        direct_targets = {e['target'] for e in graph['edges'].values()
                          if e['kind'] == 'directed' and e['source'] == rid and e['target'] in graph['targets']}
        read_targets = (set(item['target_ids']) | {i for a in tests for i in a['target_ids']}
                        | direct_targets)
        # A test can observe cells governed by more than its owning
        # Requirement (for example a value plus its rounding rule). Give the
        # Validator the other Requirements attached to the same target scope
        # from the start, so a contradiction does not have to wait for a
        # dispute to reveal the missing premise.
        related = set()
        for edge in graph['edges'].values():
            if edge.get('kind') != 'directed' or edge.get('target') not in read_targets:
                continue
            source = edge.get('source')
            if source in graph['requirements']:
                related.add(source)
        read_ids.update(related)
        ids = read_ids & ProfileGraph.nodes(graph).keys()
        targets = read_targets & graph['targets'].keys()
        basis = ProfileGraph.test_basis(graph, sorted(targets), sorted(ids))
        content = ProfileGraph.content(basis)
        content['withdrawn_ids'] = sorted((read_ids - ProfileGraph.nodes(graph).keys()) |
                                          (read_targets - graph['targets'].keys()))
        return content

    def consume_validator_basis(self, role):
        """Rebase a changed watched basis on the round's consumed, frozen content."""
        if role in self.validator_agents and self.round_sources[role] is not None:
            self.validator_agents[role]['watched_content'] = self.validator_basis(
                role, self.round_sources[role])

    def notify(self, role, event, **data):
        if role == "validator":
            role = self.test_writer
            if role == 'validator' and self.validator_agents:
                if event in {'profile_changed', 'tests_merged'}:
                    return
                tids = set(data.get('test_ids', [])) | ({data['test_id']} if 'test_id' in data else set())
                owners = {self.test_owners[tid] for tid in tids if tid in self.test_owners}
                if data.get('incoming_test'):
                    owners.add(data['incoming_test']['requirement_id'])
                if not owners:
                    owners.update(data.get('requirement_ids', []))
                    if 'requirement_id' in data: owners.add(data['requirement_id'])
                if not owners:
                    owners = {t['requirement_id'] for t in (self.tests or {}).get('tests', []) if t['needs_review']}
                    owners.update((set(self.graph.working()['requirements']) - self.framework_requirement_ids()) -
                                  {t['requirement_id'] for t in (self.tests or {}).get('tests', [])})
                for rid in owners:
                    actor = validator_role(rid)
                    if actor in self.validator_agents and not self.validator_agents[actor]['removed']:
                        payload = copy.deepcopy(data)
                        if 'test_ids' in payload:
                            payload['test_ids'] = [tid for tid in payload['test_ids'] if self.test_owners.get(tid) == rid]
                            if event == 'test_disputed' and not payload['test_ids']:
                                continue
                        if 'focus' in payload:
                            payload['focus'] = [f for f in payload['focus'] if self.test_owners.get(f['test_id']) == rid]
                        self.notify(actor, event, **payload)
                return
        if role not in self.roles and role not in self.validator_agents:
            raise ValueError(f"{role} is disabled in this ablation")
        if role in self.validator_agents:
            item = self.validator_agents[role]
            if item['removed']:
                return
            if event in {'test_disputed', 'report_replied', 'report_resolved_by_profile', 'requirement_restored'} and self.round_views[role] is None and not self.awake[role]:
                item['steps'] = 0
        if event == "profile_changed":
            self.events[role] = [e for e in self.events[role] if e["event"] != event]
        notice=copy.deepcopy(dict(event=event, **data))
        if event in COMMUNICATION_EVENTS:
            self._record_communication(role, notice)
        self.events[role].append(notice)
        # Downstream notices are inbox material for the next finish boundary.
        # While a Synthesizer/Validator round is frozen, leave its current
        # inference alone; its normal tool continuation can call finish(), and
        # end_round() will then wake it with the accumulated notices. Profiler
        # and idle downstream roles still wake immediately.
        delayed = role != 'profiler' and self.round_views.get(role) is not None
        if not delayed:
            self.awake[role] = True

    def _record_communication(self, role, notice):
        self.communication_counter+=1
        result_id=notice.get('query_id') or notice.get('answer_id') or notice.get('result_id')
        key=(notice['event'],result_id) if result_id else (self.branch_id,self.communication_counter)
        notice['_delivery_id']=key
        self.communication_history.setdefault(role,{})[key]=copy.deepcopy(notice)
        return key

    def record_delivered(self, role, event, **data):
        """Register a receipt already returned as a synchronous tool result."""
        key=self._record_communication(role, copy.deepcopy(dict(event=event, **data)))
        self.communication_seen.setdefault(role,set()).add(key)

    def inherit_communication(self, parent):
        """Fork the delivered cursor and unread inbox with the conversation."""
        self.communication_history=copy.deepcopy(parent.communication_history)
        self.communication_seen=copy.deepcopy(parent.communication_seen)
        for role in self.roles:
            self.events[role].extend(copy.deepcopy(parent.events[role]))

    def basis_metadata(self, view, args, *, global_basis, test_basis=False, allow_empty_targets=False):
        basis, targets = list(args["basis_ids"]), list(args["target_ids"])
        if not basis or (not targets and not allow_empty_targets):
            raise ValueError("artifact needs nonempty basis_ids and target_ids")
        if global_basis:
            # A global pipeline reads all Requirements and Targets, including
            # newly introduced requirements that have not yet acquired R->T edges.
            basis = sorted(set(basis) | set(view["requirements"]))
            targets = sorted(view["targets"])
        reader = ProfileGraph.test_basis if test_basis else ProfileGraph.basis
        content = ProfileGraph.content(reader(view, targets, basis))
        meta = dict(basis_ids=basis, target_ids=targets,
                    basis_content_key=content_key(content), read_content=content,
                    global_basis=global_basis, needs_review=False)
        if not self.unversioned:
            meta.update(profile_version=view["version"], reviewed_version=view["version"])
        return meta

    def _refresh(self, artifact, graph=None):
        if artifact is None:
            return
        if artifact["kind"] == "tests":
            for test in artifact["tests"]:
                self._refresh(test, graph)
            artifact["needs_review"] = any(t["needs_review"] for t in artifact["tests"])
            return
        try:
            g = self.graph.working() if graph is None else graph
            basis, targets = artifact["basis_ids"], artifact["target_ids"]
            if artifact["global_basis"]:
                basis = sorted(set(basis) | set(g["requirements"]))
                targets = sorted(g["targets"])
            reader = ProfileGraph.test_basis if artifact['kind']=='test' else ProfileGraph.basis
            content = ProfileGraph.content(reader(g, targets, basis))
        except ValueError:
            content = None
        artifact["needs_review"] = artifact.get("rejected", False) or content != artifact["read_content"]
        if not artifact["needs_review"]:
            if self.unversioned:
                artifact.pop('reviewed_version', None)
            else:
                artifact["reviewed_version"] = g['version']

    def profile_changed(self):
        content = ProfileGraph.content(self.graph.working())
        changed = content != self.last_work_content
        self.last_work_content = content
        self._refresh(self.pipeline)
        self._refresh(self.tests)
        if changed:
            self.profile_done = self.without_profiler
            if self.unversioned:
                # One Task Profile: a changed basis wakes the next Agent
                # without a version to compare against.
                for role in self.roles:
                    if role in {"profiler", "validator"}:
                        continue
                    self.notify(role, "profile_changed")
            elif self.graph.version:
                for role in self.roles:
                    if role in {"profiler", "validator"}:
                        continue
                    current = self._work_view(role, self.graph.working())
                    previous = self.delivered_profiles[role]
                    # Downstream roles wake only for a new Task Profile
                    # version. Evidence and Fact-catalog additions are
                    # profiler-local support material and do not constitute a
                    # profile update or a new Synthesizer round.
                    if previous is None or current['version'] > previous.get('version', -1):
                        self.notify(role, "profile_changed", profile_version=self.graph.version)

    def profile_changed_preserving_done(self):
        done = self.profile_done
        self.profile_changed()
        self.profile_done = done

    def report(self, origin, message):
        if self.without_profiler:
            raise ValueError("Task reports are disabled without Profiler")
        if not message.strip():
            raise ValueError("Report message must be nonempty")
        report_id = named_id([self.branch_id, origin, message, len(self.reports)], 'report')
        report = dict(report_id=report_id, origin=origin, recipient='profiler',
                      message=message, status='open', kind='task', replies=[])
        self.reports[report_id] = report
        # A serial run lets every Validator finish its rounds; their reports
        # reach the Profiler together once none of them is working.
        if not (self.serial and origin in self.validator_agents):
            self.deliver_report(report)
        return report_id

    def deliver_report(self, report):
        report['delivered'] = True
        self.profile_done = False
        self.notify('profiler', 'report_received', report=copy.deepcopy(report))

    def hand_over_task_reports(self):
        """Hand every report a serial run collected to the Profiler at once."""
        pending = [r for r in self.open_task_reports() if not r.get('delivered')]
        if not pending:
            return False
        for report in pending:
            self.deliver_report(report)
        self.log('task_reports_handed_over', report_ids=[r['report_id'] for r in pending])
        return True

    def open_task_reports(self, origin=None):
        return [r for r in self.reports.values() if r['kind']=='task' and r['status']=='open'
                and (origin is None or r['origin']==origin)]

    def open_objections(self, role):
        """Open objections to this writer's tests, each with its report_id, grouped by identical claim."""
        disputes = []
        for report in self.reports.values():
            if report['kind'] != 'test_review' or report['status'] != 'open' or report['origin'] != role:
                continue
            record = next(r for r in self.validations.values() if r['validation_id'] == report['validation_id'])
            tids = [tid for tid in report['test_ids'] if tid in record.get('disputed', [])]
            if not tids:
                continue
            dispute = next(d for d in reversed(record.get('disputes', []))
                           if set(tids) <= set(d['test_ids']) and d['requirement_ids'] == report['requirement_ids'])
            dispute = {key: value for key, value in dispute.items() if not (self.without_profiler and key == 'requirement_ids')}
            disputes.append(dict(copy.deepcopy(dispute), report_id=report['report_id'], test_ids=tids))
        return self.group_disputes(disputes)

    def delegate_test_objection_to_profiler(self, role, report_id, message):
        """Pass an objection, with its equivalents, to the Profiler as a task report."""
        group = next((d for d in self.open_objections(role) if report_id in
                      {d['report_id']} | {e['report_id'] for e in d.get('equivalent_objections', [])}), None)
        if group is None:
            raise ValueError('test_report_id must name an open objection to your tests: ' + str(report_id))
        task_report_id = self.report(role, message)
        related = [group['report_id']] + [e['report_id'] for e in group.get('equivalent_objections', [])]
        for rid in related:
            self.reports[rid].update(status='delegated', delegated_report_id=task_report_id)
        self.reports[task_report_id]['related_test_report_ids'] = related
        return task_report_id

    def _detach_from_task_report(self, report):
        """A settled objection needs no closure announcement in the Profiler's answer."""
        task = self.reports.get(report.get('delegated_report_id'))
        related = task.get('related_test_report_ids') if task is not None else None
        if related and report['report_id'] in related:
            task['related_test_report_ids'] = [rid for rid in related if rid != report['report_id']]
            if not task['related_test_report_ids']:
                task.pop('related_test_report_ids')

    def _resolve_test_report(self, report, *, via, reason):
        if report.get('kind') != 'test_review':
            return
        record = self.validation_record(report['validation_id'])
        tids = set(report.get('test_ids', []))
        record['disputed'] = sorted(set(record.get('disputed', [])) - tids)
        record.setdefault('dispute_resolutions', []).append(dict(
            validation_id=report['validation_id'], test_ids=sorted(tids),
            requirement_ids=copy.deepcopy(report.get('requirement_ids', [])),
            focus=[], reason=reason, via=via))
        save_json(Path(record['record_path']), record)
        report['status'] = 'resolved'
        report['resolution'] = dict(via=via, reason=reason)
        if via != 'profile_edit':
            self._detach_from_task_report(report)
        # A failure that still applies returns to the Synthesizer with the resolution.
        if self.validation_applicable(record):
            self.notify('synthesizer', 'validation_failed', validation=record)

    def resolve_test_reports_by_test_edit(self, test_ids):
        """A corrected disputed test closes its objection without a reply.

        A delegated objection is settled by the same correction: the question it
        asked the Profiler stays in its task report, but the objection itself no
        longer holds.
        """
        for report in self.reports.values():
            if report.get('kind') != 'test_review' or report.get('status') not in {'open', 'delegated'}:
                continue
            if set(report.get('test_ids', [])) & set(test_ids):
                self._resolve_test_report(report, via='test_edit',
                                          reason='The Validator revised or deleted the disputed test.')

    def resolve_delegated_test_reports_by_profile_edit(self, report):
        for related in self.reports.values():
            if related.get('status') == 'delegated' and related.get('delegated_report_id') == report['report_id']:
                self._resolve_test_report(related, via='profile_edit',
                    reason='The Validator passed this objection to the Profiler, which updated the Task Profile; '
                           'the test itself was not changed.')

    def check_report_ids(self, report_ids):
        """Validate the open reports an edit names before anything is applied."""
        named = list(dict.fromkeys(report_ids or []))
        invalid = [rid for rid in named
                   if rid not in self.reports or self.reports[rid]['kind'] != 'task'
                   or self.reports[rid]['recipient'] != 'profiler']
        if invalid:
            raise ValueError('edit.report_ids may name only task reports addressed to the Profiler. '
                             'Unknown IDs: ' + ', '.join(sorted(invalid)) + '. '
                             'Omit report_ids when this edit settles no report.')
        return named

    def resolve_task_reports_by_profile_edit(self, changed_ids, report_ids):
        """Resolve the open task reports this edit explicitly settles.

        The Profiler has no reply tool. A successful edit is the substantive
        response, but it settles only the reports it names; recipients receive
        the changed IDs and can file a new report if the updated profile still
        leaves their question open.
        """
        changed_ids = sorted(set(changed_ids or []))
        resolved = []
        for report_id in self.check_report_ids(report_ids):
            report = self.reports[report_id]
            if report['status'] != 'open':
                continue
            report['status'] = 'resolved'
            report['resolution'] = dict(via='profile_edit', changed_ids=changed_ids)
            self.resolve_delegated_test_reports_by_profile_edit(report)
            self.notify(report['origin'], 'report_resolved_by_profile',
                        report_id=report['report_id'], changed_ids=changed_ids,
                        report=copy.deepcopy(report))
            resolved.append(report_id)
        return resolved

    def reply(self, role, report_id, message):
        """Keep the tests of an open objection to this Validator's tests, with its explanation.

        Correcting a test closes its objection through the installation
        itself; a reply is the owner's statement that the test stays as it is.
        After closure a reply is only conversation and changes nothing.
        """
        if not message.strip():
            raise ValueError('Reply message must be nonempty')
        report = self.reports.get(report_id)
        if report is None or report['kind'] != 'test_review' or report['origin'] != role:
            raise ValueError('report_id must identify an objection to your tests: ' + str(report_id))
        if report['status'] == 'delegated':
            raise ValueError(f"You passed this objection to the Profiler with report {report['delegated_report_id']}; "
                             "the Profiler's Task Profile update closes it. Do not reply to it.")
        kept = False
        if report['status'] == 'open':
            # Closing the objections also resolves the reports that reference them,
            # including equivalent objections settled with this one.
            outcome = self.close_objection(dict(validation_id=report['validation_id'],
                                                test_ids=report['test_ids'], reason=message, via='reply'))
            kept = not outcome.get('already_resolved')
        report['replies'].append(dict(sender=role, message=message))
        self.notify('synthesizer', 'report_replied', report_id=report_id, sender=role, message=message,
                    kept=kept, validation_id=report['validation_id'], test_ids=list(report['test_ids']),
                    report=copy.deepcopy(report))
        return dict(delivered=True, report_id=report_id, kept_tests=kept)

    def install_pipeline(self, args, view):
        tables = {t["target_id"] for t in self.task["target_schemas"]}
        ready = set(args["ready_target_ids"])
        targets = set(view['targets'])
        if not ready <= targets or (args["complete"] and not tables <= ready):
            raise ValueError("ready_target_ids must name declared Target tables or columns. "
                             f"Invalid IDs: {sorted(ready - targets)}; "
                             f"when complete=true include every table: {sorted(tables)}.")
        args = dict(args, target_ids=sorted(set(args['target_ids']) | ready))
        if args["complete"]:
            args = dict(args, target_ids=sorted(set(args["target_ids"]) | tables))
        meta = self.basis_metadata(view, args, global_basis=args['complete'])
        revision = f"{self.branch_id}-p{self.pipeline_counter + 1:04d}"
        path = self.agent_workspace("synthesizer") / "artifacts" / "pipelines" / revision / "pipeline.py"
        write_pipeline(path, args["code"], self.task)
        self.pipeline_counter += 1
        self.pipeline = dict(meta, kind="pipeline", revision=revision, path=str(path), code=args["code"],
                             code_content=content_key(args["code"]), complete=args["complete"],
                             ready_target_ids=args["ready_target_ids"], reason=args["reason"])
        self._save_artifact(self.pipeline)
        self._refresh(self.pipeline)
        self.flag_unconfirmed_premises()
        return self.pipeline

    def prepare_test(self, args, view, *, role=None):
        args = dict(args)
        from method.triprep.artifacts import test_code_parts
        construction_content,observation_content=test_code_parts(args['code'])
        args.update(construction_content=construction_content,observation_content=observation_content)
        tid, rid = args["test_id"], args["requirement_id"]
        if rid in self.framework_requirement_ids():
            raise ValueError("schema Requirements are checked by the framework and do not receive Agent tests")
        if not tid or rid not in view['requirements']:
            raise ValueError('Test needs a stable ID and its assigned current Requirement')
        args = dict(args, basis_ids=sorted(set(args["basis_ids"]) | {rid}))
        test = dict(args, **self.basis_metadata(view, args, global_basis=False, test_basis=True), kind="test")
        self.tests_counter += 1
        revision = f"{self.branch_id}-t{self.tests_counter:04d}"
        root = self.root / 'artifacts' / 'tests' / revision
        module = root / 'test.py'
        write_code(module, args['code'], 'build_cases', ('profile_view',), location=args['test_id'] + '.code')
        self.test_owners[tid] = rid
        test.update(path=str(module), builder_path=str(module), revision=revision,
                    code_content=content_key([args["construction_content"], args["observation_content"]]))
        retained = [] if self.tests is None else [copy.deepcopy(t) for t in self.tests["tests"] if t["test_id"] != tid]
        cases = [] if self.tests is None else [copy.deepcopy(c) for c in self.tests["cases"] if tid not in c["test_ids"]]
        return dict(kind="tests", revision=revision, path=str(module), tests=retained + [test],
                    cases=cases, updated_test_id=tid, needs_review=False, profile_version=view["version"],
                    write_base_content=self._test_content(next((t for t in (self.tests or {}).get('tests', [])
                        if t['test_id'] == tid), None), self.tests))

    def edit_test(self, args, view, *, role=None):
        current = next((t for t in (self.tests or {}).get("tests", []) if t["test_id"] == args["test_id"]), None)
        if current is None:
            raise ValueError('Unknown owned test_id. Create it with write_tests before editing.')
        if not args["edits"]:
            raise ValueError("edit list is empty; confirm retained unchanged tests with finish instead")
        code=current['code']
        for index, edit in enumerate(args["edits"]):
            count = code.count(edit["old"]) if edit["old"] else 0
            if not edit["old"] or count != 1:
                raise ValueError(f"edit_test edits[{index}] for {current['test_id']}: "
                                 'old text must be nonempty and occur exactly once; '
                                 f"found {count} matches after preceding edits. No changes were applied. "
                                 'Use the current test code returned with this error or already in context; '
                                 "copy a unique surrounding block from that exact code "
                                 "and resubmit the corrected complete edit list.")
            code=code.replace(edit["old"],edit["new"],1)
        suite = self.prepare_test(dict(test_id=current['test_id'], requirement_id=current['requirement_id'],
            code=code, **{k:args[k] for k in ('basis_ids', 'target_ids')}), view, role=role)
        # Only an observer edit with identical construction basis can retain
        # fixed expectations. Changed builders or premises rebuild this test.
        updated = next(t for t in suite["tests"] if t["test_id"] == current["test_id"])
        if updated['construction_content']==current['construction_content'] and updated['read_content']==current['read_content']:
            suite["cases"] = copy.deepcopy(self.tests["cases"])
            suite["reuse_cases"] = True
        return suite

    def install_tests(self, suite, cases):
        tid = suite["updated_test_id"]
        reuse_cases = suite.pop("reuse_cases", False)
        updated = next(t for t in suite['tests'] if t['test_id'] == tid)
        own_cases = [c for c in suite['cases'] if tid in c['test_ids']]
        current = self.tests or dict(tests=[], cases=[])
        previous = suite.pop('write_base_content')
        now = next((t for t in current['tests'] if t['test_id'] == tid), None)
        now_content = self._test_content(now, current)
        replacement_cases = own_cases + [dict(c, case_id=tid + ':' + c['case_id']) for c in cases]
        if now_content != previous:
            if now_content == self._test_content(updated, dict(cases=replacement_cases)):
                return dict(installed=False, reused_current_test=True, current_revision=now['revision'])
            # A branch adoption may install/delete this ID while its old frozen
            # construction is running. Keep the adopted content until reviewed.
            self.test_merge_conflicts.add(tid)
            if now is not None:
                now['rejected'] = True
                retained = copy.deepcopy(self.tests)
                self.tests_counter += 1
                retained['revision'] = f'{self.branch_id}-t{self.tests_counter:04d}'
                retained['path'] = str(self.root / 'artifacts' / 'tests' / retained['revision'] / 'suite.json')
                self.tests = retained
                self._refresh(retained)
                self._save_artifact(retained)
            self.notify(self.test_writer, 'test_merge_conflict', test_id=tid,
                incoming_test=copy.deepcopy(updated), selected_deleted=now is None,
                reason=('While this test was being built, ' + ('it was deleted' if now is None else 'another version was saved')
                        + '; your new version was not saved and is shown as incoming_test. ' + TEST_CONFLICT_CHOICES))
            return dict(installed=False, test_merge_conflict=True, retained_revision=now['revision'] if now else None)
        suite['tests'] = [updated if t['test_id'] == tid else copy.deepcopy(t) for t in current['tests']]
        if not any(t['test_id'] == tid for t in current['tests']):
            suite['tests'].append(updated)
        suite['cases'] = (copy.deepcopy(current['cases']) if reuse_cases else
                          [copy.deepcopy(c) for c in current['cases'] if tid not in c['test_ids']] + own_cases)
        suite["cases"].extend(dict(c, case_id=tid + ":" + c["case_id"]) for c in cases)
        # Independent constructions publish immediately, in completion order.
        # Each installed suite gets its own monotonic local revision so
        # concurrent installs never overwrite the same metadata directory.
        self.tests_counter += 1
        suite['revision'] = f'{self.branch_id}-t{self.tests_counter:04d}'
        suite['path'] = str(self.root / 'artifacts' / 'tests' / suite['revision'] / 'suite.json')
        self.tests = suite
        self.test_merge_conflicts.discard(tid)
        self._refresh(self.tests)
        self._save_artifact(suite)
        self.consume_validator_basis(validator_role(updated['requirement_id']))
        self.flag_unconfirmed_premises()
        # An objection is settled only by a test whose code actually changed;
        # comments and formatting leave the syntax tree identical.
        code_changed = now is not None and code_shape(now['code']) != code_shape(updated['code'])
        return dict(installed=True, code_changed=code_changed)

    def delete_test(self, args):
        exists = any(t['test_id'] == args['test_id'] for t in (self.tests or {}).get('tests', []))
        if not (exists or args['test_id'] in self.test_merge_conflicts):
            raise ValueError('delete_test needs an existing owned test or an unresolved deletion conflict')
        self.test_merge_conflicts.discard(args['test_id'])
        if not exists:
            return dict(deleted=args['test_id'], retained_deletion=True)
        suite = copy.deepcopy(self.tests)
        suite["tests"] = [t for t in suite["tests"] if t["test_id"] != args["test_id"]]
        suite["cases"] = [c for c in suite["cases"] if args["test_id"] not in c["test_ids"]]
        self.tests_counter += 1
        suite["revision"] = f"{self.branch_id}-t{self.tests_counter:04d}"
        suite["path"] = str(self.root / "artifacts" / "tests" / suite["revision"] / "suite.json")
        self.tests = suite
        self._refresh(suite)
        self._save_artifact(suite)
        role = validator_role(self.test_owners[args['test_id']])
        self.consume_validator_basis(role)
        if role in self.validator_agents:
            self.validator_agents[role]['pending_work_content'] = content_key(self.pending_test_work(role))
        return dict(deleted=args["test_id"])

    def _save_artifact(self, artifact):
        directory = Path(artifact['path']).parent
        if not directory.resolve().is_relative_to(self.root.resolve()):
            directory = self.root / 'artifact_reviews' / artifact['kind'] / artifact['revision']
        save_json(directory / "metadata.json", artifact)
        self.logger.log_artifact(artifact["kind"], "artifact_written", dict(artifact, branch_id=self.branch_id),
            agent="synthesizer" if artifact["kind"] == "pipeline" else self.test_writer,
            timeline_detail=dict(branch_id=self.branch_id, revision=artifact["revision"], profile_version=self.graph.version))

    def rebind_tests(self, items, view):
        plans = []
        for args in items:
            test = next(t for t in self.tests['tests'] if t['test_id'] == args['test_id'])
            if test['requirement_id'] not in view['requirements']:
                raise ValueError('Delete or replace a test whose Requirement was removed')
            deps = dict(args, basis_ids=sorted(set(args['basis_ids']) | {test['requirement_id']}))
            metadata = self.basis_metadata(view, deps, global_basis=False, test_basis=True)
            plans.append((test, metadata))
        for test, metadata in plans:
            test.pop('rejected', None)
            test.update(metadata)
            self.test_merge_conflicts.discard(test['test_id'])
        self._refresh(self.tests)
        self._save_artifact(self.tests)
        for test, _ in plans:
            self.consume_validator_basis(validator_role(test['requirement_id']))
        self.flag_unconfirmed_premises()
        return dict(reviewed=True, applied=True, tests=[dict(test_id=test['test_id'],
            reviewed=True, needs_review=test['needs_review']) for test, _ in plans])

    def signature(self, case):
        selected = [t for t in self.tests["tests"] if t["test_id"] in case["test_ids"]]
        return content_key(dict(pipeline=self.pipeline["revision"], pipeline_content=self.pipeline["code_content"],
            pipeline_basis=self.pipeline["basis_content_key"],
            tests=[(t["test_id"], t["code_content"], t["basis_content_key"]) for t in selected], case=case))

    @staticmethod
    def _test_content(test, suite):
        if test is None:
            return None
        content = {key:test.get(key) for key in ('test_id', 'requirement_id', 'code', 'construction_content',
            'observation_content', 'basis_ids', 'target_ids', 'read_content', 'rejected')}
        content['cases'] = sorted([{key:case[key] for key in ('case_id', 'input_content', 'expected_content', 'test_ids')}
            for case in (suite or {}).get('cases', []) if test['test_id'] in case['test_ids']], key=lambda c:c['case_id'])
        return content

    def inherit_validations(self, parent):
        """Share execution artifacts, but keep mutable feedback metadata branch-local."""
        for signature, source in parent.validations.items():
            # Feedback can arrive before late main-line tests are merged.
            # Ownership comes from the actual tested artifact, never the
            # Requirements cited as context in the objection.
            for test in source['tests']:
                self.test_owners.setdefault(test['test_id'], test['requirement_id'])
            if signature not in self.validations:
                record = copy.deepcopy(source)
                record["inherited_from"] = dict(branch_id=parent.branch_id, record_path=source["record_path"],
                                               disputed=copy.deepcopy(source.get("disputed", [])),
                                               dispute_count=len(source.get("disputes", [])))
                record["record_path"] = str(self.root / "validation" / record["validation_id"] / "record.json")
                record["reviewed_versions"] = []
                self.validations[signature] = record
                self.log("validation_inherited", validation_id=record["validation_id"], signature=signature,
                         from_branch=parent.branch_id, passed=record["result"]["ok"])
            else:
                record = self.validations[signature]
                origin = record.get("inherited_from", {})
                shared = origin.get("branch_id") == parent.branch_id
                base = set(origin["disputed"]) if shared else set()
                count = origin["dispute_count"] if shared else 0
                own, incoming = set(record.get("disputed", [])), set(source.get("disputed", []))
                new_own = {t for d in record.get("disputes", [])[count:] for t in d["test_ids"]}
                new_incoming = {t for d in source.get("disputes", [])[count:] for t in d["test_ids"]}
                for field in ("disputes", "dispute_resolutions"):
                    for item in source.get(field, []):
                        if item not in record.setdefault(field, []):
                            record[field].append(copy.deepcopy(item))
                # Three-way merge: keep newly opened objections on either line,
                # but do not reopen a fork-time objection resolved on either line.
                pending = (own | incoming) - (base - own) - (base - incoming)
                record["disputed"] = sorted(pending | (own & new_own) | (incoming & new_incoming))
            save_json(Path(record["record_path"]), record)
            for dispute in source.get("disputes", []):
                pending = sorted(set(dispute["test_ids"]) & set(record.get("disputed", [])))
                if pending:
                    self.notify("validator", "test_disputed", validation_id=record["validation_id"],
                                test_ids=pending, requirement_ids=dispute["requirement_ids"],
                                focus=[f for f in dispute.get("focus", []) if f["test_id"] in pending])

    def validation_record(self, validation_id):
        r = next((r for r in self.validations.values() if r["validation_id"] == validation_id), None)
        if r is None or r["result"]["ok"]:
            failed = sorted(r["validation_id"] for r in self.validations.values() if not r["result"]["ok"])
            raise ValueError(f"{validation_id!r} is not a failed validation in this context; failed validation IDs: "
                             f"{failed or 'none'}. Copy validation_id exactly from the delivered failure feedback.")
        return r

    def test_contract_errors(self, role, view=None):
        """Expose only interface metadata for current, owned, delivered tests."""
        owned = {t['test_id']:t for t in (self.tests_for_validator(role) or {}).get('tests', [])}
        errors = []
        for record in self.validations.values():
            checks = [c for c in record['result'].get('checks', [])
                      if c.get('interface_diagnostic') and c['test_id'] in owned]
            if not checks or not self.validation_applicable(record):
                continue
            for check in checks:
                test = owned[check['test_id']]
                if view is not None:
                    # Adopted work can use premises not yet delivered to this
                    # frozen round. Its diagnostic belongs to a later handoff.
                    if (not set(test['basis_ids']) <= ProfileGraph.nodes(view).keys()
                            or not set(test['target_ids']) <= view['targets'].keys()):
                        continue
                    if ProfileGraph.content(ProfileGraph.test_basis(
                            view, test['target_ids'], test['basis_ids'])) != test['read_content']:
                        continue
                diagnostic = check['interface_diagnostic']
                if diagnostic['kind'] == 'observer_exception' and any(test['test_id'] in r['test_ids']
                        for r in record.get('dispute_resolutions', [])):
                    continue
                errors.append(dict(validation_id=record['validation_id'], test_id=test['test_id'],
                    revision=test['revision'], case_id=record['case']['case_id'],
                    diagnostic={k:diagnostic[k] for k in ('stage', 'kind', 'expected_type', 'observed_type', 'exception_type')
                                if k in diagnostic},
                    recovery=('Check build_cases, its expected result and observe in your current test code together. '
                        'Explaining the arithmetic does not fix a structure mismatch. '
                        'Keep an expected result that follows from the task knowledge; fix the faulty build_cases or observe.'
                        if diagnostic['kind'] == 'return_structure_mismatch' else
                        'Review observe against the task knowledge. An exception in observe can also come from a faulty '
                        'pipeline. If the test is right, leave it unchanged and finish; fix only an actual test '
                        "defect. Fixing the pipeline is the Synthesizer's job.")))
        return errors

    def validation_applicable(self, record):
        if record['case'].get('diagnostic_only'):
            return False
        installed = {t["test_id"]:t for t in (self.tests or {}).get("tests", [])}
        current = bool(self.pipeline and not self.pipeline["needs_review"] and self.pipeline["revision"] == record["pipeline_revision"])
        if current:
            # Reviewing unchanged source can change its task basis without a new
            # program revision. That must not revive failures from the old basis.
            current = bool(self.tests and self.signature(record["case"]) == record["signature"])
        for t in record["tests"]:
            now = installed.get(t["test_id"])
            current &= bool(now and not now["needs_review"] and now["code_content"] == t["code_content"] and now["basis_content_key"] == t["basis_content_key"])
        old_case = record["case"]
        current &= any(c["case_id"] == old_case["case_id"] and c["input_content"] == old_case["input_content"] and
                       c["expected_content"] == old_case["expected_content"] for c in (self.tests or {}).get("cases", []))
        return current

    def validation_feedback(self, record, test_ids=None):
        selected = set(test_ids) if test_ids is not None else {t["test_id"] for t in record["tests"]}
        feedback = dict(validation_id=record["validation_id"], applicable=self.validation_applicable(record),
                    dispute_resolutions=[copy.deepcopy(r) for r in record.get("dispute_resolutions", [])
                                         if selected & set(r["test_ids"])],
                    case=record["case"], result=copy.deepcopy(record["result"]),
                    observations={t["test_id"]:t["observation_content"] for t in record["tests"]
                                  if t["test_id"] in selected})
        if self.without_profiler:
            for check in feedback["result"].get("checks", []):
                check.pop("requirement_id", None)
            for resolution in feedback["dispute_resolutions"]:
                resolution.pop("requirement_ids", None)
        else:
            feedback["requirements"] = {t["requirement_id"]:self.graph.current["requirements"].get(t["requirement_id"])
                                        for t in record["tests"] if t["test_id"] in selected}
        return feedback

    def dispute_test(self, args, view):
        if set(args) != {"validation_id", "test_ids", "requirement_ids", "focus"}:
            raise ValueError("dispute_test carries only validation_id, test_ids, requirement_ids and focus references")
        record = self.validation_record(args["validation_id"])
        result = record["result"]
        if result.get("stage") == "output_schema":
            raise ValueError(f"validation {args['validation_id']} failed while checking the pipeline's output structure "
                             "(stage: output_schema), before any test observed it. That is a pipeline defect: make "
                             "transform return every target table and column of the declared schema, then finish again. "
                             "Test objections apply only after observation.")
        unknown = sorted(set(args["requirement_ids"]) - view["requirements"].keys())
        if not self.without_profiler and (not args["requirement_ids"] or unknown):
            raise ValueError(f"requirement_ids must name current Requirements in your view; unknown: {unknown or 'none given'}")
        failed = {c["test_id"] for c in result.get("checks", []) if not c["passed"]}
        if not result.get("execution_ok", False):
            # An invalid synthetic input may fail before observation. Permit
            # review of its test, while forwarding only references to Validator.
            failed.update(t["test_id"] for t in record["tests"])
        if not args["test_ids"] or not set(args["test_ids"]) <= failed:
            raise ValueError(f"test_ids must name tests that failed in validation {args['validation_id']}; "
                             f"failed tests: {sorted(failed)}")
        focus = self.dispute_focus(record, args)
        if not self.validation_applicable(record):
            if record['validation_id'] in self.round_failure_ids:
                return dict(requested=False, superseded=True, validation_id=record['validation_id'],
                            note='This failure was replaced by a newer validation while you were working. No objection was filed. '
                                 'Continue other work; the current failures arrive at the start of your next round.')
            raise ValueError(f"validation {args['validation_id']} is stale: the pipeline, the tests or their task basis "
                             "changed after it ran. Do not dispute or repair it; act only on failures listed under 'Validation failures to address'.")
        pending = sorted(set(args["test_ids"]) & set(record.get("disputed", [])))
        if pending:
            raise ValueError(f"objections to {pending} are already awaiting independent review; continue until the "
                             "Validator's resolution instead of repeating them")
        retained = {tid for r in record.get("dispute_resolutions", []) for tid in r["test_ids"]}
        cited = {self.focus_key(f) for d in record.get("disputes", []) for f in d.get("focus", [])}
        cited_requirements = {(tid, rid) for d in record.get("disputes", [])
                              for tid in d["test_ids"] for rid in d["requirement_ids"]}
        repeated = [tid for tid in args["test_ids"] if tid in retained and
                    not {self.focus_key(f) for f in focus if f["test_id"] == tid} - cited and
                    not {(tid, rid) for rid in args["requirement_ids"]} - cited_requirements]
        if repeated:
            reasons = [r["reason"] for r in record.get("dispute_resolutions", []) if set(r["test_ids"]) & set(repeated)]
            raise ValueError(f"Objections to {repeated} were already reviewed for this unchanged test and pipeline, "
                             "and the tests were kept: " + " | ".join(reasons) + ". Object again only with input or "
                             "expected cells" + ("" if self.without_profiler else " or Requirements") +
                             " not cited before" + ("" if self.without_profiler else
                              ", such as another Requirement that governs the same cells") +
                             ". Otherwise repair the pipeline according to that explanation" +
                             ("." if self.without_profiler else
                              ", or report to the Profiler when the Requirements conflict or leave the behavior undetermined."))
        # Each objection goes to the Validator that owns the test, whichever
        # Requirements the Synthesizer cites.
        owned = {}
        for tid in args["test_ids"]:
            owned.setdefault(self.test_owners[tid], []).append(tid)
        # The reviewer recomputes from the tables and expectation actually stored for this case.
        args = dict(args, focus=focus, case_tables=self.stored_case(record))
        record["disputed"] = sorted(set(record.get("disputed", [])) | set(args["test_ids"]))
        record.setdefault("disputes", []).append(copy.deepcopy(args))
        save_json(Path(record["record_path"]), record)
        # Validator receives its own fixed inputs/expectations, not candidate outputs or repair reasoning.
        self.notify("validator", "test_disputed", validation_id=args["validation_id"], test_ids=args["test_ids"],
                    focus=focus, **({} if self.without_profiler else {"requirement_ids": args["requirement_ids"]}))
        report_ids = []
        for rid, test_ids in sorted(owned.items()):
            # A retained test may be objected to again with new cells or
            # Requirements; the objection count keeps the new report ID unique.
            report_id = named_id([self.branch_id, args['validation_id'], rid, tuple(test_ids),
                                  len(record['disputes'])], 'report')
            self.reports[report_id] = dict(report_id=report_id, origin=validator_role(rid),
                recipient='synthesizer', kind='test_review', status='open',
                validation_id=args['validation_id'], test_ids=test_ids,
                requirement_ids=list(args['requirement_ids']), message='Recheck the cited failed tests independently.', replies=[])
            self.notify(validator_role(rid), 'report_received', report=copy.deepcopy(self.reports[report_id]))
            report_ids.append(report_id)
        return dict(requested=True, focus_cells=len(focus), report_ids=report_ids)

    @staticmethod
    def focus_key(item):
        return (item["test_id"], item["part"], item.get("table_id"), item.get("row"), item.get("column"))

    def stored_case(self, record):
        """A synthetic case's saved source tables and fixed expectation, as its construction receipt shows them."""
        import json
        import pandas as pd
        from method.triprep.execution import RECEIPT_ROWS, encode_rows
        from method.triprep.source_coverage import READ_OPTIONS
        case = record["case"]
        inputs = {}
        for source in self.task["source_tables"]:
            frame = pd.read_csv(Path(case["input_dir"]) / source["filename"], **READ_OPTIONS)
            inputs[source["table_id"]] = dict(rows=len(frame), sample=encode_rows(frame.head(RECEIPT_ROWS)))
        return dict(inputs=inputs, expected=json.loads(Path(case["expected_path"]).read_text(encoding="utf-8")))

    def dispute_focus(self, record, args):
        """Resolve cited cells against the disputed test's own saved input and fixed expectation."""
        import json
        import pandas as pd
        from method.triprep.execution import encode_value
        from method.triprep.source_coverage import READ_OPTIONS
        case = record["case"]
        sources = {s["table_id"]: s["filename"] for s in self.task["source_tables"]}
        resolved, seen = [], set()
        frames = {}
        expected = None
        for index, item in enumerate(args["focus"]):
            where = f"focus[{index}]"
            if item["test_id"] not in args["test_ids"]:
                raise ValueError(f"{where}.test_id must be one of the disputed test_ids {args['test_ids']}")
            if self.focus_key(item) in seen:
                raise ValueError(f"{where} repeats an earlier focus cell")
            seen.add(self.focus_key(item))
            row, column = item.get("row"), item.get("column")
            if item["part"] == "input":
                table = item.get("table_id")
                if table not in sources:
                    raise ValueError(f"{where}.table_id must be a source table ID for an input cell: {sorted(sources)}")
                if table not in frames:
                    frames[table] = pd.read_csv(Path(case["input_dir"]) / sources[table], **READ_OPTIONS)
                frame = frames[table]
                if row is None or not 0 <= row < len(frame):
                    raise ValueError(f"{where}.row must be a 0-based row position of input {table}, "
                                     f"which has {len(frame)} rows")
                if column is not None and column not in frame.columns:
                    raise ValueError(f"{where}.column must be a column of input {table}: {list(frame.columns)}")
                value = encode_value(frame.iloc[row].to_dict() if column is None else frame.iloc[row][column])
            else:
                if item.get("table_id") is not None:
                    raise ValueError(f"{where}.table_id must be null for an expected cell")
                if expected is None:
                    expected = json.loads(Path(case["expected_path"]).read_text(encoding="utf-8"))
                kind = expected["type"]
                if kind == "table":
                    if row is None or not 0 <= row < len(expected["rows"]):
                        raise ValueError(f"{where}.row must be a 0-based position among the "
                                         f"{len(expected['rows'])} expected rows")
                    if column is not None and column not in expected["columns"]:
                        raise ValueError(f"{where}.column must be an expected column: {expected['columns']}")
                    cells = dict(zip(expected["columns"], expected["rows"][row]))
                    value = dict(type="mapping", items=cells) if column is None else cells[column]
                elif kind == "mapping":
                    if row is not None or column not in expected["items"]:
                        raise ValueError(f"{where}: an expected mapping uses column as its key and row=null; "
                                         f"keys: {sorted(expected['items'])}")
                    value = expected["items"][column]
                elif kind == "sequence":
                    if column is not None or row is None or not 0 <= row < len(expected["items"]):
                        raise ValueError(f"{where}: an expected sequence uses column=null and a 0-based row "
                                         f"position below {len(expected['items'])}")
                    value = expected["items"][row]
                else:
                    if row is not None or column is not None:
                        raise ValueError(f"{where}: a scalar expectation uses row=null and column=null")
                    value = expected
            resolved.append(dict(test_id=item["test_id"], part=item["part"], table_id=item.get("table_id"),
                                 row=row, column=column, saved_value=value))
        return resolved

    @staticmethod
    def objection_content(record, test_id):
        test = next(t for t in record['tests'] if t['test_id'] == test_id)
        dispute = next(d for d in reversed(record.get('disputes', [])) if test_id in d['test_ids'])
        return dict(input_content=record['case']['input_content'],
                    expected_content=record['case'].get('expected_content'),
                    requirement_id=test['requirement_id'], observer=test['observation_content'],
                    basis=test['read_content'],
                    requirement_ids=sorted(dispute['requirement_ids']),
                    focus=[{k:v for k,v in f.items() if k != 'test_id'}
                           for f in dispute.get('focus', []) if f['test_id'] == test_id])

    def equivalent_objections(self, record, test_ids):
        contents = [self.objection_content(record, tid) for tid in test_ids if tid in record.get('disputed', [])]
        return [(other, [tid for tid in other.get('disputed', [])
                         if self.objection_content(other, tid) in contents])
                for other in self.validations.values() if other is not record]

    def group_disputes(self, disputes):
        grouped, contents = [], []
        for dispute in disputes:
            record = self.validation_record(dispute['validation_id'])
            dispute['test_ids'] = [tid for tid in dispute['test_ids'] if tid in record.get('disputed', [])]
            dispute['focus'] = [f for f in dispute.get('focus', []) if f['test_id'] in dispute['test_ids']]
            content = (self.objection_content(record, dispute['test_ids'][0])
                       if len(dispute['test_ids']) == 1 else None)
            if content is not None and content in contents:
                representative = grouped[contents.index(content)]
                representative.setdefault('equivalent_objections', []).append(
                    dict(report_id=dispute['report_id'], validation_id=dispute['validation_id'],
                         test_ids=dispute['test_ids']))
            else:
                grouped.append(dispute)
                contents.append(content)
        return grouped

    def close_objection(self, args):
        record = self.validation_record(args["validation_id"])
        requested = set(args['test_ids'])
        pending = set(record.get('disputed', []))
        closed = {tid for resolution in record.get('dispute_resolutions', []) for tid in resolution['test_ids']}
        if not args["reason"].strip() or not requested or not requested <= pending | closed:
            raise ValueError("resolve an open dispute with an independent explanation")
        if not requested & pending:
            self._settle_test_reports({(record['validation_id'], tid) for tid in requested},
                                      args.get('via'), args['reason'])
            return dict(resolved=True, already_resolved=True, test_ids=sorted(requested),
                        note='These objections were already resolved. Prior review explanations remain applicable; no failure was reactivated.')
        groups = [(record, sorted(requested & pending))] + [
            (r, tids) for r,tids in self.equivalent_objections(record, requested & pending) if tids]
        current = {t['test_id']:t for t in (self.tests or {}).get('tests', [])}
        unchanged = []
        for related, tids in groups:
            unresolved = {c['test_id'] for c in related['result'].get('checks', [])
                          if c.get('interface_diagnostic', {}).get('kind') == 'return_structure_mismatch'}
            unchanged.extend(t['test_id'] for t in related['tests'] if t['test_id'] in set(tids) & unresolved
                             and t['test_id'] in current and current[t['test_id']]['code_content'] == t['code_content']
                             and self.validation_applicable(related))
        if unchanged:
            raise ValueError('You cannot keep ' + ', '.join(unchanged) + ' unchanged: the value observe returns does not '
                             "have the structure of the expected result (see 'Test interface errors to repair'). "
                             'Explaining the business rule does not fix this. Correct build_cases, the expected result '
                             'or observe with edit_test; installing the corrected test closes the objection.')
        related_objections = []
        for related, tids in groups:
            resolution = dict(copy.deepcopy(args), validation_id=related['validation_id'], test_ids=tids)
            if related is not record:
                resolution['equivalent_to'] = args['validation_id']
                related_objections.append(dict(validation_id=related['validation_id'], test_ids=tids))
            related.setdefault('dispute_resolutions', []).append(resolution)
            related['disputed'] = sorted(set(related.get('disputed', [])) - set(tids))
            save_json(Path(related['record_path']), related)
            if self.validation_applicable(related):
                self.notify('synthesizer', 'validation_failed', validation=related)
        self._settle_test_reports({(related['validation_id'], tid) for related, tids in groups for tid in tids},
                                  args.get('via'), args['reason'])
        return dict(resolved=True, equivalent_objections=related_objections)

    def _settle_test_reports(self, pairs, via, reason):
        """Close the objection reports whose every test is settled."""
        for report in self.reports.values():
            if (report.get('kind') != 'test_review' or report.get('status') not in {'open', 'delegated'}
                    or not report.get('test_ids')):
                continue
            if {(report['validation_id'], tid) for tid in report['test_ids']} <= pairs:
                report['status'] = 'resolved'
                report['resolution'] = dict(via=via, reason=reason)
                self._detach_from_task_report(report)

    def pipeline_written(self, code):
        if self.pipeline and code != self.pipeline['code']:
            self.pipeline.update(complete=False, rejected=True, needs_review=True)

    def validation_cases(self):
        if not self.pipeline or not self.tests or self.pipeline.get('rejected'):
            return []
        ready = set(self.pipeline['ready_target_ids'])
        eligible = {t['test_id'] for t in self.tests['tests'] if not t['needs_review'] and
            t['requirement_id'] in self.pipeline.get('ready_requirement_ids',[]) and
            all(i in ready or self.graph.current['targets'][i]['table_id'] in ready for i in t['target_ids'])}
        if self.pipeline['needs_review']:
            # Diagnose only tests with premises present verbatim in the frozen
            # candidate basis. This grants neither column independence nor freshness.
            eligible &= {t['test_id'] for t in self.tests['tests'] if all(
                all(self.pipeline['read_content'][kind].get(nid) == value for nid,value in items.items())
                for kind,items in t['read_content'].items())}
        cases = [dict(copy.deepcopy(c),test_ids=[tid for tid in c['test_ids'] if tid in eligible])
                 for c in self.tests['cases'] if set(c['test_ids']) & eligible]
        if self.pipeline['needs_review']:
            for case in cases:
                case['diagnostic_only'] = True
        return cases

    def unconfirmed_premises(self, graph=None):
        """Facts adopted by the current pipeline/tests that are not established in graph."""
        g = self.graph.current if graph is None else graph
        adopters = {}
        for a in ([self.pipeline] if self.pipeline else []) + (self.tests["tests"] if self.tests else []):
            reader = ProfileGraph.test_basis if a['kind'] == 'test' else ProfileGraph.basis
            try:
                facts = reader(g, a["target_ids"], a["basis_ids"])["facts"]
            except ValueError:
                continue
            label = 'test ' + a['test_id'] if a['kind'] == 'test' else 'the pipeline'
            for fid in facts:
                if not ProfileGraph.established(g, fid):
                    adopters.setdefault(fid, []).append(label)
        return adopters

    def flag_unconfirmed_premises(self):
        """Reopen a finished profile when downstream work adopts an unconfirmed Fact."""
        if self.without_profiler or not self.profile_done:
            return
        adopters = self.unconfirmed_premises()
        if adopters:
            self.profile_done = False
            self.notify('profiler', 'downstream_premises_unconfirmed', adopted_by=adopters,
                        action='Tests or the pipeline started relying on these Facts after you had finished. Establish '
                               'each with its supporting Evidence, or revise or delete it so that the work relying on it '
                               'is reviewed; then call finish() again.')

    def submission_problems(self, cases):
        g, problems = self.graph.current, []
        self._refresh(self.tests)
        if not self.without_profiler:
            problems.extend(self.source_coverage.problems(g))
        if not self.profile_done: problems.append("Profiler has not completed verification")
        if self.graph.merge_conflicts: problems.append('Task Profile merge conflicts unresolved')
        if any(status == 'pending' for status in self.subagents.values()):
            problems.append('Profiler Subagents have not finished')
        if self.assumptions: problems.append("external answers pending")
        if self.waiting_requests or self.pending_queries or self.unmatched_requests or self.deferred_questions:
            problems.append("external requests pending")
        if self.open_task_reports(): problems.append("unanswered task reports")
        if self.graph.pending_reviews: problems.append("consistency review pending: " + ", ".join(sorted(self.graph.pending_reviews)))
        if any(r.get("disputed") for r in self.validations.values()): problems.append("test objection unresolved")
        if self.test_merge_conflicts: problems.append('test merge conflict unresolved: ' + ', '.join(sorted(self.test_merge_conflicts)))
        needed = set(g["requirements"])
        for a in ([self.pipeline] if self.pipeline else []) + (self.tests["tests"] if self.tests else []):
            try:
                reader = ProfileGraph.test_basis if a['kind'] == 'test' else ProfileGraph.basis
                needed.update(reader(g, a["target_ids"], a["basis_ids"])["facts"])
            except ValueError:
                problems.append("artifact references withdrawn content")
        pending = sorted(n for n in needed if not ProfileGraph.established(g, n))
        if pending: problems.append("unconfirmed task knowledge: " + ", ".join(pending))
        if not self.pipeline or not self.pipeline["complete"] or self.pipeline["needs_review"]: problems.append("current complete pipeline missing")
        if not self.tests or self.tests["needs_review"]: problems.append("current tests missing")
        covered = {t["requirement_id"] for t in (self.tests or {}).get("tests", [])}
        requirements_needing_tests = set(g["requirements"]) - self.framework_requirement_ids()
        unlinked = sorted(rid for rid in requirements_needing_tests
                          if not any(e.get('kind') == 'directed'
                                     and e.get('source') == rid
                                     and e.get('target') in g['targets']
                                     for e in g['edges'].values()))
        if unlinked:
            problems.append("Requirements without Target edges: " + ", ".join(unlinked))
        missing_tests = sorted((requirements_needing_tests - set(unlinked)) - covered)
        if missing_tests:
            problems.append("No test yet" if self.without_profiler else
                            "Requirements without tests: " + ", ".join(missing_tests))
        for case in cases:
            record = self.validations.get(self.signature(case))
            if not record or not record["result"]["ok"] or record.get("disputed"):
                schema_error = record and record["result"].get("stage") == "output_schema"
                problems.append(("complete target schema not satisfied: " if schema_error else "validation not passed: ")
                                + case["case_id"])
        return problems

    def begin_round(self, role):
        raw = self.graph.read() if role == "profiler" else self.graph.working()
        self.round_sources[role] = copy.deepcopy(raw)
        view = self._work_view(role, raw)
        self.round_views[role] = view
        # This newly delivered snapshot has already consumed the watched
        # premises. Do not notify the role again for the same content while
        # it is reviewing this round's changes.
        self.consume_validator_basis(role)
        payload = self.agent_view(role, view)
        if role == 'synthesizer':
            self.round_failure_ids = {r['validation_id'] for r in payload['active_failures']}
        previous = self.delivered_profiles[role]
        if previous is not None and self.without_profiler:
            # The basis never changes without a Profiler, so nothing about it
            # is re-delivered after the first round.
            payload.pop("task_information", None)
        elif previous is not None:
            # The first round carries the complete role view.  Subsequent
            # rounds carry only the structural diff; the session memory and
            # compression checkpoint already retain the last complete view,
            # avoiding redundant context growth across rounds.
            payload.pop("profile", None)
            payload["profile_diff"] = ProfileGraph.diff(previous, view, current=raw)
            if role == "profiler":
                payload["verification"] = dict(statuses={n:node["status"] for n,node in ProfileGraph.nodes(view).items()},pending_reviews=sorted(self.graph.pending_reviews))
        if role_kind(role) == self.test_writer and self.tests:
            payload["affected_test_ids"] = [t["test_id"] for t in self.tests_for_validator(role)["tests"] if t["needs_review"]]
        if role_kind(role) == self.test_writer:
            payload['test_merge_conflict_ids'] = sorted(tid for tid in self.test_merge_conflicts
                if role == self.test_writer or self.test_owners.get(tid) == self.validator_agents[role]['requirement_id'])
        if role == 'profiler':
            payload['profile_conflicts'] = self.graph.conflict_details()
            payload['decision_scopes'] = [dict(requirement_id=rid,
                target_ids=sorted({e['target'] for e in raw['edges'].values() if e['source']==rid and e['target'] in raw['targets']}))
                for rid in raw['requirements'] if rid not in self.framework_requirement_ids()]
        self.delivered_profiles[role] = copy.deepcopy(view)
        self.log("message_batch_delivered", role=role, event_count=len(payload["events"]), delivered_version=view["version"])
        return payload

    def pending_test_work(self, role, view=None):
        rid = self.validator_agents[role]['requirement_id'] if role in self.validator_agents else None
        tests = (self.tests_for_validator(role, view) or {}).get('tests', [])
        conflicts = sorted(tid for tid in self.test_merge_conflicts if rid is None or self.test_owners.get(tid)==rid)
        # A delegated objection waits for the Profiler, not for this writer.
        delegated = {(r['validation_id'], tid) for r in self.reports.values()
                     if r['kind'] == 'test_review' and r['status'] == 'delegated' for tid in r['test_ids']}
        disputes = [dict(validation_id=r['validation_id'], test_ids=sorted(tid for tid in r.get('disputed', [])
                    if (rid is None or self.test_owners.get(tid)==rid) and (r['validation_id'], tid) not in delegated))
                    for r in self.validations.values() if r.get('disputed')]
        disputes = [d for d in disputes if d['test_ids']]
        graph = self.graph.working() if view is None else view
        missing = sorted(({rid} if rid else set(graph['requirements']) - self.framework_requirement_ids()) -
                         {t['requirement_id'] for t in tests})
        # An observer exception can come from a faulty pipeline, so a correct
        # test may stay unchanged; only a structure mismatch is test work.
        result = dict(affected_tests=[dict(test_id=t['test_id'])
                                      for t in tests if t['needs_review']],
                      uncovered_requirement_ids=[] if self.without_profiler else missing,
                      test_merge_conflict_ids=conflicts, pending_objections=disputes,
                      test_contract_errors=[e for e in self.test_contract_errors(role, view)
                                            if e['diagnostic']['kind'] == 'return_structure_mismatch'])
        if self.without_profiler and not tests:
            result['missing_tests'] = 'Write at least one test with write_tests before finishing.'
        return result

    def _event_is_deliverable(self, role, event):
        """Return whether a queued notice represents new work for this role."""
        kind = event.get('event')
        if kind == 'profile_changed':
            # One Task Profile, so a change is always news.
            if self.unversioned:
                return True
            held = self.delivered_profiles.get(role)
            version = event.get('profile_version')
            if version is None:
                version = self.graph.working().get('version', -1)
            return held is None or version > held.get('version', -1)
        if kind == 'validation_diagnostic':
            record = event.get('validation')
            if not record or not self.pipeline or not self.pipeline.get('needs_review'):
                return False
            return any(case == record.get('case') and self.signature(case) == record.get('signature')
                       for case in self.validation_cases())
        if kind == 'validation_failed':
            record = event.get('validation')
            return bool(record and not record.get('disputed') and self.validation_feedback(record)['applicable'])
        if kind == 'test_contract_error':
            return any(e['validation_id'] == event.get('validation_id')
                       for e in self.test_contract_errors(role))
        if kind == 'test_work_remaining':
            return any(self.pending_test_work(role).values())
        if kind == 'report_received':
            report = event.get('report') or {}
            item = self.reports.get(report.get('report_id'))
            return bool(item and item.get('status') == 'open')
        return True

    def end_round(self, role):
        round_version = ((self.round_views.get(role) or {}).get('version')
                         if isinstance(self.round_views.get(role), dict) else None)
        if round_version is None:
            round_version = self.graph.version
        if role in self.validator_agents and any(t['requirement_id'] == self.validator_agents[role]['requirement_id']
                for t in (self.tests or {}).get('tests', [])):
            item = self.validator_agents[role]
            item.update(basis_ids=[], target_ids=[])
            self.consume_validator_basis(role)
        if role == 'synthesizer':
            self.round_failure_ids.clear()
        self.prune_events(role)
        # Do not immediately wake a downstream role for notices that its next
        # context would discard as stale or inapplicable.  Real validation
        # failures and profile changes remain queued and wake it when useful.
        self.events[role] = [event for event in self.events[role]
                             if self._event_is_deliverable(role, event)]
        self.round_views[role] = None
        self.round_sources[role] = None
        self.awake[role] = bool(self.events[role])
        self.log("round_finished", role=role, pending_messages=len(self.events[role]),
                 profile_version=round_version)

    def prune_events(self, role):
        """Discard consumed notices, retaining their authoritative ledgers."""
        def pending(event):
            if event['event'] == 'test_contract_error':
                return any(e['validation_id'] == event['validation_id'] for e in self.test_contract_errors(role))
            if event['event'] == 'test_disputed':
                record = next(r for r in self.validations.values() if r['validation_id']==event['validation_id'])
                ids = set(record.get('disputed', []))
                event['test_ids'] = [tid for tid in event['test_ids'] if tid in ids and
                    (role not in self.validator_agents or self.test_owners.get(tid)==self.validator_agents[role]['requirement_id'])]
                return bool(event['test_ids'])
            if event['event'] == 'test_work_remaining':
                work = self.pending_test_work(role)
                event.update(work)
                return any(work.values())
            if event['event'] == 'report_received':
                return self.reports[event['report']['report_id']]['status'] == 'open'
            # A downstream role receives report replies only at its next
            # finish() boundary.  Keep the receipt in the inbox until
            # agent_view() consumes it; dropping it here loses replies that
            # arrive while Synthesizer/Validator is still in its frozen
            # round.
            if event['event'] == 'report_replied':
                return True
            if event['event'] == 'report_resolved_by_profile':
                # Retain the resolution notice until it is delivered to the sender.
                return True
            if role == 'profiler' and event['event'] == 'task_review_remaining':
                return not self.profile_done
            if role == 'profiler' and event['event'] == 'downstream_premises_unconfirmed':
                event['adopted_by'] = self.unconfirmed_premises()
                return bool(event['adopted_by'])
            return True
        self.events[role] = [event for event in self.events[role] if pending(event)]

    def _deliver_notice(self, role, event):
        event = copy.deepcopy(event)
        if '_delivery_id' in event:
            self.communication_seen.setdefault(role, set()).add(event.pop('_delivery_id'))
        return event

    def execution_receipts(self, role):
        """Own executions can arrive without advancing the frozen task basis."""
        kinds = {'query_completed', 'execution_cancelled', 'inherited_files_received'}
        ready = [event for event in self.events[role] if event['event'] in kinds]
        self.events[role] = [event for event in self.events[role] if event['event'] not in kinds]
        return [self._deliver_notice(role, event) for event in ready]

    def task_information(self):
        """The whole basis of a run without a Profiler, as delivered prose."""
        return ('Task knowledge is the first message, under the heading Task: the user instruction, the source '
                'tables with their sample rows, and the target schemas.')

    def agent_view(self, role, view=None):
        g = self._work_view(role, view if view is not None else
                            (self.graph.read() if role == "profiler" else self.graph.working()))
        self.prune_events(role)
        events = self.events[role]
        self.events[role] = []
        delivered = []
        for event in events:
            if '_delivery_id' in event:
                event=self._deliver_notice(role, event)
            if event['event'] == 'validation_diagnostic':
                record = event['validation']
                candidates = self.validation_cases()
                if (not self.pipeline or not self.pipeline['needs_review'] or
                        not any(case == record['case'] and self.signature(case) == record['signature'] for case in candidates)):
                    continue
                event = dict(event='validation_diagnostic', validation_id=record['validation_id'],
                    pipeline_revision=record['pipeline_revision'], case=record['case'], result=record['result'],
                    note=('How your unchanged pipeline fares on a test. It is only a hint: it is not a validation and '
                          'cannot be disputed.' if self.without_profiler else
                          'How your unchanged pipeline fares on a test whose task knowledge did not change. It is only '
                          'a hint: it is not a validation and cannot be disputed. Review the pipeline against the '
                          'changed task knowledge and call finish again.'))
            if event["event"] == "validation_failed":
                feedback = self.validation_feedback(event["validation"])
                if not feedback["applicable"] or event["validation"].get("disputed"):
                    continue
                event = dict(event="validation_failed", validation=feedback)
            delivered.append(event)
        # Without a Profiler there is no Task Profile to deliver.  The task
        # description, the source sample and the target schemas are the whole
        # basis, and notices avoid Requirement wording the role cannot resolve.
        if self.without_profiler:
            for event in delivered:
                event['plain'] = True
        result = (dict(task_information=self.task_information(), events=delivered)
                  if self.without_profiler else dict(profile=g, events=delivered))
        if role == "profiler":
            result['reports'] = [copy.deepcopy(r) for r in self.reports.values() if r['kind']=='task']
            # Without a user, only source queries can be awaited.
            result['pending_external' if self.task['user_available'] else 'pending_source_queries'] = (
                list(self.waiting_requests) + sorted(self.pending_queries))
            result.update(profile_done=self.profile_done, source_coverage=self.source_coverage.feedback(g))
        elif role == "synthesizer":
            result["pipeline"] = copy.deepcopy(self.pipeline)
            # Finalization decides whether finish must list every semantic
            # Requirement; without a Profiler every finish must.
            if not self.without_profiler:
                result["profiler_finalized"] = self.profile_done
            result["active_failures"] = [self.validation_feedback(r) for r in self.validations.values()
                                         if not r["result"]["ok"] and not r.get("disputed") and self.validation_feedback(r)["applicable"]
                                         ]
        if role_kind(role) == self.test_writer:
            owned = self.tests_for_validator(role)
            # Make an empty first inventory explicit.  A missing value is
            # ambiguous to the model and encourages a redundant read_test
            # call even though this work batch already contains the complete
            # profile and basis needed to start writing tests.
            if owned is None:
                owned = dict(kind='tests', tests=[], cases=[], needs_review=False)
                if not self.unversioned:
                    owned['profile_version'] = g['version']
            all_requirements = ({self.validator_agents[role]['requirement_id']} if role in self.validator_agents else
                                set(g["requirements"]) - self.framework_requirement_ids())
            uncovered = sorted(all_requirements - {t["requirement_id"] for t in (owned or {}).get("tests", [])})
            affected = [t for t in (owned or {}).get("tests", []) if t["needs_review"]]
            if self.without_profiler:
                # The test's owner is framework bookkeeping in this mode.
                for test in (owned or {}).get('tests', []):
                    test.pop('requirement_id', None)
            # Each open objection is listed in full, with the report_id that reply()
            # names; an objection passed to the Profiler is no longer this writer's work.
            result.update(tests=owned,
                          test_contract_errors=self.test_contract_errors(role, g),
                          affected_test_ids=[t["test_id"] for t in affected],
                          pending_disputes=self.open_objections(role))
            if not self.without_profiler:
                result['uncovered_requirement_ids'] = uncovered
            if role in self.validator_agents and not self.without_profiler:
                result['requirement_id'] = self.validator_agents[role]['requirement_id']
            if self.without_profiler:
                # Keep an empty test inventory even without a Requirement field;
                # the Validator must see that it has no tests yet.
                result['_keep_tests'] = True
            # The list carries each objection; its notice only announces it, and an
            # equivalent objection is settled with the one it is listed under.
            equivalent = {e['report_id'] for group in result['pending_disputes']
                          for e in group.get('equivalent_objections', [])}
            result['events'] = [e for e in result['events'] if e['event'] != 'test_disputed' and not
                                (e['event'] == 'report_received' and e['report']['report_id'] in equivalent)]
        return result

    def _work_view(self, role, view):
        if role == "profiler":
            return ProfileGraph.profiler_view(view)
        if role in self.validator_agents:
            item = self.validator_agents[role]
            tests = [t for t in (self.tests or {}).get('tests', []) if t['requirement_id'] == item['requirement_id']]
            # An open objection carries Requirement references; its reviewer reads them as task knowledge.
            cited = {rid for r in self.validations.values() for d in r.get('disputes', [])
                     if any(tid in r.get('disputed', []) and self.test_owners.get(tid) == item['requirement_id']
                            for tid in d['test_ids'])
                     for rid in d['requirement_ids']}
            # Include all Requirements constraining the same target scope from
            # the first round so a fresh Validator sees sibling rules immediately.
            direct_targets = {e['target'] for e in view['edges'].values()
                              if e.get('kind') == 'directed' and e.get('source') == item['requirement_id']
                              and e.get('target') in view['targets']}
            related = {e['source'] for e in view['edges'].values()
                       if e.get('kind') == 'directed'
                       and e.get('target') in (set(item['target_ids']) | direct_targets |
                                               {i for t in tests for i in t['target_ids']})
                       and e.get('source') in view['requirements']}
            ids = ({item['requirement_id']} | set(item['basis_ids']) | cited | related |
                   {i for t in tests for i in t['basis_ids']}) & ProfileGraph.nodes(view).keys()
            targets = (set(item['target_ids']) | direct_targets |
                       {i for t in tests for i in t['target_ids']}) & view['targets'].keys()
            result = ProfileGraph.test_basis(view, sorted(targets), sorted(ids))
            # All declared target types are readable; unrelated semantic rules
            # are brought in only by explicit premise reads.
            result['targets'].update(copy.deepcopy(view['targets']))
            schema = ProfileGraph.ancestor_view(view, self.framework_requirement_ids())
            for kind in ('requirements','evidence','edges'):
                result[kind].update(schema[kind])
            selected=set(ProfileGraph.nodes(result)) | set(result['targets']) | set(result['evidence'])
            result['edges']={eid:copy.deepcopy(e) for eid,e in view['edges'].items()
                             if {e['source'],e['target']}<=selected}
        elif role == "synthesizer":
            work_ids = set(view["requirements"]) | set(view["targets"])
            if self.pipeline:
                work_ids.update(self.pipeline['basis_ids'])
            if self.without_validator and self.tests:
                for test in self.tests['tests']:
                    work_ids.update(test['basis_ids'])
        else:
            raise ValueError('Unknown working role: ' + role)
        # Schema requirements are readable construction constraints. Their
        # exclusion is from test obligations, not from the content basis.
        if role not in self.validator_agents:
            result = ProfileGraph.ancestor_view(view, work_ids)
        # Discovery is independent of semantic F->R edges. Only explicitly
        # adopted premises enter an artifact's content basis.
        if role not in self.validator_agents:
            result['fact_catalog'] = copy.deepcopy(view.get('fact_catalog', {fid: dict(subject=f['subject'], text=f['text'],read_path=node_read_path(fid),
                **(dict(source_scope=dict(table_id=f['table'],columns=list(f['columns']))) if f.get('type')=='format' else {}))
                for fid, f in view['facts'].items()}))
        for node in ProfileGraph.nodes(result).values():
            node.pop('status', None)
        return result

    def test_scope(self, role, view):
        """Premises and targets a test artifact actually depends on.

        A per-Requirement Validator owns one rule: its own Requirement, the
        premises it adopted and its own target scope. The joint writer owns
        the whole pipeline scope.
        """
        if role in self.validator_agents:
            item = self.validator_agents[role]
            direct_targets = {e['target'] for e in view['edges'].values()
                              if e.get('kind') == 'directed' and e.get('source') == item['requirement_id']
                              and e.get('target') in view['targets']}
            targets = sorted((set(item['target_ids']) | direct_targets) & view['targets'].keys())
            # Sibling rules on the same target scope (rounding, ordering, row
            # coverage) are delivered from the first round; a change to one of
            # them must bring the tests that observe those targets back for
            # review.
            related = {e['source'] for e in view['edges'].values()
                       if e.get('kind') == 'directed' and e.get('target') in targets
                       and e.get('source') in view['requirements']}
            basis = sorted(set(item['basis_ids']) | {item['requirement_id']} | related)
            return basis, targets
        return sorted(ProfileGraph.nodes(view)), sorted(view['targets'])

    def read_basis(self, role, view, target_ids, basis_ids):
        """Expand a role's induced view from its frozen public version."""
        source = (self.round_sources[role] if role != 'profiler' and self.round_sources[role] is not None else view)
        reader = ProfileGraph.test_basis if role in self.validator_agents or role == 'validator' else ProfileGraph.basis
        result = reader(source, target_ids, basis_ids)
        if role != 'profiler':
            for node in ProfileGraph.nodes(result).values(): node.pop('status',None)
            for kind in ('facts', 'requirements', 'targets', 'evidence', 'edges'):
                view[kind].update(copy.deepcopy(result[kind]))
        if role in self.validator_agents:
            item = self.validator_agents[role]
            item['basis_ids'] = sorted(set(item['basis_ids']) | set(basis_ids))
            item['target_ids'] = sorted(set(item['target_ids']) | set(target_ids))
            item['watched_content'] = self.validator_basis(role, source)
        return result
