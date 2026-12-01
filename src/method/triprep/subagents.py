"""Source-analysis assistants with blocking queries and Evidence-only edits."""
import copy
from method.triprep.common import AgentSession, parse_tool_calls
from method.triprep.cancellation import BranchCancellation
from method.triprep.context import render_tool_feedback
from method.triprep.profile_graph import ProfileGraph
from method.triprep.task_data import agent_task
from method.triprep import profiler
from method.triprep.prompts import load_role_prompt

EVIDENCE_EDIT = profiler.tool('edit',dict(changes=dict(profiler.records(dict(
    op=dict(type='string',enum=['add']),kind=dict(type='string',enum=['evidence']),id=profiler.TEXT)),minItems=1)),guide='evidence_edit')
ASSISTANT_READ = profiler.tool('read',dict(id=dict(profiler.TEXT,description='Omit for your task view; otherwise the ID of a record in it or of one of your finished queries.'),
                                        offset=dict(type='integer',minimum=0)),required=[],guide='assistant_read')
ASSISTANT_QUERY = profiler.tool('query',dict(sql=profiler.QUERY['function']['parameters']['properties']['sql']),guide='assistant_query')
ASSISTANT_FINISH = profiler.tool('finish',dict(message=profiler.TEXT),guide='assistant_finish')
TOOLS = [ASSISTANT_READ, EVIDENCE_EDIT, ASSISTANT_QUERY, ASSISTANT_FINISH]

class ProfilerSubagents:
    def __init__(self,scheduler): self.scheduler,self.jobs=scheduler,{}

    def spawn(self,state,view,args,parent_session=None,call_id=None):
        if state.without_profiler: raise ValueError('Assistants disabled without Profiler')
        if not args['message'].strip(): raise ValueError('Describe the independent assignment')
        jid='sub-'+str(len(self.jobs)+1);role='profiler/'+jid
        graph={k:copy.deepcopy(view[k]) for k in ('evidence','facts','requirements','targets','edges')}
        graph['facts']={}
        graph['requirements']={k:v for k,v in graph['requirements'].items() if k in state.framework_requirement_ids()}
        graph['evidence']={k:v for k,v in graph['evidence'].items() if v['kind'] in {'instruction','source_schema','target_schema'}}
        ids=set(graph['evidence'])|set(graph['requirements'])|set(graph['targets'])
        graph['edges']={k:e for k,e in graph['edges'].items() if {e['source'],e['target']}<=ids}
        graph['version']=view['version']
        graph=ProfileGraph.public(graph)
        assignment=dict(message=args['message'],
            task=ProfileGraph.content(graph),source_metadata={table:dict(columns=data['columns'],row_column=data['row_column'])
                for table,data in self.scheduler.source_metadata.items()})
        for existing in self.jobs.values():
            # A scan session is reusable only inside the branch that created it.
            # Prediction branches must not share its mutable conversation, query
            # queue, observations, or assistant findings.
            if (existing['status'] in {'ready','running','complete'}
                    and existing['assignment']==assignment
                    and existing.get('origin_branch_id', existing['workspace_state'].branch_id) == state.branch_id):
                state.subagents[existing['id']]=existing['status']
                return dict(agent_id=existing['id'],running=existing['status']!='complete',reused=True,
                            **(dict(message=existing['completion']) if existing['status']=='complete' else {}))
        session=AgentSession(load_role_prompt('profiler_subagent',idle_limit=self.scheduler.settings['max_idle_reminders']),
            agent_task(self.scheduler.data,source_columns=self.scheduler.source_columns,source_metadata=self.scheduler.source_metadata),self.scheduler.logger.agent('profiler',state.branch_id,subagent_id=jid),
            self.scheduler.token_counter,prefix_key=str(self.scheduler.data['task_id'])+':a:'+jid,
            max_result_chars=self.scheduler.config['tools']['max_result_chars'])
        job=dict(id=jid,role=role,state=state,workspace_state=state,origin_branch_id=state.branch_id,status='ready',message=args['message'],
            view=graph,steps=0,session=session,cancellation=BranchCancellation(),busy=False,
            messages=[],evidence={},observations={},completion=None,assignment=assignment)
        self.jobs[jid]=job;state.subagents[jid]='pending'
        job['evidence_store']=ProfileGraph.evidence_workspace(state.root/'assistant_evidence'/jid,graph,self.scheduler.logger)
        session.observe('assignment',agent_id=jid,parent_agent='profiler',message=args['message'])
        state.log('profiler_subagent_spawned',subagent_id=jid,message=args['message'])
        return dict(agent_id=jid,running=True)

    def schedule(self):
        # Discarded branch callbacks are never adopted, so they cannot clear
        # busy through _result(). Only live jobs consume delegation capacity;
        # the scheduler still counts draining requests against the LLM pool.
        running=sum(w.kind=='subagent_reasoning' and any(self.scheduler._consumer_live(c) for c in w.consumers)
                    for w in list(self.scheduler.running.values())+list(self.scheduler.queues['llm']))
        # A failure can return a waited report, letting the Profiler's batch
        # continue and start another Subagent while this loop runs.
        for job in list(self.jobs.values()):
            if running>=self.scheduler.config['profiler_subagent']['max_parallel']:break
            if job['busy'] or job['status'] not in {'ready','running'} or not job['state'].active:continue
            if job['steps']>=self.scheduler.config['profiler_subagent']['max_steps']:
                self.fail(job,'Subagent step budget exhausted');continue
            job['steps']+=1;job['busy']=True;job['status']='running';running+=1
            work=self.scheduler.enqueue(job['state'],job['role'],'subagent_reasoning','llm',
                None,lambda message,j=job:self._result(j,message))
            # The scheduler's model settings already keep each response to one tool call.
            cfg=self.scheduler.config
            work.fn=lambda j=job,w=work:j['session'].step(self.scheduler.client,cfg,
                cfg['profiler_subagent'],TOOLS,
                self.scheduler.logger.agent('profiler',j['state'].branch_id,subagent_id=j['id']),
                cancellation=w.cancellation, work_id=w.work_id)
            job['last_work_id'] = work.work_id
            work.prepare=lambda j=job:self._prepare(j)
            work.response_session=job['session']
            work.consumers[0]['fork']=lambda branch,role,w=work:self._fork_reasoning(w,branch,role)

    def execution_discarded(self, job_id, state):
        """Release a Subagent whose physical reasoning work lost its consumer."""
        job = self.jobs.get(job_id)
        if job is None or not job.get('busy'):
            return
        job['busy'] = False
        if state.active:
            job['status'] = 'ready'
            state.subagents[job_id] = 'pending'
        else:
            job['status'] = 'cancelled'
            state.subagents[job_id] = 'cancelled'

    def _fork_reasoning(self,work,branch,role):
        clone=self.jobs[role.split('/',1)[1]]
        clone.update(busy=True,status='running')
        def complete(message):
            clone['session'].receive_shared_response(work.response_snapshot)
            self._result(clone,message)
        return self.scheduler._add_consumer(work,branch,role,complete,
            fork=lambda child,child_role:self._fork_reasoning(work,child,child_role))

    def _prepare(self,job):
        if job['messages']:
            job['session'].observe('messages',messages=job['messages']);job['messages']=[]
        job['session'].seal_fork_context()

    def _result(self,job,message):
        try:
            calls=parse_tool_calls(message,{t['function']['name'] for t in TOOLS})
            if len(calls)!=1:raise ValueError('exactly one tool call is required per turn')
        except (ValueError,TypeError) as exc:
            reason = str(exc)
            job['session'].add_protocol_error(message, reason)
            job['busy'] = False
            failures = job.get('protocol_failures', 0) + 1
            job['protocol_failures'] = failures
            # An assistant that keeps returning prose or malformed calls
            # cannot make source-data progress. Park it as failed after the
            # same small idle budget used by the parent scheduler instead of
            # burning its entire 60-step allowance.
            if failures >= self.scheduler.settings['max_idle_reminders']:
                self.fail(job, 'Repeated Subagent protocol errors: ' + reason)
            return
        job['calls']=list(calls);self._next(job)

    def _next(self,job):
        if not job['calls']:
            job['session'].seal_fork_context()
            job['busy']=False
            return
        cid,name,args=job['calls'].pop(0)
        if name=='query':job['query_tool_work_id']='query-tool-'+job['id']+'-'+cid
        job['state'].log('tool_started',role=job['role'],tool=name,call_id=cid,
                         profile_version=job['view'].get('version', job['state'].graph.version),
                         parent_work_id=job.get('last_work_id'),
                         **(dict(tool_work_id=job['query_tool_work_id']) if name=='query' else {}))
        schema=next(t['function']['parameters'] for t in TOOLS if t['function']['name']==name)
        try:
            from method.triprep.tool_schema import normalize_arguments
            args=normalize_arguments(schema,args)
            profiler.validate_arguments(schema,args)
            state=job['state']
            if name=='query':
                job['blocking_query_call']=cid
                try:
                    self.scheduler._queue_query(state,job['role'],args['sql'],helper=job)
                except Exception:
                    job.pop('blocking_query_call',None)
                    raise
                # Keep this tool exchange open until its actual query result.
                # Only this Subagent is blocked; the scheduler keeps working.
                return
            elif name=='read':result=self.scheduler._read_profile(state,job['session'],helper=job,**args)
            elif name=='edit':
                changes=args['changes']
                if not changes or any(c['op']!='add' or c['kind']!='evidence' or set(c)!={'op','kind','id'} for c in changes):
                    raise ValueError('You may only add Evidence, using your own finished query IDs')
                if any(c['id'] not in job['observations'] for c in changes):
                    raise ValueError('Use your own completed query IDs')
                state.observations.update(copy.deepcopy(job['observations']))
                state.graph.edit(changes,state.observations,state.source_coverage,evidence_only=True)
                for change in changes:
                    eid=change['id']
                    job['evidence'][eid]=copy.deepcopy(job['observations'][eid])
                    job['view']['evidence'][eid]=copy.deepcopy(job['observations'][eid])
                result=dict(added_evidence_ids=[c['id'] for c in changes])
            elif name=='finish':
                if not args['message'].strip():raise ValueError('Provide your findings, selected Evidence IDs and remaining uncertainty in message')
                if job.get('pending_queries'):raise ValueError('Queries are still pending; finish only after query returns')
                if job['messages']:raise ValueError('The Profiler sent a new message during this turn; it is shown at the start of your next turn. Answer it, then call finish again.')
                if not any(e.get('scope',{}).get('successful') for e in job['evidence'].values()):
                    raise ValueError('Select useful successful query Evidence before finish; a summary is not source evidence')
                job['completion']=args['message']
                job['status']='complete'
                state.subagents[job['id']]='complete'
                self._report(job,'assistant_finished',dict(agent_id=job['id'],message=args['message'],
                                                           evidence_ids=list(job['evidence'])))
                state.log('profiler_subagent_finished',role=job['role'],subagent_id=job['id'],
                          profile_version=job['view'].get('version', state.graph.version))
                result={}
            else:raise ValueError('Unsupported tool')
        except (ValueError,TypeError,KeyError) as exc:
            result=dict(error=str(exc))
        self._done(job,cid,result,name=name)

    def query_completed(self,job,result):
        """Return a blocking query through its original native tool call."""
        cid=job.pop('blocking_query_call')
        self._done(job,cid,result,name='query')

    def _done(self,job,cid,result,*,name):
        if 'error' not in result:
            job['protocol_failures'] = 0
        terminal=name=='finish' and not result
        job['session'].add_tool_result(cid,'' if terminal else render_tool_feedback(result,job['session'].memory,self.scheduler.config['tools']['max_result_chars']))
        job['state'].log('tool_finished',role=job['role'],call_id=cid,
                         profile_version=job['view'].get('version', job['state'].graph.version),
                         parent_work_id=job.get('last_work_id'),
                         **({} if terminal else dict(result=result)))
        self._next(job)

    def fail(self,job,error):
        job['status']='failed';job['busy']=False
        state=job['state']
        if state.active:
            state.subagents[job['id']]='failed'
            self._report(job,'assistant_failed',dict(agent_id=job['id'],error=error,
                note='Take over unfinished work or delegate it again; failure grants no coverage.'))

    def _report(self,job,event,report):
        """spawn_agent returns at once, so every report reaches the Profiler as a message."""
        job['state'].notify('profiler',event,**report)

    def message(self,job,sender,message):
        if job['status'] in {'failed','cancelled'}:
            raise ValueError('This Subagent is '+job['status']+'; delegate remaining work with spawn_agent.')
        resumed=job['status']=='complete'
        job['messages'].append(dict(sender=sender,message=message))
        if resumed:
            job.update(status='ready',steps=0,message=message)
            job['completion']=None
            job['assignment']=dict(job['assignment'],message=message)
            state=job['state']
            state.subagents[job['id']]='pending'
            state.profile_done=False
        return dict(delivered=True,resumed=resumed)

    def _clone_for_branch(self, source, branch):
        """Fork an assistant conversation instead of sharing it across branches."""
        jid='sub-'+str(len(self.jobs)+1)
        logger=self.scheduler.logger.agent('profiler',branch.branch_id,subagent_id=jid)
        clone=dict(source)
        clone.update(id=jid, role='profiler/'+jid, state=branch, workspace_state=branch,
                     origin_branch_id=branch.branch_id, origin_parent_id=source['id'],
                     ancestor_ids=set(source.get('ancestor_ids',())) | {source['id']},
                     cancellation=BranchCancellation(),
                     busy=False, status=(source['status'] if source['status'] in {'failed','cancelled'}
                                        else 'complete' if source['status']=='complete' else 'ready'),
                     steps=0, messages=copy.deepcopy(source.get('messages', [])),
                     observations=copy.deepcopy(source.get('observations', {})),
                     evidence=copy.deepcopy(source.get('evidence', {})), pending_queries=set())
        # A prediction branch inherits the running Subagent and receives its
        # eventual report through the normal message path.
        blocking=source.get('blocking_query_call') is not None
        if blocking:
            clone['calls']=copy.deepcopy(source.get('calls',[]))
            clone.update(busy=True,status='running')
        else:
            clone.pop('calls', None)
        clone['session']=source['session'].fork(logger,pending_tools=blocking)
        clone['view']=copy.deepcopy(source['view'])
        clone['assignment']=copy.deepcopy(source['assignment'])
        clone['evidence_store']=ProfileGraph.evidence_workspace(branch.root/'assistant_evidence'/jid,clone['view'],self.scheduler.logger)
        self.jobs[jid]=clone
        branch.subagents[jid]=clone['status']
        branch.log('profiler_subagent_forked',role=clone['role'],subagent_id=jid,
                   origin_subagent_id=source['id'])
        if blocking:
            branch.log('tool_started',role=clone['role'],tool='query',
                       call_id=clone['blocking_query_call'],tool_work_id=clone['query_tool_work_id'],
                       parent_work_id=clone.get('last_work_id'))
        self.scheduler._copy_pending_queries(source['state'],branch,source_helper=source,helper=clone)
        for work in list(self.scheduler.running.values()):
            if work.kind!='subagent_reasoning':continue
            consumer=next((c for c in work.consumers if c['state'] is source['state'] and
                           c['role']==source['role'] and self.scheduler._consumer_live(c)),None)
            if consumer:self.scheduler._share_work(work,consumer,branch,clone['role'])
        return clone

    def inherit(self,parent,branch):
        for jid in parent.subagents:
            source=self.jobs.get(jid)
            if source is None: continue
            self._clone_for_branch(source,branch)

    def detach(self,state,reason):
        for jid in state.subagents:
            job=self.jobs[jid]
            job['status']='cancelled'
            job['busy']=False
            job['cancellation'].cancel()
    def in_progress(self,state):return any(self.jobs[j]['status'] in {'ready','running'} for j in state.subagents)
    def step_inventory(self,state):return [dict(agent_id=j,status=self.jobs[j]['status'],message=self.jobs[j]['message']) for j in state.subagents]
    def describe(self,state):return dict(assistants=self.step_inventory(state))
