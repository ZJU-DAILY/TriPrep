"""Online dependency scheduling, version review and actual speculative execution."""

from __future__ import annotations
from runtime.content import content_key, named_id

import copy
import csv
import json
import shutil
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from method.triprep import profiler, synthesizer, validator
from method.triprep.common import AgentSession, parse_tool_calls
from method.triprep.tool_schema import normalize_arguments
from method.triprep.context import fit_source_preview, load_token_counter, render_tool_feedback
from method.triprep.execution import ExecutionRunner
from method.triprep.profile_graph import ProfileGraph, save_json
from method.triprep.state import CollaborationState
from method.triprep.source_coverage import SourceCoverage
from method.triprep.cancellation import BranchCancellation
from method.triprep.subagents import ProfilerSubagents
from method.triprep.workspaces import AgentWorkspaces
from method.triprep.source_sql import build_database
from method.triprep.requirement_validators import RequirementValidators, role_kind
from method.triprep.task_data import agent_task
from method.triprep.prompts import load_role_prompt
from method.triprep.tool_help import with_guide, without_profiler_tools
from runtime.errors import MethodFailure, SimulatorFailure


TOOLS = {"profiler": profiler.TOOLS, "synthesizer": synthesizer.TOOLS, "validator": validator.TOOLS}


def execution_group(role):
    """One Agent acts at a time in serial collaboration; its own helpers stay parallel."""

    kind = role_kind(role)
    if kind == "profiler" or role.startswith("profiler/"):
        return "profiler"
    if kind in {"synthesizer", "validator"}:
        return kind
    return "framework"


@dataclass
class Work:
    work_id: str
    state: CollaborationState
    role: str
    kind: str
    pool: str
    fn: object
    version: int
    dependency_ids: list = field(default_factory=list)
    queued_at: float = field(default_factory=time.monotonic)
    started_at: float | None = None
    future: object = None
    prepare: object = None
    consumers: list = field(default_factory=list)
    cancellation: object = field(default_factory=BranchCancellation)
    response_session: object = None
    response_snapshot: object = None
    request_id: str | None = None


class ExecutionScheduler:
    def __init__(self, task, client, config, logger):
        self.task, self.client, self.config, self.logger = task, client, copy.deepcopy(config), logger
        self.data = task.get()
        self.inputs = task.workspace() / "inputs"
        self.database = task.workspace() / 'sources.duckdb'
        self.source_metadata = {}
        self.database_ready = False
        self.workspaces = AgentWorkspaces()
        self.query_pending = {}
        self.query_jobs = {}
        self.source_identity = 'case-sources'
        self.runner = ExecutionRunner(self.data, self.inputs, config["tools"], self.source_identity)
        self.settings = dict(config["scheduler"])
        self.profiler_settings = dict(config["profiler"])
        self.ablation = dict(config["ablation"])
        if not self.settings["enabled"]:
            self.settings.update(concurrency=False, prediction=False)
        if self.ablation["without_profiler"]:
            self.settings["prediction"] = False
        self.tools = {role: list(items) for role, items in TOOLS.items()}
        if self.ablation["without_validator"]:
            self.tools["synthesizer"] = [t for t in synthesizer.TOOLS if t["function"]["name"] != "dispute_test"]
            for item in validator.TOOLS:
                name = item["function"]["name"]
                if name in {"write_tests", "edit_test", "delete_test", 'read_test'}:
                    self.tools["synthesizer"].append(validator.joint_writer_tool(item))
        self.tools['synthesizer'].append(synthesizer.FILE_READ)
        # Without a Profiler every round end is the strict claim; the joint
        # writer also confirms its unchanged tests.
        if self.ablation['without_profiler']:
            finish_guide = ('joint_finish_without_profiler' if self.ablation['without_validator']
                            else 'synthesizer_finish_without_profiler')
        elif self.ablation['without_validator']:
            finish_guide = 'joint_finish'
        else:
            finish_guide = None
        if finish_guide:
            self.tools['synthesizer'] = [with_guide(t, finish_guide) if t['function']['name'] == 'finish' else t
                                         for t in self.tools['synthesizer']]
        if self.ablation['without_profiler']:
            self.tools['synthesizer'] = [t for t in self.tools['synthesizer'] if t['function']['name']!='report']
            self.tools['validator'] = [t for t in self.tools['validator'] if t['function']['name']!='report']
            joint = self.ablation['without_validator']
            self.tools['synthesizer'] = without_profiler_tools(self.tools['synthesizer'], joint=joint)
            self.tools['validator'] = without_profiler_tools(
                self.tools['validator'], finish_guide='validator_finish_without_profiler')
        logger.log_state("scheduler_configured", dict(configured=config["scheduler"], effective=self.settings))
        self.serial = not self.settings["concurrency"]
        if self.serial:
            # One Task Profile: an edit publishes no version and returns no number.
            self.tools['profiler'] = [with_guide(t, 'profile_edit_serial')
                                      if t['function']['name'] == 'edit' else t
                                      for t in self.tools['profiler']]
        self.limits = dict(llm=self.settings["llm_workers"], execution=self.settings["execution_workers"], external=1)
        self.pools = {k: ThreadPoolExecutor(max_workers=n, thread_name_prefix=f"triprep-{k}") for k, n in self.limits.items()}
        self.queues = {k: deque() for k in self.pools}
        self.running = {}
        self.states = {}
        self.subagents = ProfilerSubagents(self)
        self.requirement_validators = RequirementValidators(self)
        self.successors = {}
        self.confirmed_assumptions = set()
        self.sessions = {}
        tokenizer = config["model"]["tokenizer"]
        self.token_counter = None if tokenizer == "reported_usage" else load_token_counter(tokenizer)
        self.busy = set()
        self.tool_batches = {}
        self.requests = {}
        self.validation_pending = set()
        self.reminders = {}
        self.counter = 0
        self.start_lock = threading.Lock()
        self.wakeup = threading.Event()
        self.source_columns = {}
        main = CollaborationState(task.workspace(), self.data, logger, serial=self.serial, **self.ablation)
        self.states["main"] = main
        main.graph.add_evidence("instruction", self.data["instruction"], "task.instruction", dict(coverage="task"))
        target_schema_evidence = main.graph.add_evidence(
            "target_schema", self.data["target_schemas"], "task.target_schemas",
            dict(coverage="declared_schema"))
        main.graph.bootstrap_schema_requirements(self.data, target_schema_evidence)
        source_manifest = {}
        preview_rows = self.profiler_settings["source_preview_rows"]
        csv_limit = min(sys.maxsize, 2**31 - 1)
        if csv.field_size_limit() < csv_limit:
            csv.field_size_limit(csv_limit)
        for source in self.data["source_tables"]:
            path = self.inputs / source["filename"]
            with path.open(encoding="utf-8-sig", newline="") as handle:
                reader = csv.reader(handle)
                columns = next(reader, None)
                if not columns:
                    raise ValueError(f"Source CSV has no header row: {source['filename']}")
                preview = []
                for row in reader:
                    values = list(row[:len(columns)]) + [''] * max(0, len(columns) - len(row))
                    preview.append(dict(zip(columns, values)))
                    if len(preview) >= preview_rows:
                        break
            preview = fit_source_preview(preview, self.config['tools']['max_result_chars'], source['table_id'])
            # Count data rows with the same parser and options as every execution.
            row_column = '_row_id'
            while row_column in columns:row_column += '_'
            self.source_metadata[source['table_id']] = dict(columns=columns, rows=None, row_column=row_column,
                                                            preview=preview, preview_rows=len(preview))
            source_manifest[source['table_id']] = dict(columns=columns, rows=None)
            self.source_columns[source["table_id"]] = columns
            main.graph.add_evidence("source_schema", dict(columns=columns, storage_type="string", empty_cell=""),
                                    source, dict(table_id=source["table_id"], coverage="header"))
        # v0 is the complete system-created task profile: instruction,
        # schemas, source declarations and schema Requirements.  It is
        # delivered only to the initial Profiler round; downstream roles are
        # awakened only by the Profiler's first semantic edit, which publishes v1.
        main.graph.initialize_version_zero()
        main.source_coverage = SourceCoverage(source_manifest)
        self._sessions(main)
        if self.ablation["without_profiler"]:
            self._public_task(main)
        self.database_cancellation = BranchCancellation()
        self.database_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='triprep-source-init')
        self.database_started = time.monotonic()
        self.database_future = None
        # Only the Profiler and its Subagents read the source tables, so a run
        # without a Profiler needs no source database and waits for nothing.
        if self.ablation["without_profiler"]:
            self.database_ready = True
        else:
            logger.log_state('source_database_started', dict(table_count=len(self.data['source_tables'])))
            self.database_future = self.database_pool.submit(build_database, self.database, self.inputs,
                self.data['source_tables'], cancellation=self.database_cancellation)
            self.database_future.add_done_callback(lambda _: self.wakeup.set())

    def _settle_database(self):
        if self.database_ready or not self.database_future.done():return
        metadata = self.database_future.result()
        # The import reports row counts only; keep the sample read at startup so
        # roles created later still receive the same preview.
        for table, source in metadata.items():
            source['preview'] = self.source_metadata.get(table, {}).get('preview', [])
            source['preview_rows'] = len(source['preview'])
        self.source_metadata = metadata
        self.database_ready = True
        for state in self.states.values():
            for table, source in state.source_coverage.manifest.items():
                source['rows'] = self.source_metadata[table]['rows']
            if state.active and not state.without_profiler:
                state.notify('profiler', 'source_inventory_ready',
                    tables={table:dict(rows=data['rows']) for table,data in self.source_metadata.items()})
        self.logger.log_state('source_database_finished',
            dict(duration_ms=int((time.monotonic()-self.database_started)*1000),
                 rows=sum(t['rows'] for t in self.source_metadata.values())))

    def _public_task(self, state):
        # Preserve the public instruction verbatim; no substitute Profiler or
        # semantic extraction call supplies additional task knowledge.
        eid = next(k for k, e in state.graph.current["evidence"].items() if e["kind"] == "instruction")
        rid = state.instruction_scope
        edges = [dict(id="public-instruction-evidence", source=eid, target=rid,
                      kind="directed", description="Verbatim public instruction")]
        edges.extend(dict(id=named_id(tid, 'public-target-' + tid), source=rid, target=tid,
                          kind="directed", description="Public instruction applies to this target")
                     for tid in state.graph.current["targets"])
        graph=state.graph.read()
        graph['requirements'][rid]=dict(id=rid,subject='Public task',text=self.data['instruction'],status='established')
        graph['edges'].update({e['id']:e for e in edges})
        state.graph.install(graph)
        state.graph.save_version('Expose verbatim public instruction without Profiler')
        state.profile_started = True
        state.profile_changed()
        for role in state.roles:
            state.awake[role] = True

    def sample_metadata(self):
        """Source sample only: a run without a Profiler cannot query or count rows."""
        return {table: dict(preview=source.get('preview') or [], preview_rows=source.get('preview_rows', 0))
                for table, source in self.source_metadata.items()}

    def _sessions(self, state, parent=None):
        for role in state.roles:
            if role == "validator":
                continue
            if parent is not None:
                session = self.sessions[(parent.branch_id, role)].fork(self.logger.agent(role, state.branch_id))
                self.sessions[(state.branch_id, role)] = session
                state.delivered_profiles[role] = copy.deepcopy(session.memory.profile)
                continue
            prompt = load_role_prompt(
                role,
                idle_limit=self.settings['max_idle_reminders'],
                without_profiler=state.without_profiler,
                without_validator=state.without_validator,
                serial=self.serial,
            )
            self.sessions[(state.branch_id, role)] = AgentSession(
                prompt, agent_task(self.data, source_columns=self.source_columns, source_file_access=False,
                             source_metadata=(self.sample_metadata() if state.without_profiler else self.source_metadata)
                             if role == 'profiler' or state.without_profiler else {}),
                self.logger.agent(role, state.branch_id), self.token_counter,
                prefix_key=str(self.data['task_id']) + ':' + {'profiler':'p', 'synthesizer':'s'}[role],
                max_result_chars=self.config['tools']['max_result_chars'])

    def _agent_logger(self, state, role):
        return (self.requirement_validators.logger(state, role) if role in state.validator_agents
                else self.logger.agent(role, state.branch_id))

    @staticmethod
    def _role_cancellation(state, role):
        return (state.validator_agents[role]['cancellation'] if role in state.validator_agents else state.cancellation)

    def resolve(self, branch_id):
        while branch_id in self.successors:
            branch_id = self.successors[branch_id]
        return self.states[branch_id]

    def enqueue(self, state, role, kind, pool, fn, callback, *, version=None, dependencies=()):
        self.counter += 1
        work = Work(f"work-{self.counter:06d}", state, role, kind, pool, fn,
                    state.graph.version if version is None else version, list(dependencies))
        self._add_consumer(work, state, role, callback)
        self.queues[pool].append(work)
        state.log("work_ready", work_id=work.work_id, role=role, kind=kind, resource=pool,
                  read_version=work.version, dependency_ids=work.dependency_ids,
                  ready_monotonic=work.queued_at)
        return work

    def _consumer_live(self, consumer):
        state, role = consumer['state'], consumer['role']
        return (not consumer['released'] and state.active and
                (role not in state.validator_agents or
                 not state.validator_agents[role]['removed'] and
                 consumer['generation'] == state.validator_agents[role]['generation']))

    def _add_consumer(self, work, state, role, callback, *, fork=None, retire=None):
        consumer = dict(state=state, role=role, callback=callback, fork=fork, retire=retire,
                        generation=state.validator_agents.get(role, {}).get('generation'), released=False)
        token = (self.subagents.jobs[role.split('/', 1)[1]]['cancellation']
                 if role.startswith('profiler/') else self._role_cancellation(state, role))
        def release():
            consumer['released'] = True
            if not any(self._consumer_live(c) for c in work.consumers):
                work.cancellation.cancel()
        consumer.update(owner_token=token, release=release)
        work.consumers.append(consumer)
        token.register(release)
        return consumer

    def _release_work(self, work):
        for consumer in work.consumers:
            consumer['owner_token'].unregister(consumer['release'], wait=False)

    def _share_work(self, work, source, branch, role):
        if source['fork'] is None:
            raise RuntimeError('No fork completion handler for ' + work.kind)
        consumer = source['fork'](branch, role)
        branch.log('work_shared', work_id=work.work_id, role=role, kind=work.kind,
                   origin_branch=work.state.branch_id, read_version=work.version)
        return consumer

    def _inherit_role_work(self, parent, branch, role):
        source_key, key = (parent.branch_id, role), (branch.branch_id, role)
        batch = self.tool_batches.get(source_key)
        if batch is not None:
            branch.round_views[role]=copy.deepcopy(parent.round_views[role])
            branch.round_sources[role]=copy.deepcopy(parent.round_sources[role])
            session = self.sessions[source_key].fork(self._agent_logger(branch, role), pending_tools=True)
            self.sessions[key] = session
            cloned = self._relocate({k:v for k,v in batch.items() if k != 'session'},parent.root,branch.root)
            cloned.update(session=session, pumping=False)
            self.tool_batches[key] = cloned
            self.busy.add(key)
        for work in list(self.running.values()):
            for source in list(work.consumers):
                if (source['state'] is parent and source['role'] == role and self._consumer_live(source)
                        and work.kind in ('reasoning', 'test_construction')):
                    branch.round_views[role] = copy.deepcopy(parent.round_views[role])
                    branch.round_sources[role] = copy.deepcopy(parent.round_sources[role])
                    self._share_work(work, source, branch, role)
        if batch is not None:
            # Queued constructions have not started and belong to each branch separately.
            for work in list(self.queues['execution']):
                source = next((c for c in work.consumers if c['state'] is parent and c['role'] == role), None)
                if source and work.kind == 'test_construction':
                    work.copy_queued(branch, role)

    def retire_execution(self, work):
        """A discarded execution must not remain in a restored role's inbox."""
        if work.role.startswith('profiler/'):
            self.subagents.execution_discarded(work.role.split('/', 1)[1], work.state)
        for consumer in work.consumers:
            if consumer['retire'] is not None:
                consumer['retire']()
        self._release_work(work)

    def _run_work(self, work):
        work.started_at = time.monotonic()
        with self.start_lock:
            if work.state.waited_request_id and work.state.first_work_started is None:
                work.state.first_work_started = work.started_at
                request = self.requests[work.state.waited_request_id]
                sent = request["work"].started_at if request["work"] else None
                work.state.log("branch_started", request_id=work.state.waited_request_id, work_id=work.work_id,
                               started_monotonic=work.started_at,
                               start_delay_ms=round(max(0, work.started_at-sent)*1000) if sent is not None else None,
                               question_deferred=request["deferred"])
        work.state.log("work_started", work_id=work.work_id, role=work.role, kind=work.kind,
                       read_version=work.version, profile_version=work.version,
                       started_monotonic=work.started_at,
                       **({'request_id': work.request_id} if work.request_id else {}),
                       queue_ms=round((work.started_at - work.queued_at) * 1000))
        if work.kind == 'external_ask_user':
            self.wakeup.set()
        try:
            work.cancellation.check()
            return work.fn()
        finally:
            work.state.log("work_finished", work_id=work.work_id, role=work.role, kind=work.kind,
                           profile_version=work.version,
                           **({'request_id': work.request_id} if work.request_id else {}),
                           finished_monotonic=time.monotonic(),
                           duration_ms=round((time.monotonic() - work.started_at) * 1000))

    def _launch(self):
        for pool in ("external", "llm", "execution"):
            queue = self.queues[pool]
            available = self.limits[pool] - sum(w.pool == pool for w in self.running.values())
            while queue and available:
                formal = self.resolve("main")
                validators_running = sum(w.pool == 'llm' and role_kind(w.role) == 'validator'
                                         for w in self.running.values())
                eligible = [i for i, work in enumerate(queue) if pool == 'external' or self.settings['concurrency'] or
                            not any(w.pool != 'external' and execution_group(w.role) != execution_group(work.role)
                                and any(c['state'] is work.state and self._consumer_live(c)
                                        for c in w.consumers) for w in self.running.values())]
                if pool == 'llm' and validators_running >= self.config['validator']['max_parallel']:
                    eligible = [i for i in eligible if role_kind(queue[i].role) != 'validator']
                eligible = [i for i in eligible if queue[i].kind != 'source_query' or self.database_ready]
                if not eligible:
                    break
                index = min(eligible, key=lambda i: (
                    0 if queue[i].state is formal else
                    1 if queue[i].role.startswith('profiler/') else 2,
                    0 if queue[i].role == 'profiler' else 2 if queue[i].role.startswith('profiler/') else 1,
                    i))
                work = queue[index]
                del queue[index]
                if not any(self._consumer_live(c) for c in work.consumers):
                    self.retire_execution(work)
                    work.state.log("work_cancelled_before_start", work_id=work.work_id)
                    continue
                if work.prepare is not None:
                    work.state.log('context_preparation_started', work_id=work.work_id, role=work.role,
                                   profile_version=work.version)
                    work.prepare()
                    work.state.log('context_preparation_finished', work_id=work.work_id, role=work.role,
                                   profile_version=work.version)
                work.future = self.pools[pool].submit(self._run_work, work)
                self.running[work.future] = work
                work.future.add_done_callback(lambda _: self.wakeup.set())
                available -= 1

    def _role_allowed(self, state, role):
        if role not in state.active_roles():
            return False
        # A per-Requirement Validator cannot construct a meaningful test
        # until its Requirement has a published Target edge.  Keep an
        # accidentally awakened Validator parked; the next profile update
        # will make it eligible once the target scope exists.
        if role in state.validator_agents:
            _, targets = state.test_scope(role, state.graph.working())
            if not targets:
                return False
        # One Agent acts at a time; the Profiler and its own Subagents form that Agent.
        if self.settings["concurrency"] or role == "profiler" or role.startswith("profiler/"):
            return True
        if not state.profile_done or state.awake["profiler"] or (state.branch_id, "profiler") in self.busy:
            return False
        # The joint writer owns both tests and pipeline, so it runs alone.
        if state.without_validator:
            return True
        # Serial collaboration finishes every Validator before the Synthesizer.
        if role_kind(role) == "validator":
            return (state.branch_id, "synthesizer") not in self.busy
        covered = {t["requirement_id"] for t in (state.tests or {}).get("tests", [])}
        required = set(state.graph.current["requirements"]) - state.framework_requirement_ids()
        return bool(state.tests and not state.tests["needs_review"] and required <= covered and
                    not (self.serial and state.open_task_reports()) and
                    not any(state.awake[r] or (state.branch_id, r) in self.busy for r in state.validator_agents if not state.validator_agents[r]["removed"]))

    def _hand_over_reports(self, state):
        """Serial collaboration: every Validator finishes before the Profiler takes control again."""
        if any(state.awake[r] or (state.branch_id, r) in self.busy
               for r in state.validator_agents if not state.validator_agents[r]["removed"]):
            return
        state.hand_over_task_reports()

    def _schedule_roles(self):
        # Formal work has queue priority; running speculative jobs retain their finite resources.
        formal = self.resolve("main")
        states = [formal] + [s for s in self.states.values() if s is not formal and s.active]
        for state in states:
            if (self.database_ready and not state.without_profiler and state.profile_started and not state.profile_done
                    and not state.awake['profiler'] and (state.branch_id, 'profiler') not in self.busy
                    and state.round_views['profiler'] is None and not state.waiting_requests and not state.pending_queries
                    and not self.query_pending.get((state.branch_id,'profiler'))
                    and not self.subagents.in_progress(state)
                    and (not state.source_coverage.summary(state.graph.current)['complete'])):
                problems = state.source_coverage.problems(state.graph.current)
                reminder = self._idle_reminder(state, 'profiler_verification', problems)
                if reminder is None:
                    continue
                state.notify('profiler', 'task_review_remaining',
                             source_coverage=state.source_coverage.feedback(state.graph.current),
                             problems=problems,
                             note=f'Verification reminder {reminder} of {self.settings["max_idle_reminders"]}: '
                                  'finish the format Fact counts listed above with read, edit and query.')
            self.requirement_validators.sync(state)
            if self.serial:
                self._hand_over_reports(state)
            if state.without_validator:
                pending = state.pending_test_work('synthesizer')
                fingerprint = content_key(pending)
                if state.joint_test_work_content is not None and state.joint_test_work_content != fingerprint and any(pending.values()):
                    state.notify('synthesizer', 'test_work_remaining', **pending)
                state.joint_test_work_content = fingerprint
            for role in state.active_roles():
                self._enqueue_role(state, role)

    def _enqueue_role(self, state, role):
        """Resume one ready role without rescanning unrelated branches first."""
        key = (state.branch_id, role)
        if not state.active or not state.awake[role] or key in self.busy or not self._role_allowed(state, role):
            return
        state.awake[role] = False
        if role in state.validator_agents:
            item = state.validator_agents[role]
            if item['steps'] >= self.config['validator']['max_steps']:
                reason = ('Validator exhausted its step budget' if state.without_profiler else
                          'Validator exhausted its step budget for Requirement ' + item['requirement_id'])
                if state.assumptions:
                    self._cancel_state(state, reason)
                    return
                raise MethodFailure(reason)
            item['steps'] += 1
        self.busy.add(key)
        session = self.sessions[key]
        work = self.enqueue(state, role, "reasoning", "llm",
                     lambda se=session, ro=role, st=state: se.step(
                         self.client, self.config, self.config[role_kind(ro)], self.tools[role_kind(ro)],
                         self._agent_logger(st, ro), cancellation=work.cancellation, work_id=work.work_id),
                     lambda msg, st=state, ro=role, se=session:
                         self._agent_result(st, ro, se, st.round_views[ro], msg, work_id=work.work_id))
        work.prepare = lambda st=state, ro=role, se=session, w=work: self._prepare_role(st, ro, se, w)
        work.response_session = session
        def fork(branch, target_role):
            child_session = self.sessions[(branch.branch_id, target_role)]
            self.busy.add((branch.branch_id, target_role))
            branch.awake[target_role] = False
            def complete(message):
                child_session.receive_shared_response(work.response_snapshot)
                self._agent_result(branch, target_role, child_session, branch.round_views[target_role], message,
                                   work_id=work.work_id)
            return self._add_consumer(work, branch, target_role, complete, fork=fork)
        work.consumers[0]['fork'] = fork


    def _available_tools(self,state,role):
        return self.tools[role_kind(role)]

    def _user_channel(self, state):
        return [dict(
            request_id=r["request_id"],
            question=r["args"]["question"], options=r["args"]["options"])
            for r in self._pending_user_questions(state)]

    def _prepare_role(self, state, role, session, work):
        if role == 'synthesizer':
            self.workspaces.deliver_files(state,role)
        if role=='profiler':
            state.end_round(role)
        if state.round_views[role] is None:
            batch = state.begin_round(role)
            if role == "profiler" and state.profile_started:
                batch["pending_user_questions"] = self._user_channel(state)
                batch.update(self.subagents.describe(state))
            if role == 'profiler' and not state.profile_started:
                batch.pop('source_coverage', None)
            session.observe("work_batch", **batch)
        elif role != 'profiler':
            receipts = state.execution_receipts(role)
            if receipts:
                session.observe('execution_results', events=receipts)
        self._update_session_memory(state, role, session, state.round_views[role])
        if role == 'synthesizer':
            root=self.workspaces.prepare(state,role,self._file_profile(state,role,state.round_views[role]))
            if role=='synthesizer' and state.pipeline and not (root/'pipeline.py').exists():
                (root/'pipeline.py').write_text(state.pipeline['code'],encoding='utf-8')
        session.seal_fork_context()
        work.version = state.round_views[role]["version"]

    @staticmethod
    def _file_profile(state,role,view):
        """Default role scope; optional published premises have separate read paths."""
        result=copy.deepcopy(view)
        if state.unversioned:
            result.pop('version', None)
        for node in ProfileGraph.nodes(result).values():node.pop('status',None)
        return result

    @staticmethod
    def _update_session_memory(state, role, session, view):
        if role == 'profiler':
            view = ProfileGraph.profiler_view(view)
        artifact = state.pipeline if role == "synthesizer" else state.tests_for_validator(role, view) if role_kind(role) == "validator" else None
        if role == "synthesizer" and state.without_validator:
            artifact = dict(kind="joint", pipeline=state.pipeline, tests=state.tests_for_validator(role, view))
        if state.without_profiler and artifact:
            # Its internal bookkeeping names the instruction scope; the role sees
            # only the pipeline it reported.
            artifact = {key: value for key, value in artifact.items()
                        if key not in {'ready_requirement_ids', 'reason'}}
        # Without a Profiler the checkpoint must not reintroduce a Task Profile.
        session.memory.update_state({} if state.without_profiler else view, artifact)

    def _agent_result(self, state, role, session, view, message, *, work_id=None):
        try:
            calls = parse_tool_calls(message, {t["function"]["name"] for t in self._available_tools(state, role)})
            if len(calls) != 1:
                raise ValueError("exactly one tool call is required per turn")
        except (ValueError, TypeError) as exc:
            reason = str(exc)
            session.add_protocol_error(message, reason)
            self.busy.discard((state.branch_id, role))
            state.awake[role] = True
            # A malformed/no-tool turn must be recoverable, but an Agent that
            # repeats the same protocol failure without any state change must
            # not consume an unbounded stream of LLM calls.  Reuse the normal
            # idle-reminder budget so the run ends with a concrete diagnostic.
            self._idle_reminder(state, f'protocol:{role}',
                                [f'{role} protocol error: {reason}'])
            return
        key = (state.branch_id, role)
        self.tool_batches[key] = dict(calls=calls, queue=deque(calls), pending={}, results={},
                                      view=view, session=session, again=False, pumping=False, test_groups={}, errors={},
                                      parent_work_id=work_id)
        self._advance_tool_batch(state, role)

    def _advance_tool_batch(self, state, role):
        """Run the turn's single tool call; close the exchange once its result is in."""
        key = (state.branch_id, role)
        batch = self.tool_batches[key]
        if batch["pumping"]:
            return
        batch["pumping"] = True
        if batch["queue"]:
            call_id, name, args = batch["queue"].popleft()
            batch["pending"][call_id] = name
            state.log("tool_started", role=role, tool=name, call_id=call_id,
                      parent_work_id=batch.get("parent_work_id"),
                      profile_version=(batch.get('view') or {}).get('version', state.graph.version))
            try:
                result = self._dispatch(state, role, batch["session"], batch["view"], call_id, name, args)
            except (ValueError, KeyError, TypeError, SyntaxError) as exc:
                result = self._tool_error(state, role, batch, name, args, exc)
            if result is not None:
                self._tool_done(state, role, batch["session"], call_id, result,
                                again=name != "finish" or "error" in result)
        batch["pumping"] = False
        if not batch["queue"] and not batch["pending"]:
            for call_id, _, _ in batch["calls"]:
                batch["session"].add_tool_result(call_id, batch["results"][call_id])
            self._update_session_memory(state, role, batch['session'], batch['view'])
            batch['session'].seal_fork_context()
            del self.tool_batches[key]
            self.busy.discard(key)
            state.awake[role] = state.awake[role] or (batch["again"] and not batch.get("finished"))
            if batch['errors']:
                self._idle_reminder(state, f'tools:{role}', sorted(set(batch['errors'].values())))
            else:
                self.reminders.pop((state.branch_id, f'tools:{role}'), None)
            if role in state.validator_agents:
                self.requirement_validators.save(state, role)

    def _tool_error(self, state, role, batch, name, args, exc):
        """A rejected call leaves the round open; the error says what to repair."""
        result = dict(error=f"{type(exc).__name__}: {exc}")
        if role == 'synthesizer' and name in {'edit', 'finish'}:
            path = self.workspaces.root(state, role) / 'pipeline.py'
            if path.is_file():
                result['current_pipeline_file'] = dict(code=path.read_text(encoding='utf-8'))
                result['error'] = result['error'].replace(
                    'Repair this code field; no code was installed.',
                    'finish was rejected, so this pipeline was not recorded. The saved file is shown below.')
                result['recovery'] = ('Use current_pipeline_file as the actual saved pipeline.py. '
                    + ('The rejected edit changed nothing. ' if name == 'edit' else
                       'The rejected finish did not undo your saved writes. ')
                    + 'Copy a unique old block from this code, or use write with the complete corrected module. '
                    'Then retry the corrected tool call. Do not patch imagined or rejected text.')
        if name == 'edit_test':
            owned = state.tests_for_validator(role)
            tests = [t for t in (owned or {}).get('tests', []) if t['test_id'] == args.get('test_id')]
            manifest = batch['session'].memory.artifact_manifest(dict(kind='tests', tests=tests))
            result['current_test_files'] = [dict(test_id=t['test_id'], code=t['code']) for t in manifest['tests']]
            result['recovery'] = ('Use current_test_files below to correct the edit; read_test is needed only for missing '
                                  'or truncated code. No requested changes were applied.')
            self._update_session_memory(state, role, batch['session'], batch['view'])
        return result

    def _tool_done(self, state, role, session, call_id, result, again=True):
        # Tool responses are model-facing prose. The scheduler keeps the
        # structured result internally, but Agents should receive concise
        # findings rather than another JSON envelope.
        key = (state.branch_id, role)
        batch = self.tool_batches.get(key)
        is_finish = batch and any(cid == call_id and name == 'finish' for cid, name, _ in batch['calls'])
        # Close the native tool exchange without inventing a finish result.
        # Actionable completion feedback is delivered as a system message.
        text = '' if is_finish and not result else render_tool_feedback(result, session.memory, self.config['tools']['max_result_chars'])
        if key in self.tool_batches:
            batch = self.tool_batches[key]
            if 'error' in result:
                batch['errors'][call_id] = result['error']
            batch["results"][call_id] = text
            del batch["pending"][call_id]
            batch["again"] |= again
            state.log("tool_finished", role=role, call_id=call_id,
                      parent_work_id=batch.get("parent_work_id"),
                      profile_version=(batch.get('view') or {}).get('version', state.graph.version),
                      **({} if is_finish and not result else dict(result=result)))
            self._advance_tool_batch(state, role)
            return
        session.add_tool_result(call_id, text)
        self.busy.discard((state.branch_id, role))
        state.awake[role] = state.awake[role] or again
        state.log("tool_finished", role=role, call_id=call_id, result=result,
                  parent_work_id=batch.get("parent_work_id") if batch else None,
                  profile_version=((batch.get('view') or {}).get('version', state.graph.version)
                                   if batch else state.graph.version))

    def _read_test(self,state,role,session,view,id=None,offset=0):
        """Read owned test work from memory/artifacts, never an Agent filesystem."""
        from method.triprep.context import render_profile, render_generic
        limit=self.config['tools']['max_result_chars']-1000
        owned=(state.tests_for_validator(role,view) or {}).get('tests',[])
        # Without a Profiler there is no `task_profile` file to name, so the
        # receipt and the unknown-ID error stay inside that role's vocabulary.
        knowledge=state.without_profiler
        if id is None or (id=='task_profile' and not knowledge):
            text=state.task_information() if knowledge else render_profile(view)
            if id is None:
                text+='\n\n'+ '\n'.join(render_generic(dict(owned_tests=[dict(
                    test_id=t['test_id'],needs_review=t['needs_review']) for t in owned])))
        elif id in view['evidence']:
            from method.triprep.evidence_pages import read_page
            node=view['evidence'][id]
            if 'page_index' in node:
                return dict(id=id,**read_page(node['page_index'],offset,limit))
            text='\n'.join(render_generic(session.memory.model_record(node)))
        else:
            test=next((t for t in owned if t['test_id']==id),None)
            if test is None:
                raise ValueError(('Unknown owned test ID: '+str(id)) if knowledge else
                                 ('Unknown owned test or delivered Task Profile/Evidence ID: '+str(id)))
            text=test['code']
            self._update_session_memory(state,role,session,view)
        end=min(offset+limit,len(text))
        return dict(id=id or ('task_knowledge' if knowledge else 'task_profile'),content=text[offset:end],
                    offset=offset,next_offset=end if end<len(text) else None,total_chars=len(text))

    def _retain_owned_tests(self,state,role,session,view):
        tests=(state.tests_for_validator(role) or {}).get('tests',[])
        retained=[t for t in tests if t['needs_review'] or t['test_id'] in state.test_merge_conflicts]
        if retained:
            basis,targets=state.test_scope(role,view)
            state.rebind_tests([dict(test_id=t['test_id'],basis_ids=basis,
                                    target_ids=targets) for t in retained],view)
            state.profile_changed_preserving_done()

    def _finish_validator(self,state,role,session,view):
        """A parameter-free boundary assertion, with no review management arrays."""
        current = state._work_view(role, state.graph.working())
        basis_changed = ProfileGraph.content(view) != ProfileGraph.content(current)
        if not basis_changed:
            # A watcher notice may have queued before this round consumed the
            # same content. It is not new work and must not force another finish.
            state.events[role] = [e for e in state.events[role] if e['event'] != 'profile_changed']
        if state.events[role] or basis_changed:
            state.end_round(role)
            state.awake[role] = state.awake[role] or basis_changed
            self.tool_batches[(state.branch_id,role)]['finished']=True
            return {}
        owned=(state.tests_for_validator(role) or {}).get('tests',[])
        if state.without_profiler and not owned:
            # Without a Requirement there is no coverage list to read; the
            # missing test itself is the remaining work.
            problems=['No test exists yet; write at least one test.']
            self._idle_reminder(state, 'validator_completion:' + role, problems)
            state.end_round(role)
            state.notify(role,'completion_feedback',problems=problems)
            self.tool_batches[(state.branch_id,role)]['finished']=True
            return {}
        retained=[t for t in owned if t['needs_review'] or t['test_id'] in state.test_merge_conflicts]
        if retained:
            basis,targets=state.test_scope(role,view)
            items=[dict(test_id=t['test_id'],basis_ids=basis,
                        target_ids=targets) for t in retained]
            state.rebind_tests(items,view)
            state.profile_changed_preserving_done()
        pending=state.pending_test_work(role,view)
        open_gap=bool(state.open_task_reports(role))
        blockers={k:v for k,v in pending.items() if v}
        if blockers and not (open_gap and set(blockers)<={'uncovered_requirement_ids','affected_tests'}):
            # A repeated finish that leaves the same obligations open is an idle
            # turn, as the role instruction states; without this count the only
            # bound was the Validator's step budget.
            self._idle_reminder(state, 'validator_completion:' + role,
                                [f'{key}: {value}' for key, value in blockers.items()])
            state.end_round(role)
            state.notify(role,'completion_feedback',problems=blockers)
            return {}
        state.end_round(role)
        self.tool_batches[(state.branch_id,role)]['finished']=True
        return {}

    def _finish_role(self,state,role,session,view,finish_args=None):
        """End a frozen work round; only new messages or obligations wake it."""
        if role_kind(role)=='validator':
            return self._finish_validator(state,role,session,view)
        if role=='profiler':
            problems=self._profiler_completion_problems(state)
            state.profile_done=not problems and not state.events[role]
            if state.profile_done:
                # A Synthesizer may hold a partial pipeline from before
                # finalization; finalization is the signal to complete it
                # instead of waiting for the global stall detector.
                pipeline_file=(self.workspaces.root(state,'synthesizer')/'pipeline.py').is_file()
                if pipeline_file and (state.pipeline is None or not state.pipeline['complete']
                                      or state.pipeline['needs_review']):
                    state.awake['synthesizer']=True
            state.end_round(role)
            pending=(state.waiting_requests or state.assumptions or state.pending_queries
                     or self.query_pending.get((state.branch_id,role)) or self.subagents.in_progress(state)
                     or not self.database_ready)
            if problems and not pending and not state.awake[role]:
                # Count repeated completion attempts even when the model keeps
                # calling tools, so an unresolved conflict cannot loop
                # indefinitely across rounds.
                self._idle_reminder(state, 'profiler_completion', problems)
                state.notify(role,'completion_feedback',problems=problems,
                             source_coverage=state.source_coverage.feedback(state.graph.current))
        else:
            if state.without_validator:
                self._retain_owned_tests(state,role,session,view)
            # With a report of its own still open, the Synthesizer may end the
            # round before pipeline.py exists; the Profiler's update wakes it.
            if not (state.open_task_reports(role) and
                    not (self.workspaces.root(state,role)/'pipeline.py').is_file()):
                self._report_pipeline(
                    state, view,
                    (finish_args or {}).get('completed_requirement_ids', []),
                )
            state.end_round(role)
        self.tool_batches[(state.branch_id,role)]['finished']=True
        return {}

    def _dispatch(self, state, role, session, view, call_id, name, args):
        if role not in state.roles and role not in state.validator_agents:
            raise ValueError(f"{role} is disabled in this ablation")
        schema = next((t["function"]["parameters"] for t in self.tools[role_kind(role)] if t["function"]["name"] == name), None)
        if schema is None:
            raise ValueError(f"{role} cannot call {name}")
        args = normalize_arguments(schema, args)
        profiler.validate_arguments(schema,args)
        # An early edit exists to unblock the parallel downstream roles.  A
        # serial run starts them only after the Profiler finishes, so its first
        # operation may be any tool the Profiler needs.
        if role == 'profiler' and state.graph.version == 0 and not self.serial:
            if name != 'edit':
                raise ValueError('The initial task profile is v0 and is already delivered. First publish v1 by editing at '
                                 'least one semantic Requirement or its Target edge; do not reread v0 or query source data first.')
            changes = args.get('changes', [])
            framework_ids = state.framework_requirement_ids()
            semantic_change = any(
                (change.get('kind') == 'requirements' and change.get('id') not in framework_ids)
                or (change.get('kind') == 'edges' and change.get('source') not in framework_ids)
                for change in changes
            )
            if not semantic_change:
                raise ValueError('The first Profiler operation must publish v1 by adding or updating a semantic '
                                 'Requirement or its Target edge. Evidence-only edits do not end v0.')
        if name in {'write_tests','edit_test','delete_test'}:
            args=self._test_arguments(state,role,view,name,args)
        if name=='read_test':
            return self._read_test(state,role,session,view,**args)
        if name=='finish':
            return self._finish_role(state,role,session,view,args)
        if name=='read' and role=='profiler':
            if args.get('id') is not None:
                args['id'] = state.answer_id(args['id'])
            return self._read_profile(state,session,**args)
        if name in {'write','edit'} and role=='synthesizer':
            file=self.workspaces.resolve(state,role,args['path'])
            if name=='edit' and not file.is_file():
                raise ValueError('Create pipeline.py with write before editing it.')
            content=args['content'] if name=='write' else self._edit_text(file.read_text(encoding='utf-8'),args['edits'])
            file.parent.mkdir(parents=True,exist_ok=True)
            file.write_text(content,encoding='utf-8')
            if args['path'] == 'pipeline.py':
                state.pipeline_written(content)
            return dict(saved=True,path='pipeline.py')
        if name=='edit' and role=='profiler':
            report_ids=state.check_report_ids(args.get('report_ids'))
            result=state.graph.edit(state.answer_changes(args['changes']),state.observations,state.source_coverage,
                                    basis=state.answer_graph(view))
            if result.get('profile_changed') is False:
                if report_ids:
                    result['unresolved_report_ids']=report_ids
                    note=(('This edit changed no task knowledge, so the named reports stay open.') if self.serial
                          else 'This edit published no new version, so the named reports stay open.')
                    result['note']=(result['note']+' '+note) if result.get('note') else note
                return result
            state.profile_started=True
            state.profile_done=False
            result['resolved_report_ids']=state.resolve_task_reports_by_profile_edit(
                result.get('changed_ids', []), report_ids)
            state.profile_changed()
            state.end_round(role)
            state.round_views[role]=ProfileGraph.profiler_view(state.graph.read())
            state.round_sources[role]=ProfileGraph.profiler_view(state.graph.read())
            self.tool_batches[(state.branch_id,role)]['view']=state.round_views[role]
            self._update_session_memory(state,role,session,state.round_views[role])
            return result
        if name=='query':
            return self._queue_query(state,role,args['sql'],synchronous=True,call_id=call_id)
        if name=='read':
            result=self.workspaces.read(state,role,**args,limit=self.config['tools']['max_result_chars']-1000)
            self._track_profile_read(state,role,view,args['path'],result)
            return result
        if name=='spawn_agent':
            return self.subagents.spawn(state,state.graph.read(),args,parent_session=session,call_id=call_id)
        if name=='reply':
            return self._reply(state,role,session,**args)
        if name=='send_message':
            return self._send_message(state,role,**args)
        if role in state.validator_agents:
            rid = state.validator_agents[role]['requirement_id']
            items = args['tests'] if name == 'write_tests' else []
            for item in items:
                item.setdefault('requirement_id', rid)
            if any(item['requirement_id'] != rid for item in items):
                raise ValueError('This Validator may construct tests only for Requirement ' + rid)
            tids = [args['test_id']] if name in {'edit_test','delete_test'} else []
            if any(state.test_owners.get(tid) != rid for tid in tids):
                raise ValueError('This Validator may revise or review only its own tests')
            if any(state.test_owners.get(item['test_id'], rid) != rid for item in items):
                collisions = {item['test_id']:state.test_owners[item['test_id']] for item in items
                              if state.test_owners.get(item['test_id'], rid) != rid}
                if state.without_profiler:
                    raise ValueError(f'A stable test ID belongs to another test\'s scope. Conflicts: {collisions}. '
                                     'Use unique stable IDs. No tests were changed.')
                raise ValueError(f'A stable test ID belongs to another Requirement. Conflicts: {collisions}. '
                                 f'Use unique IDs prefixed with your assigned Requirement {rid!r}, '
                                 'for example requirement_id + ":basic". No tests were changed.')
        if name == "report":
            related = args.get('test_report_id') if role in state.validator_agents else None
            if related is not None:
                report_id = state.delegate_test_objection_to_profiler(role, related, args["message"])
            else:
                report_id=state.report(role, args["message"])
            session.memory.reports[report_id]=copy.deepcopy(state.reports[report_id])
            return dict(report_id=report_id)
        if name=='ask_user':
            return self._request(state,session,call_id,name,profiler._question(args),role=role)
        if name == 'write_tests':
            items = args['tests']
            if state.without_profiler:
                # The tests belong to the instruction; the model never names it.
                for item in items:
                    item.setdefault('requirement_id', state.instruction_scope)
            ids = [item['test_id'] for item in items]
            if len(ids) != len(set(ids)):
                raise ValueError('write_tests requires distinct stable test_ids; no constructions started')
            # Validate every local module/basis before scheduling the aggregate.
            suites = []
            for item in items:
                self._test_basis(state, role, view, item)
                suites.append(state.prepare_test(item, view, role=role))
            batch = self.tool_batches[(state.branch_id, role)]
            batch['test_groups'][call_id] = dict(suites=suites, results={})
            for index, suite in enumerate(suites):
                self._build_test(state, role, session, call_id, suite, view, group_index=index)
            return None
        if name=='edit_test':
            self._test_basis(state,role,view,args)
            suite=state.edit_test(args,view,role=role)
            if suite.get('reuse_cases'):
                installed=state.install_tests(suite,[])
                if installed.get('installed') and installed.get('code_changed') and role in state.validator_agents:
                    state.resolve_test_reports_by_test_edit([args['test_id']])
                installed.pop('code_changed',None)
                self._update_session_memory(state,role,session,view)
                return dict(reused_inputs_and_expectations=True,**installed)
            self._build_test(state,role,session,call_id,suite,view)
            return None
        if name == "delete_test":
            result = state.delete_test(args)
            if role in state.validator_agents:
                state.resolve_test_reports_by_test_edit([args['test_id']])
            return result
        if name == "dispute_test":
            if state.without_profiler:
                args.setdefault('requirement_ids', [])
            result = state.dispute_test(args, view)
            for report_id in result.get('report_ids', []):
                session.memory.reports[report_id] = copy.deepcopy(state.reports[report_id])
            return result
        raise ValueError(f"unsupported tool: {name}")

    @staticmethod
    def _test_arguments(state,role,view,name,args):
        """Test ownership and observed task knowledge are framework bookkeeping."""
        result=copy.deepcopy(args)
        basis,targets=state.test_scope(role,view)
        if name in {'write_tests', 'edit_test'} and role in state.validator_agents and not targets:
            raise ValueError('This Requirement has no Target edge yet. Finish and wait for the Task Profile update before writing or editing its tests.')
        def metadata(item):
            return dict(item,basis_ids=basis,target_ids=targets)
        if name=='write_tests':
            result['tests']=[metadata(item) for item in result['tests']]
        elif name=='edit_test':
            result=metadata(result)
        return result

    def _track_profile_read(self,state,role,view,path,result):
        """Track published nodes actually returned by ordinary Task Profile reads."""
        file=self.workspaces.resolve(state,role,path)
        relative=file.relative_to(self.workspaces.root(state,role).resolve()).as_posix()
        if relative!='task_profile' and relative not in self.workspaces.node_views.get((state.branch_id,role),{}):return
        source=state.round_sources[role]
        nodes=ProfileGraph.nodes(source)
        first=result['start_line']
        last=(result['next_line']-1) if result['next_line'] else result['total_lines']
        selected=set()
        active=None
        decoder=json.JSONDecoder()
        lines=file.read_text(encoding='utf-8').splitlines()
        for number,line in enumerate(lines,1):
            boundary=(line.startswith('    "') or line.startswith('  }'))
            if boundary:
                if active and active[1]<=last and number-1>=first:selected.add(active[0])
                active=None
                if line.startswith('    "'):
                    node_id,_=decoder.raw_decode(line.lstrip())
                    if node_id in nodes:active=(node_id,number)
        if active and active[1]<=last and len(lines)>=first:selected.add(active[0])
        if selected:state.read_basis(role,view,[],sorted(selected))

    @staticmethod
    def _edit_text(content,edits):
        for index,item in enumerate(edits):
            if not item['old']:
                raise ValueError(f'edit {index}: old text must be nonempty. No changes saved. Correct the edit against the current pipeline.py below.')
            count=content.count(item['old'])
            if count!=1:raise ValueError(f'edit {index}: old text must occur exactly once; found {count}. No changes saved. Correct the edit against the current pipeline.py below.')
            content=content.replace(item['old'],item['new'],1)
        return content

    def _report_pipeline(self,state,view,completed_requirement_ids,*,complete=True):
        source=self._file_profile(state,'synthesizer',view)
        semantic=set(source['requirements'])-state.framework_requirement_ids()
        # Without a Profiler the instruction is the only Requirement, so every
        # claim is complete and no ID has to be named.
        claimed=semantic if state.without_profiler else set(completed_requirement_ids)
        missing=sorted(semantic-claimed)
        # Schema Requirements are framework-owned and may be included by a
        # model that copied the complete Requirement catalog. They are
        # harmless extras; only truly unknown IDs remain an error.
        extra=sorted(claimed-semantic-state.framework_requirement_ids())
        # While the Profiler is still active, its current Requirement set is
        # provisional.  A Synthesizer may publish a partial pipeline at the
        # end of a round and continue when the next profile update arrives.
        # Once the Profiler has finalized the Task Profile, finish becomes the
        # strict submission claim and every semantic Requirement is required.
        profile_finalized = state.profile_done
        if extra or (profile_finalized and missing):
            detail=[]
            if missing: detail.append('missing current semantic Requirements: ' + ', '.join(missing))
            if extra: detail.append('unknown IDs: ' + ', '.join(extra))
            requirement_rule = ('Implement every current semantic Requirement and include all their IDs in '
                                'completed_requirement_ids; schema IDs may be omitted.' if profile_finalized else
                                'The Profiler is still active, so finish may record a partial implementation; '
                                'remove unknown IDs and continue with the next Task Profile update.')
            raise ValueError('Cannot end this Synthesizer round; ' + '; '.join(detail) + '. ' + requirement_rule)
        path=self.workspaces.root(state,'synthesizer')/'pipeline.py'
        if not path.is_file():
            raise ValueError('Create pipeline.py with write before ending the round.')
        code=path.read_text(encoding='utf-8')
        targets=sorted(source['targets'])
        basis=sorted(ProfileGraph.nodes(source))
        content=ProfileGraph.content(ProfileGraph.basis(source,targets,basis))
        effective_complete = bool(complete and profile_finalized)
        same=(state.pipeline and state.pipeline['code']==code and not state.pipeline['needs_review']
              and state.pipeline['read_content']==content
              and state.pipeline['complete']==effective_complete)
        ready=semantic if effective_complete else semantic & claimed
        state.read_basis('synthesizer',view,targets,basis)
        if same:
            artifact=state.pipeline
            artifact.update(complete=artifact['complete'] or effective_complete,
                            global_basis=artifact['global_basis'] or effective_complete,ready_requirement_ids=sorted(ready))
            state._save_artifact(artifact)
        else:
            artifact=state.install_pipeline(dict(code=code,complete=effective_complete,
                ready_target_ids=targets,basis_ids=basis,target_ids=targets,
                reason=('Current round implementation satisfies every current semantic Requirement'
                        if effective_complete else 'Partial implementation recorded while the Profiler is still active')),view)
            artifact['ready_requirement_ids']=sorted(ready)
            state._save_artifact(artifact)
        return dict(accepted=True,completed_requirement_ids=sorted(ready),implementation_finished=artifact['complete'])

    @staticmethod
    def _failure_obligations(state):
        obligations = []
        for record in state.validations.values():
            if record['result']['ok'] or record.get('disputed') or not state.validation_applicable(record):
                continue
            schema_error = record['result'].get('stage') == 'output_schema'
            failed = sorted({c['test_id'] for c in record['result'].get('checks', []) if not c['passed']}
                            or {t['test_id'] for t in record['tests']})
            retained = sorted({tid for r in record.get('dispute_resolutions', [])
                               for tid in r['test_ids']} & set(failed))
            obligations.append(dict(validation_id=record['validation_id'],
                                    case_id=record['case']['case_id'], failed_test_ids=failed,
                                    retained_after_objection=retained, schema_error=schema_error))
        return obligations

    @staticmethod
    def _render_obligations(obligations, *, gaps, joint, plain=False):
        lines = ['No work is running or queued; these obligations still block submission:']
        for item in obligations:
            if item.get('schema_error'):
                lines.append(f"- validation {item['validation_id']} (case {item['case_id']}): the pipeline did not return "
                             'the complete target schema, so no test could observe it.')
                continue
            line = (f"- validation {item['validation_id']} (case {item['case_id']}): tests "
                    f"{', '.join(item['failed_test_ids'])} fail against your current pipeline")
            if item['retained_after_objection']:
                line += (f"; objections to {', '.join(item['retained_after_objection'])} were already reviewed and "
                         'these tests kept, with the reasons under dispute_resolutions')
            lines.append(line + '.')
        if joint:
            lines.append('Next: find out whether the pipeline or the test is wrong, and fix that one: the pipeline with edit '
                         'or write, the test with edit_test or write_tests. Never change an expected result just to match the '
                         'pipeline. Then call finish once the saved pipeline implements '
                         + ('the instruction.' if plain else 'every current Requirement'
                            + ('; use report when a Requirement leaves the behavior undetermined.' if gaps else '.')))
        elif plain:
            lines.append('Next: fix pipeline.py with edit, or write the whole file; then call finish once the saved '
                         'pipeline implements the instruction. Use dispute_test only when a test\'s expected result '
                         'contradicts its own tables under the instruction, with the test\'s own input or expected cells '
                         'that are wrong in focus; object again to a test that was kept only with cells not cited before.')
        else:
            lines.append('Next: fix pipeline.py with edit, or write the whole file; then call finish once the saved pipeline '
                         'implements every current Requirement. Use dispute_test only when a test\'s '
                         'expected result contradicts its own tables under the Requirements: cite every Requirement that governs '
                         "the cells concerned and, in focus, the test's own input or expected cells that are wrong. Object again "
                         'to a test that was kept only with cells or Requirements not cited before'
                         + ('; use report when Requirements conflict or leave the behavior undetermined.' if gaps else '.'))
        return '\n'.join(lines)

    @staticmethod
    def _test_basis(state, role, view, args):
        state.read_basis(role,view,args['target_ids'],
            sorted(set(args['basis_ids']) | ({args['requirement_id']} if 'requirement_id' in args else set())))

    def _profiler_completion_problems(self,state):
        graph=state.graph.current
        problems=state.source_coverage.problems(graph)
        if state.graph.merge_conflicts:problems.append('Resolve the conflicting Task Profile values supplied in your task information')
        pending=[nid for nid in ProfileGraph.nodes(graph) if not ProfileGraph.established(graph,nid)]
        if pending:problems.append('Knowledge still hypothetical: '+', '.join(pending))
        if state.graph.pending_reviews:problems.append('Consistency review pending for '+', '.join(sorted(state.graph.pending_reviews))
            +': check each against its parents and Evidence, then update it with status established if it still holds, revise it, or delete it')
        if state.waiting_requests or state.assumptions:problems.append('Answers pending')
        if self.query_pending.get((state.branch_id,'profiler')):problems.append('Source queries still running')
        if self.subagents.in_progress(state):problems.append('Subagents still running')
        if state.open_task_reports():problems.append('Edit the Task Profile to resolve each unanswered task report and name it in edit.report_ids; a report you do not name stays open, and if the updated profile still leaves a question open, the sender must file a new report')
        if not state.without_validator:
            # A Validator writes tests only for the Targets its Requirement constrains.
            unlinked=sorted(rid for rid in graph['requirements'] if rid not in state.framework_requirement_ids()
                            and not any(e['kind']=='directed' and e['source']==rid and e['target'] in graph['targets']
                                        for e in graph['edges'].values()))
            if unlinked:problems.append('Link each semantic Requirement to the Targets it constrains with a directed edge; '
                                        'no test can be written for a Requirement without one: '+', '.join(unlinked))
        return problems

    def _read_profile(self,state,session,id=None,offset=0,*,helper=None):
        from method.triprep.context import render_profile, render_generic, render_node
        from method.triprep.evidence_pages import read_page
        offset=offset or 0
        graph=helper['view'] if helper else state.graph.read()
        observations=helper['observations'] if helper else state.observations
        limit=self.config['tools']['max_result_chars']-1000
        if id == 'coverage':
            text=state.source_coverage.report(state.graph.current)
        elif id == 'conflicts' and not helper:
            text='\n'.join(render_generic(session.memory.model_record(state.graph.conflict_details())))
        elif id is None:
            text=render_profile(ProfileGraph.public(graph) if helper else ProfileGraph.profiler_view(graph))
        else:
            node=observations.get(id) or graph['evidence'].get(id)
            if node:
                return dict(id=id,**read_page(node['page_index'],offset,limit))
            collection=next((k for k in ('facts','requirements','targets','edges') if id in graph[k]),None)
            if collection is None:raise ValueError('Unknown Task Profile node or completed observation: '+id)
            text=render_node(collection,id,graph[collection][id])
        return dict(content=text[offset:offset+limit],offset=offset,
                    next_offset=offset+limit if offset+limit<len(text) else None,total_chars=len(text))

    def _copy_pending_queries(self, parent, branch, *, source_helper=None, helper=None):
        """Share dispatched work; a query still queued at the fork is private.

        A fork inherits the parent's pending tool calls, so a waited query
        still closes its call there."""
        source_role = source_helper['role'] if source_helper is not None else 'profiler'
        role = helper['role'] if helper is not None else 'profiler'
        observations = helper['observations'] if helper is not None else branch.observations
        for query_id in list(self.query_pending.get((parent.branch_id, source_role), ())):
            if query_id in observations or query_id in self.query_pending.get((branch.branch_id, role), ()):
                continue
            job = self.query_jobs[(parent.branch_id, source_role, query_id)]
            synchronous = job['synchronous']
            if job['work'].future is not None:
                job['attach'](branch, role, helper, synchronous=synchronous)
            else:
                self._queue_query(branch, role, job['sql'], helper=helper, query_id=query_id,
                                  synchronous=synchronous, call_id=job['call_id'])

    def _queue_query(self,state,role,sql,*,helper=None,query_id=None,synchronous=False,call_id=None):
        if role!='profiler' and helper is None:raise ValueError('Only Profiler and its Subagents query original sources')
        if not sql.strip():raise ValueError('Provide one SELECT/WITH SQL statement')
        if query_id is None:
            self.counter+=1
            query_id='query-'+str(self.counter)
        root=state.root/'query_jobs'/query_id
        def attach(owner, target_role, target_helper=None, *, original=False, synchronous=False):
            key=(owner.branch_id,target_role)
            self.query_pending.setdefault(key,[]).append(query_id)
            pending_ids=(target_helper.setdefault('pending_queries',set()) if target_helper else owner.pending_queries)
            pending_ids.add(query_id)
            def retire():
                pending=self.query_pending.get(key,[])
                if query_id in pending:pending.remove(query_id)
                pending_ids.discard(query_id)
                self.query_jobs.pop((*key,query_id),None)
            def complete(result):
                retire()
                # Each branch/helper gets its own immutable Evidence record.
                # A write failure for one subscriber must become a query
                # failure for that subscriber, rather than escaping the
                # scheduler callback and aborting all other consumers.
                clean={k:v for k,v in result.items() if k not in {'record_path','cache_key','cached_from'}}
                scope=dict(coverage='query',successful=clean.get('ok',False))
                store=target_helper['evidence_store'] if target_helper else owner.graph
                try:
                    node=store.record_evidence('query_result',clean,dict(operation='DuckDB SQL',sql=sql),scope,evidence_id=query_id)
                except Exception as exc:
                    clean=dict(ok=False,error=f'Evidence recording failed: {type(exc).__name__}: {exc}')
                    scope['successful']=False
                    try:
                        node=store.record_evidence('query_result',clean,dict(operation='DuckDB SQL',sql=sql),scope,evidence_id=query_id)
                    except Exception:
                        node=None
                feedback=dict(query_id=query_id,sql=sql,**clean)
                if node is not None:
                    owner.observations[query_id]=copy.deepcopy(node)
                    if target_helper:
                        target_helper['observations'][query_id]=node
                if target_helper:
                    self.subagents.query_completed(target_helper,feedback)
                elif synchronous:
                    # Close the waiting call in this context's own Profiler
                    # session; a fork holds a cloned pending call with the
                    # same ID and never reuses the parent's session object.
                    owner.record_delivered(target_role,'query_completed',**feedback)
                    self._tool_done(owner,target_role,self.sessions[key],call_id,feedback,again=True)
                else:
                    owner.notify(target_role,'query_completed',**feedback)
            if original:
                consumer=work.consumers[0]
                consumer.update(callback=complete,retire=retire)
            else:
                consumer=self._add_consumer(work,owner,target_role,complete,retire=retire)
                owner.log('work_shared',work_id=work.work_id,role=target_role,kind=work.kind,
                          origin_branch=work.state.branch_id,read_version=work.version)
            self.query_jobs[(*key,query_id)]=dict(sql=sql,helper=target_helper,work=work,attach=attach,
                                                  synchronous=synchronous,call_id=call_id)
            return consumer
        work=self.enqueue(state,role,'source_query','execution',
            lambda:self.runner.execute('query',root,cancellation=work.cancellation,cache_scope=state.branch_id,
                database=str(self.database.resolve()),sql=sql),None)
        attach(state,role,helper,original=True,synchronous=synchronous)
        work.query_id=query_id
        return None if synchronous else dict(queued=True,query_id=query_id)

    def _send_message(self,state,role,agent_id,message):
        if not message.strip():raise ValueError('Message must be nonempty')
        if role!='profiler':raise ValueError('Only Profiler sends Subagent assignments; use finish(message) to return findings')
        if agent_id not in state.subagents:
            agent_id=next((jid for jid in state.subagents
                if agent_id in self.subagents.jobs[jid].get('ancestor_ids',())),None)
        if agent_id is None:raise ValueError('Unknown attached Subagent ID')
        return self.subagents.message(self.subagents.jobs[agent_id],role,message)

    def _reply(self, state, role, session, report_id, message):
        report = state.reports.get(report_id)
        if report is None or report_id not in session.memory.reports:
            raise ValueError('Use the report_id of an objection delivered to this conversation.')
        return state.reply(role, report_id, message)

    def _build_test(self, state, role, session, call_id, suite, view, *, group_index=None):
        # Freeze the build inputs now: install_tests rewrites suite['path'] to the
        # collection revision and pops its own keys when this work completes, and a
        # forked branch must copy the directory that holds this build's cases.
        build_root = Path(suite['path']).parent
        builder = suite['path']
        updated_test_id = suite['updated_test_id']
        root = build_root / 'inputs'
        test = next(t for t in suite['tests'] if t['test_id'] == updated_test_id)
        construction_view = ProfileGraph.test_basis(view, test['target_ids'], test['basis_ids'])
        work=self.enqueue(state, role, 'test_construction', 'execution',
            lambda: self.runner.execute('build', root, cancellation=work.cancellation,
                builder=builder, profile=construction_view, source_columns=self.source_columns,
                test_ids=[updated_test_id]),
            lambda result: self._tests_built(state, session, call_id, suite, result, role=role, group_index=group_index),
            version=view['version'])
        def fork(branch, target_role):
            child_suite=self._relocate(suite,state.root,branch.root)
            child_session=self.sessions[(branch.branch_id,target_role)]
            def complete(result):
                self._copy_execution_files(build_root,state.root,branch.root)
                self._tests_built(branch,child_session,call_id,copy.deepcopy(child_suite),
                    self._relocate(result,state.root,branch.root),role=target_role,group_index=group_index)
            return self._add_consumer(work,branch,target_role,complete,fork=fork)
        work.consumers[0]['fork']=fork
        def copy_queued(branch,target_role):
            self._copy_execution_files(build_root,state.root,branch.root)
            self._build_test(branch,target_role,self.sessions[(branch.branch_id,target_role)],call_id,
                self._relocate(suite,state.root,branch.root),copy.deepcopy(view),group_index=group_index)
        work.copy_queued=copy_queued

    @staticmethod
    def _relocate(value, source, destination, *, path_field=False):
        if isinstance(value,dict):
            paths={'path','builder_path','input_dir','expected_path','record_path','cached_from','page_index'}
            immutable={'read_content','basis_content_key','input_content','expected_content','code_content',
                       'code','construction_content','observation_content','profile','view','args','calls','queue'}
            return {k:copy.deepcopy(v) if k in immutable else
                    ExecutionScheduler._relocate(v,source,destination,path_field=k in paths)
                    for k,v in value.items()}
        if isinstance(value,list):
            return [ExecutionScheduler._relocate(v,source,destination) for v in value]
        if isinstance(value,deque):
            return deque(ExecutionScheduler._relocate(v,source,destination) for v in value)
        if isinstance(value,tuple):
            return tuple(ExecutionScheduler._relocate(v,source,destination) for v in value)
        if isinstance(value,str) and path_field:
            try:
                path=Path(value)
                if path.is_absolute() and path.is_relative_to(source):
                    return str(destination/path.relative_to(source))
            except (ValueError,OSError):pass
        return copy.deepcopy(value)

    @staticmethod
    def _copy_execution_files(root, source, destination):
        if root.exists() and root.is_relative_to(source):
            target=destination/root.relative_to(source)
            shutil.copytree(root,target,dirs_exist_ok=True)

    @staticmethod
    def _carry_tests(source, destination):
        """Give a forked branch every suite revision its inherited tests refer to."""
        root = source.root / "artifacts" / "tests"
        if root.is_dir():
            shutil.copytree(root, destination.root / "artifacts" / "tests", dirs_exist_ok=True)

    @staticmethod
    def _construction_receipt(result):
        """The writer sees each case's tables and expectation as stored; the suite keeps the case records."""
        return dict(ok=True, cases=result['saved_cases']) if result['ok'] else result

    def _tests_built(self, state, session, call_id, suite, result, *, role="validator", group_index=None):
        batch = self.tool_batches.get((state.branch_id, role))
        if batch is not None and group_index is not None:
            group = batch['test_groups'][call_id]
            test = next(t for t in suite['tests'] if t['test_id'] == suite['updated_test_id'])
            installed = state.install_tests(suite, result['cases']) if result['ok'] else dict(installed=False)
            if result['ok'] and installed.get('installed') and installed.get('code_changed') and role in state.validator_agents:
                state.resolve_test_reports_by_test_edit([suite['updated_test_id']])
            if result['ok']:self._update_session_memory(state,role,session,state.round_views[role])
            installed.pop('code_changed', None)
            group['results'][group_index] = dict(test_id=test['test_id'], revision=test['revision'], **installed,
                                                construction=self._construction_receipt(result))
            if len(group['results']) == len(group['suites']):
                replies = [group['results'][i] for i in range(len(group['suites']))]
                batch['test_groups'].pop(call_id)
                self._tool_done(state, role, session, call_id, dict(tests=replies))
            return
        self._install_built_test(state, session, call_id, suite, result, role)

    def _install_built_test(self, state, session, call_id, suite, result, role):
        revision = next(t['revision'] for t in suite['tests'] if t['test_id'] == suite['updated_test_id'])
        installed = dict(installed=False)
        if result["ok"]:
            installed = state.install_tests(suite, result["cases"])
            if installed.get('installed') and installed.get('code_changed') and role in state.validator_agents:
                state.resolve_test_reports_by_test_edit([suite['updated_test_id']])
            self._update_session_memory(state,role,session,state.round_views[role])
        installed.pop('code_changed', None)
        self._tool_done(state, role, session, call_id,
                        dict(revision=revision, **installed, construction=self._construction_receipt(result)))

    def _pending_user_questions(self, state):
        """Questions in this lineage already own a place on the user channel.

        A prediction branch has received its assumed answer to the question it
        waited on, so that question is not pending in the branch.
        """
        lineage = []
        current = state
        while current is not None:
            lineage.append(current)
            current = self.states[current.parent] if current.parent is not None else None
        answered = {s.waited_request_id for s in lineage}
        for current in lineage:
            for request in current.waiting_requests.values():
                if request["name"] == "ask_user" and not request["finished"] and request["request_id"] not in answered:
                    yield request

    def _request(self, state, session, call_id, name, args, *, role='profiler'):
        pending=next((r for r in self._pending_user_questions(state)
                      if r['args'].get('question') == args.get('question')
                      and r['args'].get('options') == args.get('options')),None)
        if pending is not None:
            raise ValueError('The same question is already awaiting an answer; do not ask it again.')
        batch = self.tool_batches[(state.branch_id, role)]
        known = {r['request_id'] for r in session.memory.delivered_state.get('pending_user_questions', [])}
        known.update(batch.get('queued_user_requests', set()))
        new_questions = any(r['request_id'] not in known for r in self._pending_user_questions(state))
        new_answers = any(e['event'] == 'user_answer_received' for e in state.events[role])
        if new_questions or new_answers:
            # An in-flight response used an earlier question/answer view. Keep
            # its other tools, but let the Profiler inspect the new information
            # before placing another question on the real user channel.
            state.log('question_needs_reconsideration', question=args['question'])
            return dict(queued=False, reason='Question not sent: new answers or questions arrived during this turn. They are shown at the start of your next turn; ask again only if the decision is still open.')
        rid = 'request-' + str(len(self.requests)+1)
        deferred = name == "ask_user" and bool(state.assumptions)
        request = dict(request_id=rid, owner=state.branch_id, role=role, name=name, args=args, candidates=[],
                       next_option=0, finished=False, profile_version=state.graph.version,
                       view=copy.deepcopy(state.round_views["profiler"] or state.graph.read()), deferred=deferred, work=None,
                       session=session, call_id=call_id, ready_monotonic=time.monotonic(),
                       synchronous=True, clones=[])
        self.requests[rid] = request
        state.waiting_requests[rid] = request
        batch.setdefault('queued_user_requests', set()).add(rid)
        if not state.without_profiler:
            state.profile_done = False
        if deferred:
            state.deferred_questions.append(rid)
            state.log("question_deferred", request_id=rid, question=args["question"], options=args["options"],
                      assumption_ids=sorted(state.assumptions))
            return None
        self._launch_request(request)
        if name == "ask_user":
            return None
    def _launch_request(self, request):
        state = self.states[request["owner"]]
        rid, name, args = request["request_id"], request["name"], request["args"]
        request["deferred"] = False
        if rid in state.deferred_questions:
            state.deferred_questions.remove(rid)
        fn=lambda:self.task.ask_user(args['question'],args['options'])
        work=self.enqueue(state,'profiler','external_ask_user','external',fn,
            lambda result:self._request_finished(self.states[request['owner']],request,result))
        work.request_id = rid
        request["work"] = work
        state.log("external_request_queued",
                  request_id=rid, kind=name, args=args)

    def _request_finished(self, state, request, result):
        session, call_id = request["session"], request["call_id"]
        rid = request["request_id"]
        request["finished"] = True
        if request["name"] == "ask_user":
            chosen = next((c for c in request["candidates"] if c["option_index"] == result["option_index"]), None)
            self._cancel_candidates(request, keep=self.resolve(chosen["branch_id"]) if chosen else None)
        state.waiting_requests.pop(rid, None)
        kind='user_answer'
        scope=dict(coverage='answer_to_question',question=request['args']['question'])
        eid='answer-'+rid.removeprefix('request-')
        node=state.graph.record_evidence(kind,dict(result,question=request['args']['question'],options=request['args']['options']),
            dict(request_id=rid,request=request['args']),scope,evidence_id=eid)
        state.observations[eid]=node
        state.profile_changed()
        request["evidence_id"] = eid
        request["result"] = result
        candidates = copy.deepcopy(request["candidates"])
        if candidates:
            state.unmatched_requests[rid] = dict(request_id=rid, candidates=candidates, evidence_id=eid)
        state.log("external_result_received",
                  request_id=rid, evidence_id=eid, candidates=candidates,
                  started_monotonic=request["work"].started_at,
                  wait_ms=round((time.monotonic() - request["work"].started_at) * 1000),
                  option_index=result.get("option_index"), answer_text=result.get("text"))
        received=dict(request_id=rid,answer_id=eid,result=result,
                      question=request['args']['question'],options=request['args']['options'])
        if request['synchronous']:
            # Forks that inherited the waiting call receive the same answer there.
            for clone in (self.states[bid] for bid in request['clones']):
                if clone.active:
                    clone.observations[eid] = copy.deepcopy(node)
                    clone.record_delivered(request['role'], 'user_answer_received', **received)
                    self._tool_done(clone, request['role'], self.sessions[(clone.branch_id, request['role'])],
                                    call_id, received, again=True)
            state.record_delivered(request['role'], 'user_answer_received', **received)
            self._tool_done(state, request['role'], session, call_id, received, again=True)
        else:
            state.notify('profiler','user_answer_received',**received)
        if kind == "user_answer" and candidates:
            chosen = next((c for c in candidates if c["option_index"] == result["option_index"]
                           and self.resolve(c["branch_id"]).active), None)
            reason = (f"User selected preset option {result['option_index']}." if result["option_index"] is not None
                      else "User supplied a free-text answer; continue from that answer rather than an option branch.")
            self._match(state, dict(request_id=rid, branch_id=chosen["branch_id"] if chosen else "none",
                                   evidence_ids=[eid], reason=reason))

    def _schedule_predictions(self):
        if not self.settings["prediction"]:
            return
        for request in list(self.requests.values()):
            state = self.states[request["owner"]]
            if request["name"] != "ask_user" or request["finished"] or not state.active or request["deferred"]:
                continue
            if request["work"].started_at is None or request["work"].future.done():
                continue
            # A fork may start while the Profiler's tool batch is still open:
            # the branch inherits its pending calls, including a waited question.
            options = request["args"]["options"]
            while request["next_option"] < len(options):
                index = request["next_option"]
                self._start_branch(state, request, index)
                request["next_option"] += 1

    def _start_branch(self, state, request, option_index):
        # The scheduler is the single writer: graph, gaps, artifacts and coverage
        # come from one current parent state, including earlier resolved answers.
        view = state.graph.read()
        bid = f"branch-{len(self.states):05d}"
        option = request["args"]["options"][option_index]
        premise = json.dumps(dict(question=request["args"]["question"], assumed_answer=option), ensure_ascii=False)
        assumptions = dict(state.assumptions, **{bid: premise})
        branch = CollaborationState(self.task.workspace() / "branches" / bid, self.data, self.logger,
                                    branch_id=bid, parent=state.branch_id, initial=view, assumptions=assumptions,
                                    serial=self.serial, **self.ablation, parent_graph=state.graph)
        branch.source_coverage = copy.deepcopy(state.source_coverage)
        branch.pipeline_counter,branch.tests_counter=state.pipeline_counter,state.tests_counter
        branch.test_merge_conflicts = set(state.test_merge_conflicts)
        branch.observations=copy.deepcopy(state.observations)
        branch.answer_aliases=copy.deepcopy(state.answer_aliases)
        branch.waited_request_id = request["request_id"]
        answer_label = 'answer-' + request['request_id'].removeprefix('request-')
        assumed_evidence=answer_label+'-'+str(option_index+1)
        # The role-facing answer reference is deliberately the same short label
        # on every prediction branch.  Each branch resolves it locally to its
        # private conditional observation; once the branch is kept, that alias
        # continues through the private observation to the actual answer Evidence.
        branch.answer_aliases.setdefault(answer_label, assumed_evidence)
        assumed_node=branch.graph.record_evidence('user_answer',dict(question=request['args']['question'],options=request['args']['options'],answer=option),
            dict(request_id=request['request_id']),dict(coverage='conditional_answer',prediction_dependency=bid),evidence_id=assumed_evidence)
        branch.observations[assumed_evidence]=assumed_node
        branch.predicted_evidence_id=assumed_evidence
        branch.reports = copy.deepcopy(state.reports)
        branch.inherit_communication(state)
        for kind in ("pipeline", "tests"):
            artifact = copy.deepcopy(getattr(state, kind))
            if artifact:
                artifact.update(needs_review=True)
                setattr(branch, kind, artifact)
        # Retained tests keep the case inputs of the revision they were built in,
        # so every suite revision travels with the branch, not only its current one.
        self._carry_tests(state, branch)
        branch.profile_changed()
        branch.inherit_validations(state)
        self.states[bid] = branch
        self._copy_pending_queries(state, branch)
        self.subagents.inherit(state, branch)
        self.requirement_validators.inherit(state, branch)
        self._sessions(branch, parent=state)
        for role in branch.active_roles():
            if role=='synthesizer':self.workspaces.prepare(branch,role,branch._work_view(role,branch.graph.working()),inherit=state)
            self._inherit_role_work(state,branch,role)
        self._inherit_validation_work(state,branch)

        # The branch holds a copy of every call the parent is still waiting on.
        for waiting in state.waiting_requests.values():
            if waiting is not request and waiting['synchronous']:
                waiting['clones'].append(bid)
        assumed = dict(request_id=request['request_id'], answer_id=answer_label,
                       result=dict(answer=option, option_index=option_index),
                       question=request['args']['question'], options=request['args']['options'])
        if request['synchronous']:
            branch.record_delivered('profiler', 'user_answer_received', **assumed)
            self._tool_done(branch, 'profiler', self.sessions[(bid, 'profiler')], request['call_id'], assumed, again=True)
        else:
            branch.notify('profiler', 'user_answer_received', **assumed)
        for role in branch.active_roles():
            if role not in branch.validator_agents and (branch.branch_id,role) not in self.busy:
                branch.awake[role] = True
        candidate = dict(branch_id=bid, premise=premise, option_index=option_index, option=option)
        request["candidates"].append(candidate)
        branch.log("branch_created", request_id=request["request_id"], parent=state.branch_id,
                   premise=premise, option_index=option_index, option=option, assumption_ids=sorted(assumptions),
                   options_ready_monotonic=request["ready_monotonic"], question_deferred=request["deferred"])
        save_json(branch.root / "branch.json", dict(branch_id=bid, parent=state.branch_id,
                  request_id=request["request_id"], premise=premise, option_index=option_index, option=option, base_version=view["version"],
                  assumption_ids=sorted(assumptions)))
        return branch

    def _cancel_state(self, state, reason):
        if not state.active:
            return
        victims = [state]
        for parent in victims:
            victims.extend(s for s in self.states.values() if s.active and s.parent == parent.branch_id)
        ids = {s.branch_id for s in victims}
        for victim in victims:
            victim.active = False
            victim.awake = {r: False for r in victim.awake}
            victim.log("branch_invalidated" if victim.assumptions else "execution_context_stopped", reason=reason)
            for request in victim.waiting_requests.values():
                request.update(cancelled=True, finished=True)
            victim.waiting_requests.clear()
            victim.deferred_questions.clear()
            victim.unmatched_requests.clear()
        for victim in victims:
            self.workspaces.discard(victim.branch_id)
        errors = []
        for victim in victims:
            try:
                self.subagents.detach(victim, reason)
            except Exception as exc:
                victim.log("subagent_detach_failed", error=str(exc))
                errors.append(exc)
        # Release this context's consumption; keep physical work alive while
        # any other branch still requires its fork-time result.
        for pool, queue in self.queues.items():
            remaining = deque()
            for work in queue:
                if work.state.branch_id in ids:
                    self.retire_execution(work)
                    work.state.log("work_cancelled_before_start", work_id=work.work_id, reason=reason)
                else:
                    remaining.append(work)
            self.queues[pool] = remaining
        self.busy.difference_update(key for key in list(self.busy) if key[0] in ids)
        for key in list(self.tool_batches):
            if key[0] in ids:
                del self.tool_batches[key]
        self.validation_pending.difference_update(k for k in list(self.validation_pending) if k[0] in ids)
        for future, work in list(self.running.items()):
            if not any(self._consumer_live(c) for c in work.consumers):
                if future.cancel():
                    self.retire_execution(work)
                    self.running.pop(future)
                    work.state.log("work_cancelled_before_start", work_id=work.work_id, reason=reason)
                else:
                    work.state.log("work_cancellation_requested", work_id=work.work_id, kind=work.kind)
        for victim in victims:
            try:
                victim.cancellation.cancel()
            except Exception as exc:
                victim.log("branch_cancellation_failed", error=str(exc))
                errors.append(exc)
        if errors:
            raise ExceptionGroup("failed to stop discarded branch resources", errors)

    def _cancel_candidates(self, request, keep=None):
        for candidate in request["candidates"]:
            branch = self.resolve(candidate["branch_id"])
            if branch is not keep:
                try:
                    self._cancel_state(branch, "external result did not select this branch")
                except Exception as exc:
                    branch.log("candidate_cancellation_error", error=str(exc))

    def _match(self, state, args):
        rid = args["request_id"]
        if rid not in state.unmatched_requests:
            raise ValueError("request is not awaiting a prediction decision")
        request = self.requests[rid]
        if request["evidence_id"] not in args["evidence_ids"] or not args["reason"]:
            raise ValueError("matching must cite the actual result Evidence and explain the premise check")
        candidate = next((c for c in request["candidates"] if c["branch_id"] == args["branch_id"]), None)
        if args["branch_id"] != "none" and candidate is None:
            raise ValueError("choose ONE listed branch or none")
        selected_index = request["result"]["option_index"]
        if candidate and (selected_index is None or candidate["option_index"] != selected_index):
            raise ValueError("selected branch must correspond to the user's actual option")
        state.unmatched_requests.pop(rid)
        if candidate is None:
            self._cancel_candidates(request)
            state.log("prediction_missed", request_id=rid, reason=args["reason"])
            return dict(hit=False)
        selected = self.resolve(candidate["branch_id"])
        self._cancel_candidates(request, keep=selected)
        if not selected.active:
            raise ValueError("selected branch is inactive")
        confirmed = candidate["branch_id"]
        self.confirmed_assumptions.add(confirmed)
        # Replace the assumed answer with the real answer Evidence; everything
        # else the selected context built under the assumption stays as it is.
        for eid,node in state.observations.items():
            selected.observations.setdefault(eid,copy.deepcopy(node))
        actual_id=request['evidence_id']
        selected.answer_aliases.update(state.answer_aliases)
        predicted_ids={eid for eid,e in selected.observations.items()
                       if e.get('scope',{}).get('prediction_dependency')==confirmed}
        # Register even unselected observations: an already running model call
        # may select its delivered answer after confirmation. Its structural IDs
        # remain valid without resurrecting conditional evidence or forcing
        # the Agent to understand branches. Audit observations stay immutable.
        selected.confirm_answer_aliases(actual_id, predicted_ids)
        selected.graph.install(selected.answer_graph(selected.graph.read()))
        selected.graph.save_version('Confirm predicted answer')
        selected.assumptions = {k:v for k,v in selected.assumptions.items() if k not in self.confirmed_assumptions}
        selected.profile_changed()
        selected.profile_done = False
        # Keep the selected context and outstanding child requests, rather than rebuilding a branch
        # after the answer. This also preserves nested assumptions until their own result arrives.
        self.successors[state.branch_id] = selected.branch_id
        selected.parent = state.parent
        for role in selected.active_roles():
            key=(selected.branch_id,role)
            if key in self.workspaces.fork_files:
                self.workspaces.queue_files(selected,role,dict(self.workspaces.fork_files[key]),
                    self.workspaces.private_files(self.workspaces.root(state,role)))
        # Independently prepared questions keep their user-channel position after the hit.
        # Their option work must be rebuilt against the confirmed profile.
        for pending_id, pending in list(state.waiting_requests.items()):
            if pending_id == rid:
                continue
            self._cancel_candidates(pending)
            # A waited question still closes its call only where the selected
            # context inherited that call; otherwise the answer is a message.
            pending.update(owner=selected.branch_id, view=selected.graph.read(), candidates=[], next_option=0,
                           session=self.sessions[(selected.branch_id, "profiler")],
                           synchronous=pending['synchronous'] and selected.branch_id in pending['clones'], clones=[])
            selected.waiting_requests[pending_id] = pending
            state.waiting_requests.pop(pending_id)
            if pending["work"] is not None:
                work=pending['work']
                for consumer in list(work.consumers):
                    if consumer['state'] is state:
                        consumer['owner_token'].unregister(consumer['release'], wait=False)
                        consumer['released']=True
                        self._add_consumer(work,selected,consumer['role'],consumer['callback'])
                work.state = selected
            elif pending["deferred"]:
                selected.deferred_questions.append(pending_id)
        self._cancel_state(state, "selected prediction branch replaced this context")
        selected.log("prediction_hit", request_id=rid, selected_branch=selected.branch_id,
                     adopted_pipeline=selected.pipeline["revision"] if selected.pipeline else None,
                     adopted_tests=selected.tests["revision"] if selected.tests else None,
                     reason=args["reason"])
        if not selected.assumptions:
            # Questions held while the premise was unconfirmed now reach the
            # user; their calls stay open and their options fork as usual.
            for request_id in list(selected.deferred_questions):
                self._launch_request(self.requests[request_id])
        return dict(hit=True, selected_branch=selected.branch_id, review_required=True)

    def _schedule_validation(self):
        for state in list(self.states.values()):
            if not state.active:
                continue
            if not self.settings["concurrency"] and (not state.profile_done or state.awake["profiler"] or
                                                (state.branch_id, "profiler") in self.busy):
                continue
            for case in state.validation_cases():
                signature = state.signature(case)
                key = (state.branch_id, signature)
                if signature in state.validations:
                    record = state.validations[signature]
                    reviewed = record.setdefault("reviewed_versions", [record["profile_version"]])
                    if state.graph.version not in reviewed:
                        reviewed.append(state.graph.version)
                        save_json(Path(record["record_path"]), record)
                        state.log("validation_reused", validation_id=record["validation_id"],
                                  reason="same program, tests, inputs, expectations and task basis")
                    continue
                if key in self.validation_pending:
                    continue
                self.validation_pending.add(key)
                pipeline = {key: copy.deepcopy(state.pipeline[key]) for key in ('revision', 'path', 'basis_ids')}
                # A complete pipeline must return the whole target schema even
                # for a synthetic case; a partial one may implement only the
                # targets it has reported ready.
                partial = not state.pipeline['complete']
                tests_revision = state.tests['revision']
                applicable = [copy.deepcopy(t) for t in state.tests["tests"] if t["test_id"] in case["test_ids"]]
                vid = named_id(signature, 'validation')
                root = state.root / "validation" / vid
                meta = dict(validation_id=vid, signature=signature, profile_version=state.graph.version,
                            pipeline_revision=pipeline["revision"], tests_revision=tests_revision,
                            assumption_ids=sorted(state.assumptions), case=case, tests=applicable,
                            pipeline_basis_ids=pipeline["basis_ids"], record_path=str(root / "record.json"))
                work=self.enqueue(state, "framework", "black_box_validation", "execution", None,
                             lambda result, st=state, m=meta, k=key: self._validation_finished(st, m, k, result),
                             dependencies=[pipeline["revision"], tests_revision, case["input_content"]])
                # Bind each iteration's Work; execution may begin after the loop.
                work.fn=lambda c=case,p=pipeline,ts=applicable,r=root,w=work,st=state,pt=partial:self.runner.execute(
                    'validate',r,cancellation=w.cancellation,cache_scope=st.branch_id,case=c,pipeline=p['path'],
                    tests=ts,partial=pt)
                self._validation_fork_handler(work,state,meta,key,root)

    def _validation_fork_handler(self,work,state,meta,key,root):
        def fork(branch,role):
            child_key=(branch.branch_id,meta['signature'])
            self.validation_pending.add(child_key)
            child_meta=copy.deepcopy(meta)
            child_meta['record_path']=str(branch.root/'validation'/meta['validation_id']/'record.json')
            def complete(result):
                self._copy_execution_files(root,state.root,branch.root)
                self._validation_finished(branch,copy.deepcopy(child_meta),child_key,
                    self._relocate(result,state.root,branch.root))
            return self._add_consumer(work,branch,role,complete,fork=fork,
                                      retire=lambda:self.validation_pending.discard(child_key))
        work.consumers[0].update(fork=fork,retire=lambda:self.validation_pending.discard(key))

    def _inherit_validation_work(self,parent,branch):
        for work in list(self.running.values()):
            if work.kind!='black_box_validation':continue
            source=next((c for c in work.consumers if c['state'] is parent and self._consumer_live(c)),None)
            if source:self._share_work(work,source,branch,'framework')

    def _validation_finished(self, state, meta, key, result):
        if result.get('cache_hit'):
            state.log('execution_cache_hit', operation='validation', cache_key=result['cache_key'],
                      cached_from=result['cached_from'])
        self.validation_pending.discard(key)
        record = dict(meta, result=result)
        state.validations[meta["signature"]] = record
        save_json(Path(meta["record_path"]), record)
        self.logger.log_validation("validation_finished", dict(record, branch_id=state.branch_id), timeline_detail=dict(
            branch_id=state.branch_id, validation_id=meta["validation_id"],
            pipeline_revision=meta["pipeline_revision"], tests_revision=meta["tests_revision"], passed=result["ok"]))
        if not result['ok'] and meta['case'].get('diagnostic_only'):
            state.notify('synthesizer', 'validation_diagnostic', validation=record)
        if not result["ok"] and state.validation_feedback(record)["applicable"]:
            for test in record['tests']:
                if any(c['test_id'] == test['test_id'] and c.get('interface_diagnostic')
                       for c in result.get('checks', [])):
                    state.notify('validator', 'test_contract_error', test_ids=[test['test_id']],
                                 validation_id=meta['validation_id'])
            state.notify("synthesizer", "validation_failed", validation=record)

    def _submission(self):
        if not self.database_ready:return None
        state = self.resolve("main")
        if any((state.branch_id, r) in self.busy or state.awake[r] for r in state.active_roles()):
            return None
        cases = state.validation_cases()
        problems = state.submission_problems(cases)
        if problems:
            return None
        if not state.without_profiler:
            coverage = state.source_coverage.summary(state.graph.current)
            save_json(state.root / 'source_coverage' / 'status.json', coverage)
        # Scheduler is the only state writer: no graph/feedback mutation can interleave this gate.
        source = Path(state.pipeline["path"])
        destination = self.task.workspace() / "pipeline.py"
        shutil.copyfile(source, destination)
        save_json(self.task.workspace() / "submission.json", dict(
            branch_id=state.branch_id, profile_root=str(state.graph.root), profile_version=state.graph.version,
            pipeline_revision=state.pipeline["revision"], tests_revision=state.tests["revision"],
            validations=[state.signature(c) for c in cases]))
        state.completed = True
        state.log("submission_gate_passed", pipeline_revision=state.pipeline["revision"],
                  tests_revision=state.tests["revision"], validations=[state.signature(c) for c in cases])
        return destination

    def _progress_stamp(self, state, problems):
        """Everything whose change shows that some Agent or execution made progress."""
        return content_key([state.graph.current, state.graph.version,
                       state.pipeline and [state.pipeline['revision'], state.pipeline['needs_review']],
                       state.tests and [state.tests['revision'], state.tests['needs_review']],
                       sorted([r['validation_id'], r['result']['ok'], r.get('disputed', []), len(r.get('disputes', [])),
                               len(r.get('dispute_resolutions', []))] for r in state.validations.values()),
                       {gid: g['status'] for gid, g in state.reports.items()},
                       state.source_coverage.summary(state.graph.current), state.subagents,
                       state.profile_done, state.graph.merge_conflicts, problems])

    def _idle_reminder(self, state, kind, problems):
        """Count consecutive reminders without progress; exhausting them ends this context."""
        key = (state.branch_id, kind)
        stamp = self._progress_stamp(state, problems)
        previous, count = self.reminders.get(key, (None, 0))
        count = count + 1 if previous == stamp else 1
        self.reminders[key] = (stamp, count)
        limit = self.settings['max_idle_reminders']
        if count > limit:
            reason = (f'Agents stopped without resolving these conditions after {limit} idle reminders with no '
                      'intervening progress: ' + '; '.join(problems))
            state.log('idle_reminders_exhausted', kind=kind, reminders=limit, problems=problems)
            if state.assumptions:
                self._cancel_state(state, reason)
                return None
            raise MethodFailure(reason)
        state.log('idle_reminder', kind=kind, reminder=count, limit=limit, problems=problems)
        return count

    def _wake_parked(self, state, problems, reminder):
        note = f'Completion attempt {reminder} of {self.settings["max_idle_reminders"]}; resolve what is listed above.'
        task_problems = [p for p in problems if p.startswith(("Profiler", "Requirements without Target edges", "source format-Fact coverage", "source coverage", "unconfirmed", "consistency", "unanswered task reports", "external", "Task Profile merge conflicts"))]
        if task_problems and not state.without_profiler:
            premises = state.unconfirmed_premises()
            if state.profile_done:
                # These blockers need Profiler work, so the completed verification is reopened.
                state.profile_done = False
            state.notify("profiler", "task_review_remaining", problems=task_problems, note=note,
                         **(dict(unconfirmed_adopted_facts=premises,
                                 action='Establish each of these Facts with its supporting Evidence, or revise or '
                                        'delete it so that the work relying on it is reviewed; then call finish() again.') if premises else {}))
        if not state.pipeline or state.pipeline["needs_review"] or not state.pipeline["complete"]:
            reason = ('Create pipeline.py with write if it does not exist; otherwise update it with edit or write. '
                      'At the end of the round, call '
                      + ('finish() only when the saved pipeline implements the instruction. ' if state.without_profiler
                         else 'finish(completed_requirement_ids=[...]) only when the saved pipeline implements every '
                              'current semantic Requirement. ')
                      + ('Use report for missing task knowledge. ' if not state.without_profiler else '')
                      + 'Saving a file alone does not run tests.')
            state.notify("synthesizer", "pipeline_work_remaining", reason=reason, note=note)
        writers = ['synthesizer'] if state.without_validator else [r for r in state.validator_agents if not state.validator_agents[r]['removed']]
        for role in writers:
            pending = state.pending_test_work(role)
            if any(pending.values()):
                state.notify(role, 'test_work_remaining', **pending, note=note)
        obligations = self._failure_obligations(state)
        if obligations:
            state.notify("synthesizer", "pipeline_repair_remaining",
                         reason=self._render_obligations(obligations, gaps=not state.without_profiler,
                                                         joint=state.without_validator,
                                                         plain=state.without_profiler), note=note)

    def run(self):
        submitted = None
        try:
            # Profiler owns delegation.  Subagents are created only after the
            # Profiler explicitly calls spawn_agent for an independent task;
            # do not pre-populate the run with hidden work at startup.
            while True:
                self.wakeup.clear()
                self._settle_database()
                self._schedule_roles()
                self.subagents.schedule()
                self._launch()
                self._schedule_validation()
                self._launch()
                self._schedule_predictions()
                self._launch()
                result = self._submission()
                if result:
                    submitted = result
                    return result
                if not self.running and not any(self.queues.values()) and self.database_ready:
                    state = self.resolve("main")
                    cases = state.validation_cases()
                    problems = state.submission_problems(cases)
                    reminder = self._idle_reminder(state, 'stall', problems)
                    if reminder is None:
                        # The idle budget cancelled this context instead of
                        # ending the run; its agents are no longer schedulable.
                        continue
                    self._wake_parked(state, problems, reminder)
                    continue
                futures = list(self.running) + ([] if self.database_ready else [self.database_future])
                done = {future for future in futures if future.done()}
                if not done:
                    self.wakeup.wait()
                    continue
                if self.database_future in done:
                    self._settle_database()
                    done.remove(self.database_future)
                # Settle returned answers before applying any simultaneously completed
                # speculative result, so rejected branches stop at this boundary.
                for future in sorted(done, key=lambda f: self.running[f].kind != "external_ask_user"):
                    work = self.running.pop(future)
                    consumers=[c for c in work.consumers if self._consumer_live(c)]
                    if not consumers:
                        self.retire_execution(work)
                        try:
                            future.result()
                        except SimulatorFailure:
                            raise
                        except Exception as exc:
                            work.state.log("discarded_work_error", work_id=work.work_id, error=str(exc))
                        work.state.log("work_discarded", work_id=work.work_id,
                                       occupied_resource_ms=round((time.monotonic()-work.started_at)*1000),
                                       reason="owning context invalidated or superseded")
                        continue
                    try:
                        value = future.result()
                    except SimulatorFailure:
                        self._release_work(work)
                        raise
                    except Exception as exc:
                        self._release_work(work)
                        for consumer in consumers:
                            owner,role=consumer['state'],consumer['role']
                            if consumer['retire']:consumer['retire']()
                            if role.startswith('profiler/'):
                                self.subagents.fail(self.subagents.jobs[role.split('/',1)[1]],f'{type(exc).__name__}: {exc}')
                            elif owner.assumptions:
                                self._cancel_state(owner,f'branch work failed: {type(exc).__name__}: {exc}')
                            else:raise
                        continue
                    if work.response_session is not None:
                        work.state.log("response_snapshot_started", work_id=work.work_id,
                                       role=work.role, kind=work.kind)
                        work.response_snapshot=work.response_session.context_snapshot()
                        work.state.log("response_snapshot_finished", work_id=work.work_id,
                                       role=work.role, kind=work.kind)
                    self._release_work(work)
                    for consumer in consumers:
                        if self._consumer_live(consumer):
                            if consumer['role'].startswith('profiler/'):
                                consumer['state'].log('subagent_callback_started',
                                    work_id=work.work_id, role=consumer['role'])
                            consumer['callback'](copy.deepcopy(value))
                            if consumer['role'].startswith('profiler/'):
                                consumer['state'].log('subagent_callback_finished',
                                    work_id=work.work_id, role=consumer['role'])
                    for consumer in work.consumers:
                        if not self._consumer_live(consumer) and consumer['retire']:consumer['retire']()
                    # Returned tool batches can immediately continue their owner.
                    # The normal loop still discovers new roles and other work.
                    for consumer in consumers:
                        owner,role=consumer['state'],consumer['role']
                        if not owner.active:continue
                        if role.startswith('profiler/'):
                            self.subagents.schedule()
                        elif role in owner.active_roles():
                            self._enqueue_role(owner, role)
                # Deliver all already-finished results before preparing the next
                # inference, then launch without traversing branches again.
                self._launch()
        finally:
            cleanup_started = time.monotonic()
            cleanup_errors = []
            self.database_cancellation.cancel()
            self.database_pool.shutdown(wait=True, cancel_futures=True)
            for state in list(self.states.values()):
                try:
                    self._cancel_state(state, "run ended")
                except Exception as exc:
                    cleanup_errors.append(exc)
            for queue in self.queues.values():
                for work in queue:
                    work.state.log("work_cancelled_before_start", work_id=work.work_id, reason="run ended")
            for pool in self.pools.values():
                pool.shutdown(wait=True, cancel_futures=True)
            for future, work in self.running.items():
                try:
                    future.result()
                except Exception as exc:
                    work.state.log("discarded_work_error", work_id=work.work_id, error=str(exc))
                work.state.log("work_discarded", work_id=work.work_id, reason="run ended before result adoption")
            self.logger.log_state(
                "cleanup_finished",
                dict(
                    duration_ms=round((time.monotonic() - cleanup_started) * 1000),
                    cleanup_errors=[str(exc) for exc in cleanup_errors],
                ),
            )
            if cleanup_errors and submitted is None:
                raise ExceptionGroup("run cleanup could not cancel every branch", cleanup_errors)
