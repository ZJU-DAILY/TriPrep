"""Versioned Task Profile and a colocated append-only Evidence store."""
from __future__ import annotations
import copy
import json
import os
import subprocess
import threading
from pathlib import Path
from runtime.content import named_id
from method.triprep.context import summarize_evidence

COLLECTIONS = ("evidence", "facts", "requirements", "targets", "edges")
PROFILE_COLLECTIONS = ("facts", "requirements", "targets", "edges")
# A format Fact counts one raw-value category in each listed column of one source table.
FORMAT_FIELDS = frozenset({"table", "columns", "count"})
_EVIDENCE_STORAGE_FIELDS = frozenset({
    "content_ref", "page_index", "record_path", "cache_key", "cached_from",
})

def save_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

def node_read_path(node_id):
    return 'profile/' + named_id(node_id, 'node-' + node_id) + '.json'

def target_nodes(task):
    nodes = {}
    for table in task["target_schemas"]:
        tid = table["target_id"]
        nodes[tid] = dict(id=tid, table_id=tid, column_name=None, dtype=None)
        for col in table["columns"]:
            cid = f"{tid}.{col['name']}"
            nodes[cid] = dict(id=cid, table_id=tid, column_name=col["name"], dtype=col["type"])
    return nodes


def schema_requirement_ids(task):
    """Return the framework-owned Requirements induced by target schemas.

    These IDs are structural identifiers, not a classifier for Requirement
    prose.  The corresponding nodes are created from the declared schema
    before the Profiler's first round.
    """
    ids = set()
    for table in task["target_schemas"]:
        tid = table["target_id"]
        ids.add(f"schema-table:{tid}")
        ids.update(f"schema-column:{tid}:{col['name']}" for col in table["columns"])
    return ids


def is_schema_requirement_id(node_id):
    return isinstance(node_id, str) and (node_id.startswith("schema-table:") or
                                          node_id.startswith("schema-column:"))

class ProfileGraph:
    # Every prediction branch has its own worktree, but all worktrees share
    # the same Git object database. Serialize Git commands in this process so
    # concurrent edits cannot wait forever on Git's repository lock.
    _git_lock = threading.RLock()
    @staticmethod
    def _evidence_content(record):
        """Return the immutable evidence meaning without branch-local storage paths."""
        if not isinstance(record, dict):
            return record
        return {key: copy.deepcopy(value) for key, value in record.items()
                if key not in _EVIDENCE_STORAGE_FIELDS}

    @classmethod
    def _same_evidence(cls, left, right):
        """Compare evidence semantically so shared work is idempotent per branch.

        Query/answer records can be materialized in separate branch directories.
        Their page and record paths are private storage details and must not turn
        a repeated selection of the same immutable observation into an edit.
        """
        return cls._evidence_content(left) == cls._evidence_content(right)

    @classmethod
    def evidence_workspace(cls,root,view,logger):
        """System-owned Evidence store for an assistant, with no publication repository."""
        store=cls.__new__(cls)
        store.root,store.logger=Path(root),logger
        store.unversioned=False
        store.current={k:copy.deepcopy(view[k]) for k in COLLECTIONS}
        store._version=view.get('version') or 0
        return store

    def __init__(self, root, targets, logger, initial=None, *, parent_graph=None, unversioned=False):
        self.root, self.logger = Path(root), logger
        # One Task Profile without published versions: a serial run and a run
        # without a Profiler both keep exactly one basis that never changes.
        self.unversioned = unversioned
        self.pending_reviews = set(parent_graph.pending_reviews) if parent_graph else set()
        self.merge_conflicts = copy.deepcopy(parent_graph.merge_conflicts) if parent_graph else {}
        self._version = parent_graph.version if parent_graph else 0
        self._refs = dict(parent_graph._refs) if parent_graph else {}
        self._parsed_version = self._parsed_graph = None
        self.current = copy.deepcopy({k:initial[k] for k in COLLECTIONS}) if initial else dict(
            evidence={}, facts={}, requirements={}, targets=targets, edges={})
        if parent_graph:
            self.root.parent.mkdir(parents=True, exist_ok=True)
            branch_name = 'prediction-' + str(len(parent_graph._git('worktree','list','--porcelain').split('worktree ')))
            parent_graph._git("worktree", "add", "-b", branch_name, str(self.root.resolve()), parent_graph._refs[parent_graph.version])
            self._git_namespace = branch_name
        else:
            self._git_namespace = 'main'
            self.root.mkdir(parents=True, exist_ok=True)
            self._git("init", "--quiet")
        self.install(self.current)
        # The scheduler calls initialize_version_zero() after installing the
        # complete system-created task profile. v0 is the initial profile
        # delivered to Profiler; it must not wake downstream roles.

    def initialize_version_zero(self):
        """Persist the complete system-created initial profile as v0."""
        if self.version != 0 or self._refs:
            raise ValueError('Task Profile v0 has already been initialized')
        self._store('Initialize Task Profile v0', 0)
        if self.unversioned:
            # One Task Profile, so there is no version lane.
            return
        # v0 is a real, immutable Task Profile snapshot.  Keep the same
        # publication event shape as later edits for uniform timeline logging.
        # It deliberately does not notify or wake downstream roles.
        profile = self.working()
        parts = self.root.parts
        branch = parts[parts.index('branches') + 1] if 'branches' in parts else 'main'
        result = dict(version=0, version_name='v0', changed_ids=[],
                      affected_ids=[], review_ids=[])
        self.logger.log_details(
            'profile_published',
            dict(before=profile, after=profile, branch_id=branch),
            timeline_detail=dict(result, branch_id=branch, profile_version=0),
        )

    def _git(self, *args):
        env = {
            k: v for k, v in os.environ.items()
            if k not in {
                "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
            }
        }
        with self._git_lock:
            result = subprocess.run(
                [
                    "git",
                    "-c", "user.name=TriPrep Runtime",
                    "-c", "user.email=runtime@triprep.invalid",
                    "-c", "core.autocrlf=false",
                    "-c", "commit.gpgsign=false",
                    "-c", f"core.hooksPath={os.devnull}",
                    "-C", str(self.root.resolve()),
                    *args,
                ],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        if result.returncode:
            raise ValueError(result.stderr.strip())
        return result.stdout.strip()

    def _store(self, message, number):
        self._git("add", "-f", "--", "task_profile")
        self._git("commit", "--quiet", "--allow-empty", "-m", message)
        # Git owns its object identities; project code does not calculate hashes.
        self._refs[number] = self._git("rev-parse", "HEAD")
        # Worktrees share Git tags, but Agent-visible versions are branch-local.
        self._git("tag", self._git_namespace + "/v" + str(number))

    @property
    def version(self):
        return self._version

    def read(self):
        return dict(copy.deepcopy(self.current), version=None if self.unversioned else self.version)

    def working(self, version=None):
        number = self.version if version is None else version
        return dict(self.published(self._parsed(number)), version=None if self.unversioned else number)

    def stored(self,version=None):
        return copy.deepcopy(self._parsed(self.version if version is None else version))

    def _parsed(self, number):
        """Parse a stored version once; callers receive copies of this immutable Git content."""
        if self._parsed_version != number:
            self._parsed_graph = json.loads(self._git('show',self._refs[number]+':task_profile'))
            self._parsed_version = number
        return self._parsed_graph

    @staticmethod
    def nodes(g):
        return {k:v for kind in ("facts", "requirements") for k,v in g[kind].items()}

    @classmethod
    def public(cls, g):
        """Attach only referenced Evidence to the published task basis."""
        nodes = cls.nodes(g)
        evidence_ids = {edge['source'] for edge in g['edges'].values()
                        if edge['kind'] == 'directed' and edge['target'] in nodes
                        and edge['source'] in g['evidence']}
        result = {k:copy.deepcopy(g[k]) for k in PROFILE_COLLECTIONS}
        result['evidence'] = {eid:copy.deepcopy(record) for eid,record in g['evidence'].items()
                              if eid in evidence_ids}
        if 'version' in g:result['version'] = g['version']
        return result

    @classmethod
    def profiler_view(cls, g):
        """Keep initial input IDs discoverable without broadcasting unused observations."""
        result = cls.public(g)
        result['evidence'].update({eid:copy.deepcopy(e) for eid,e in g['evidence'].items()
                                   if e['kind'] in {'instruction', 'source_schema', 'target_schema'}})
        return result

    def published(self, g):
        return self.public(g)

    @classmethod
    def content(cls, g):
        result = {k:{nid:{f:v for f,v in n.items() if f != "status"} for nid,n in g[k].items()}
                  for k in ("facts", "requirements", "targets")}
        nodes = cls.nodes(g)
        result["edges"] = {k:copy.deepcopy(e) for k,e in g["edges"].items() if e["kind"] == "directed"
                           and e["source"] in nodes}
        return result

    def install(self, graph):
        self.current = {k:copy.deepcopy(graph[k]) for k in COLLECTIONS}
        save_json(self.root / "task_profile", self.current)

    def validate_edit(self, graph):
        self._validate(graph)
        if graph['targets'] != self.current['targets']:
            raise ValueError('Targets are system-owned')
        for nid,node in self.current['requirements'].items():
            if is_schema_requirement_id(nid) and graph['requirements'].get(nid) != node:
                raise ValueError('Preserve framework schema Requirement ' + nid)
        errors = [nid + ': ' + problem for nid in self.nodes(graph) if self.established(graph,nid)
                  and (problem := self.confirmation_problem(graph,nid))]
        if errors:
            raise ValueError('These nodes cannot be established yet; keep them as hypothesis or give them the missing '
                             'parents: ' + '; '.join(errors))

    def edit(self, changes, observations, coverage, *, evidence_only=False, basis=None):
        if not changes:
            raise ValueError('Provide at least one edit')
        evidence_edit = all(change['kind'] == 'evidence' for change in changes)
        base = copy.deepcopy(basis) if basis is not None and not evidence_edit else self.read()
        # An Agent may still be reasoning against an older round view.
        # Validate its operations against the delivered view, then merge the
        # resulting changes; do not reinterpret a valid add as an update.
        base['evidence'] = {**copy.deepcopy(base['evidence']), **copy.deepcopy(self.current['evidence'])}
        graph = copy.deepcopy(base)
        graph.pop('version',None)
        touched = set()
        for change in changes:
            kind, op, nid = change['kind'], change['op'], change['id']
            if kind not in COLLECTIONS or op not in {'add','update','delete'}:
                raise ValueError('Unknown edit kind or operation')
            if evidence_only and (kind != 'evidence' or op != 'add'):
                raise ValueError('Assistants may add Evidence only; send candidate knowledge to the main Profiler')
            if kind == 'targets' or kind == 'requirements' and is_schema_requirement_id(nid):
                raise ValueError('Targets and schema Requirements are system-owned')
            if kind == 'evidence':
                if op != 'add' or set(change) != {'op','kind','id'}:
                    raise ValueError('Evidence accepts only add with a completed query/answer ID')
                if nid not in observations:
                    raise ValueError('Unknown or undelivered observation ID: ' + nid)
                candidate = copy.deepcopy(observations[nid])
                existing = graph['evidence'].get(nid)
                if existing is not None:
                    if not self._same_evidence(existing, candidate):
                        raise ValueError('Evidence is append-only and its original content is immutable: ' + nid)
                    # Keep the already installed record, including its private
                    # branch-local storage references. Re-selecting an
                    # immutable observation is a no-op.
                    continue
                graph['evidence'][nid] = candidate
                continue
            if op == 'delete':
                if set(change) != {'op','kind','id'} or nid not in graph[kind]:
                    raise ValueError('Delete needs only op, kind and an existing id')
                del graph[kind][nid]
                graph['edges'] = {eid:e for eid,e in graph['edges'].items() if nid not in {e['source'],e['target']}}
                touched.add(nid)
                continue
            if op == 'add' and nid in graph[kind] or op == 'update' and nid not in graph[kind]:
                raise ValueError('Use add for a new id and update for an existing id: ' + nid)
            if kind == 'edges':
                allowed = {'op','kind','id','source','target','relation','text'}
                if set(change)-allowed:
                    raise ValueError('Edge edits use source, target, relation and text')
                node = copy.deepcopy(graph[kind].get(nid,dict(id=nid)))
                for key,value in change.items():
                    if key not in {'op','kind','id'}:
                        node[{'relation':'kind','text':'description'}.get(key,key)] = value
            else:
                allowed = {'op','kind','id','subject','text','status','parents'}
                if kind == 'facts':allowed |= FORMAT_FIELDS | {'type'}
                if set(change)-allowed:
                    raise ValueError(f"{nid}: unsupported fields for {kind}: {sorted(set(change)-allowed)}. Facts and "
                                     "Requirements take subject, text, status and parents; type, table, columns and count "
                                     "belong to format Facts only; source, target and relation belong to edges only.")
                node = copy.deepcopy(graph[kind].get(nid,dict(id=nid,status='hypothesis')))
                node.update({k:v for k,v in change.items() if k not in {'op','kind','id','parents'}})
                if kind == 'facts' and node.get('type') == 'semantic':
                    for key in FORMAT_FIELDS:node.pop(key,None)
                if 'parents' in change:
                    parents = change['parents']
                    if not parents or len(parents) != len(set(parents)):
                        raise ValueError(f'{nid}: parents must be a nonempty list of distinct IDs')
                    graph['edges'] = {eid:e for eid,e in graph['edges'].items()
                                      if not (e['kind']=='directed' and e['target']==nid)}
                    for parent in parents:
                        eid = named_id([parent,nid],'support-'+nid)
                        graph['edges'][eid] = dict(id=eid,source=parent,target=nid,kind='directed',description='Declared parent of '+nid)
            graph[kind][nid] = node
            touched.add(nid)
        # Explain the commonest reference mistakes once the whole list is applied.
        for change in changes:
            permitted = {'facts': ('evidence',), 'requirements': ('evidence', 'facts')}.get(change['kind'], ())
            references = [('parent', p) for p in change.get('parents') or []] + [
                (field, change[field]) for field in ('source', 'target') if change['kind'] == 'edges' and field in change]
            for field, ref in references:
                if ref in observations and ref not in graph['evidence']:
                    raise ValueError(f"{change['id']}: {field} {ref} is a finished result but not Evidence yet; put "
                                     f"{{op: 'add', kind: 'evidence', id: '{ref}'}} before this operation in the same edit.")
                found = next((k for k in ('evidence', 'facts', 'requirements', 'targets') if ref in graph[k]), None)
                if field == 'parent' and found is not None and found not in permitted:
                    raise ValueError(f"{change['id']}: {ref} ({found}) cannot be a parent of a {change['kind'][:-1]}. "
                                     "A Fact's parents are Evidence; a Requirement's parents are Evidence or Facts. "
                                     "Requirements that must agree are joined by a consistency edge, which is not a parent.")
        self.validate_edit(graph)
        coverage.validate_facts(graph)
        if evidence_edit:
            self.install(graph)
            return dict(added_evidence_ids=[change['id'] for change in changes],
                        profile_changed=False)
        before = self.working()
        concurrent = any(base[k] != self.current[k] for k in PROFILE_COLLECTIONS)
        conflicts = {}
        if concurrent:
            merged = self.adopt(graph, base, coverage=coverage)
            conflicts = merged['conflicts']
            if not merged.get('applied', True):
                # The merged profile would be invalid, so nothing was saved. Do
                # not publish a version or let named reports count as settled.
                return dict(profile_changed=False, conflict_ids=sorted(conflicts),
                            conflicts=self.conflict_details(),
                            note='The merged Task Profile would be invalid, so none of these edits were saved; '
                                 'the reports you named stay open. Resolve the conflicts listed below with explicit edits.')
        else:
            self.install(graph)
        graph = self.current
        delta = self.impact(before,graph)
        self.pending_reviews.update(delta['review_ids'])
        self.pending_reviews.intersection_update(self.nodes(graph))
        self.pending_reviews.difference_update(n for n in touched if n not in self.nodes(graph) or self.established(graph,n))
        for nid in touched:
            if nid not in conflicts:self.merge_conflicts.pop(nid,None)
        result = self.save_version('Edit Task Profile',force=True)
        if conflicts:
            result['conflict_ids'] = sorted(conflicts)
            result['conflicts'] = self.conflict_details()
            result['note'] = 'Task edits disagree. Resolve the supplied retained and incoming values with supported edits; independent edits were preserved.'
        return result

    def conflict_details(self):
        """Concrete task alternatives, without execution-line terminology."""
        return {nid: dict(collection=record['collection'],
                          retained=copy.deepcopy(self.current[record['collection']].get(nid)),
                          incoming=copy.deepcopy(record.get('main')),
                          **(dict(reason=record['reason']) if record.get('reason') else {}))
                for nid, record in self.merge_conflicts.items()}

    def save_version(self, message, *, force=False):
        before = self.working()
        stored = self.stored()
        if not force and all(self.current[k] == stored[k] for k in PROFILE_COLLECTIONS):
            if self.unversioned:
                return dict(unchanged=True, changed_ids=[], affected_ids=[], review_ids=[])
            return dict(version=self.version,version_name='v'+str(self.version),unchanged=True,
                        changed_ids=[],affected_ids=[],review_ids=[])
        number = self.version + 1
        self._store(message,number)
        self._version = number
        impact = self.impact(before, self.working())
        if self.unversioned:
            # The commit is an internal audit record; a single-profile run
            # publishes no version and downstream reads the one current basis.
            return impact
        result = dict(version=self.version,version_name='v'+str(self.version),**impact)
        parts = self.root.parts
        branch = parts[parts.index('branches') + 1] if 'branches' in parts else 'main'
        self.logger.log_details('profile_published',dict(before=before,after=self.working(),branch_id=branch),
                                timeline_detail=dict(result,branch_id=branch))
        return result

    def adopt(self, formal, base, *, coverage=None):
        original = self.read()
        graph = copy.deepcopy(original)
        conflicts = {}
        for kind in COLLECTIONS:
            for key in base[kind].keys() | formal[kind].keys():
                old, main, branch = base[kind].get(key), formal[kind].get(key), graph[kind].get(key)
                # Evidence is immutable meaning, but its page/content paths are
                # materialized inside each branch's private workspace. Treat
                # those storage-only differences as equal during adoption so a
                # shared query is not turned into a merge conflict.
                equal = (self._same_evidence if kind == 'evidence' else lambda a, b: a == b)
                if equal(main, old):
                    continue
                if not equal(branch, old) and not equal(branch, main):
                    conflicts[key] = dict(collection=kind, main=main, branch=branch)
                    continue
                if main is None:
                    graph[kind].pop(key,None)
                else:
                    graph[kind][key] = copy.deepcopy(main)
        ids = set(graph["evidence"]) | set(self.nodes(graph)) | set(graph["targets"])
        graph["edges"] = {k:e for k,e in graph["edges"].items() if {e["source"],e["target"]} <= ids}
        pairs={}
        for key,edge in list(graph['edges'].items()):
            pair=(edge['kind'], *sorted((edge['source'],edge['target']))) if edge['kind']=='consistency' else (edge['kind'],edge['source'],edge['target'])
            if pair in pairs:
                existing=pairs[pair]
                if graph['edges'][existing]['description']!=edge['description']:
                    conflicts[existing]=dict(collection='edges',main=edge,branch=graph['edges'][existing])
                del graph['edges'][key]
            else:pairs[pair]=key
        for nid in self.nodes(graph):
            if self.established(graph,nid) and not self.can_confirm(graph,nid):
                self.nodes(graph)[nid]["status"] = "hypothesis"
        applied = True
        try:
            self._validate(graph)
            if coverage is not None:coverage.validate_facts(graph)
        except ValueError as exc:
            # Preserve a valid branch when independently valid edits cannot combine.
            # Keep every incoming change as a concrete Profiler responsibility.
            for kind in COLLECTIONS:
                equal = (self._same_evidence if kind == 'evidence' else lambda a, b: a == b)
                for nid in base[kind].keys() | formal[kind].keys():
                    if (not equal(base[kind].get(nid), formal[kind].get(nid))
                            and not equal(original[kind].get(nid), formal[kind].get(nid))):
                        conflicts[nid] = dict(collection=kind,main=formal[kind].get(nid),
                            branch=original[kind].get(nid),reason=str(exc))
            graph=original
            applied = False
        # A conflict is a difference between the current branch value and the
        # formal value at the merge boundary.  Drop records already resolved by
        # a later adoption before retaining genuinely unresolved conflicts.
        self.prune_conflicts(graph)
        self.merge_conflicts.update(conflicts)
        self.pending_reviews.update(self.impact(original,graph)['review_ids'])
        self.pending_reviews.intersection_update(self.nodes(graph))
        self.install(graph)
        return dict(merged=True, applied=applied, conflicts=conflicts, **self.impact(base,graph))

    def prune_conflicts(self, graph=None):
        """Remove merge records whose current value now equals the formal value.

        Conflict records are bookkeeping, not immutable profile nodes.  They
        must disappear when a later merge rebases the branch onto the same
        value; retaining them makes a resolved prediction conflict look like a
        permanent blocker to the Profiler.
        """
        current = self.current if graph is None else graph
        remaining = {}
        for key, record in self.merge_conflicts.items():
            collection = record.get('collection')
            if collection in COLLECTIONS:
                current_item = current[collection].get(key)
                main_item = record.get('main')
                same = (
                    self._same_evidence(current_item, main_item)
                    if collection == 'evidence'
                    else current_item == main_item
                )
                if same:
                    continue
            remaining[key] = record
        self.merge_conflicts = remaining
        return remaining

    def record_evidence(self, kind, content, source_ref, scope, *, evidence_id=None):
        if kind not in {"instruction", "source_schema", "target_schema", "query_result", "user_answer"}:
            raise ValueError("unknown Evidence kind")
        purpose = {'query_result': 'query',
                   'user_answer': 'answer', 'source_schema': 'source-schema',
                   'target_schema': 'target-schema', 'instruction': 'instruction'}[kind]
        source = source_ref if isinstance(source_ref, dict) else {}
        table = source.get('table_id') or source.get('request_id') or next(iter(scope.get('columns', {})), '')
        eid = evidence_id or named_id([kind, content, source_ref, scope],
                       purpose + ('-' + table if table else ''))
        if eid in self.current["evidence"]:
            return copy.deepcopy(self.current['evidence'][eid])
        path = self.root / "evidence" / (eid + ".json")
        # Preserve complete provenance locally; only a short summary enters the graph view.
        save_json(path, dict(content=content, source_ref=source_ref, scope=scope))
        from method.triprep.evidence_pages import write_pages
        readable = content
        if kind == 'query_result':
            from method.triprep.context import query_observation
            readable = query_observation(content)
            if isinstance(source_ref,dict) and 'sql' in source_ref:
                readable=dict(sql=source_ref['sql'],result=readable)
        if kind == 'user_answer' and isinstance(content, dict):
            readable = dict(question=content.get('question') or scope.get('question'),
                            options=content.get('options',[]),
                            answer=summarize_evidence(kind, content, source_ref))
        page_index = write_pages(path.with_suffix('.pages'), readable)
        origin = source_ref if isinstance(source_ref, str) else str(source_ref.get("request_id", source_ref.get("table_id", "input")))
        return dict(id=eid, kind=kind, content_ref=str(path.resolve()), page_index=page_index,
            content=summarize_evidence(kind, content, source_ref), source_ref=origin, scope=scope)

    def add_evidence(self, kind, content, source_ref, scope, **kwargs):
        node=self.record_evidence(kind,content,source_ref,scope,**kwargs)
        g = self.read()
        g['evidence'][node['id']] = node
        self.install(g)
        return node['id']

    def bootstrap_schema_requirements(self, task, evidence_id):
        """Install deterministic schema Requirements before the first round.

        Initialization publishes structure/type constraints for every Agent.
        """
        g = self.read()
        requirements = {}
        edges = {}

        for table in task["target_schemas"]:
            tid = table["target_id"]
            table_req = f"schema-table:{tid}"
            requirements[table_req] = dict(
                id=table_req,
                subject=f"Target table {tid}",
                text=f"The output must contain target table {tid} with exactly the columns declared by its target schema.",
            )
            edge_id = named_id([evidence_id, table_req, tid], 'schema-support-' + tid)
            edges[edge_id] = dict(id=edge_id, source=evidence_id, target=table_req,
                                  kind="directed", description="The declared target schema establishes this table requirement.")
            edge_id = named_id([table_req, tid], 'schema-target-' + tid)
            edges[edge_id] = dict(id=edge_id, source=table_req, target=tid,
                                  kind="directed", description="The table requirement constrains this target table.")
            requirements[table_req]["status"] = "established"
            for col in table["columns"]:
                cid = f"{tid}.{col['name']}"
                req_id = f"schema-column:{tid}:{col['name']}"
                requirements[req_id] = dict(
                    id=req_id,
                    subject=f"Target column {cid}",
                    text=f"In the returned Pandas DataFrame, target column {cid} must contain " +
                         ("finite real numeric values or null; strings (including empty strings) and booleans are not numbers. "
                          "Numeric values must serialize as decimal or scientific numeric text; a/b fraction notation is invalid. "
                          "Numeric representation and rounding follow the semantic Requirements. "
                          if col['type'] == 'number' else "strings or null. ") +
                         "Null is permitted by the type checker; its business validity is determined by semantic Requirements. "
                         "A null writes as an empty CSV cell; raw source empty strings are preserved on input.",
                )
                edge_id = named_id([evidence_id, req_id, cid], 'schema-support-' + cid)
                edges[edge_id] = dict(id=edge_id, source=evidence_id, target=req_id,
                                      kind="directed", description="The declared target schema establishes this column requirement.")
                edge_id = named_id([req_id, cid], 'schema-target-' + cid)
                edges[edge_id] = dict(id=edge_id, source=req_id, target=cid,
                                      kind="directed", description="The column requirement constrains this target column.")
                requirements[req_id]["status"] = "established"
        if not requirements:
            return []
        for rid, node in requirements.items():
            if rid in g["requirements"] and g["requirements"][rid] != node:
                raise ValueError(f"schema Requirement ID collision: {rid}")
            g["requirements"][rid] = node
        for eid, edge in edges.items():
            if eid in g["edges"] and g["edges"][eid] != edge:
                raise ValueError(f"schema edge ID collision: {eid}")
            g["edges"][eid] = edge
        self._validate(g)
        self.install(g)
        # The scheduler persists the fully assembled system profile as v0
        # after source schemas have been added.  Do not publish or wake
        # downstream roles during bootstrap.
        return sorted(requirements)

    @classmethod
    def _validate(cls, g):
        kinds = {}
        for kind in COLLECTIONS[:-1]:
            for key, node in g[kind].items():
                if not isinstance(key,str) or not key.strip() or not isinstance(node,dict) or node.get('id') != key:
                    raise ValueError('Each node must be an object with its nonempty stable string id equal to its key')
                if key in kinds:
                    raise ValueError(f"node ID {key!r} is used by both {kinds[key]} and {kind}; IDs are unique across "
                                     "Evidence, Facts, Requirements and Targets. Choose a new ID or update the existing node.")
                kinds[key] = kind
                if kind in {"facts", "requirements"}:
                    required = {'id', 'subject', 'text', 'status'}
                    allowed_fields = required | (FORMAT_FIELDS | {'type'} if kind == 'facts' else set())
                    problems = [f"missing {sorted(required - set(node))}"] if not required <= set(node) else []
                    if set(node) - allowed_fields:
                        problems.append(f"unsupported {sorted(set(node) - allowed_fields)}")
                    problems += [f"{field} is empty" for field in ('subject', 'text')
                                 if field in node and (not isinstance(node[field],str) or not node[field].strip())]
                    if problems:
                        raise ValueError(f"{kind[:-1].capitalize()} {key!r} needs nonempty id, subject and text: "
                                         + "; ".join(problems))
                    if node["status"] not in {"hypothesis", "established"}:
                        raise ValueError(f"{key}: status must be hypothesis or established")
                    if kind == 'facts':
                        if node.get('type','semantic') not in {'semantic','format'}:
                            raise ValueError(key + ': Fact type must be semantic or format')
                        if node.get('type') == 'format':
                            columns = node.get('columns')
                            problems = [f'missing {field}' for field in ('table', 'columns', 'count') if field not in node]
                            if 'table' in node and (not isinstance(node['table'], str) or not node['table']):
                                problems.append('table must be a source table ID')
                            if 'columns' in node and (not isinstance(columns, list) or not columns or len(set(map(str, columns))) != len(columns)
                                                      or any(not isinstance(c, str) or not c for c in columns)):
                                problems.append('columns must be a nonempty list of distinct source column names')
                            if 'count' in node and (type(node['count']) is not int or node['count'] < 0):
                                problems.append('count must be a nonnegative integer')
                            if problems:
                                raise ValueError(key + ': a format Fact needs table, columns and count, where count is the '
                                                 'number of cells in this category in each listed column: ' + '; '.join(problems))
                        elif FORMAT_FIELDS & node.keys():
                            raise ValueError(key + ': table, columns and count belong to format Facts only; set type="format" '
                                             'or leave these fields out')
        allowed = {("evidence", "facts"), ("evidence", "requirements"),
                   ("facts", "requirements"), ("requirements", "targets")}
        pairs = {}
        edge_errors = []
        for key, e in g["edges"].items():
            fields = {"id", "source", "target", "kind", "description"}
            if not isinstance(e,dict) or any(not isinstance(v,str) for v in e.values()):
                raise ValueError('Each edge must be an object with string fields')
            if set(e) != fields:
                raise ValueError(f"edge {key!r} needs exactly id, source, target, kind, description; "
                                 f"missing {sorted(fields - set(e))}, unsupported {sorted(set(e) - fields)}")
            a, b = e["source"], e["target"]
            if key in kinds:
                raise ValueError(f"edge ID {key!r} is already used in {kinds[key]}; choose a distinct edge ID")
            if key != e["id"] or not e["description"].strip():
                raise ValueError(f"edge {key!r} needs a stable id and a nonempty description")
            if a not in kinds or b not in kinds or a == b:
                problems = []
                if a not in kinds:
                    problems.append(f"unknown source {a!r}")
                if b not in kinds:
                    problems.append(f"unknown target {b!r}")
                if a == b:
                    problems.append(f"source and target are both {a!r}")
                edge_errors.append(f"edge {key!r}: " + ", ".join(problems))
                continue
            if e["kind"] == "consistency":
                if kinds[a] not in {"facts", "requirements"} or kinds[b] not in {"facts", "requirements"}:
                    edge_errors.append(f"edge {key!r}: consistency edges connect Facts and Requirements only; got {a!r} ({kinds[a]}) and {b!r} ({kinds[b]})")
                    continue
                pair = (e["kind"], *sorted((a, b)))
            else:
                if e["kind"] != "directed" or (kinds[a], kinds[b]) not in allowed:
                    edge_errors.append(f"edge {key!r}: directed edges only allow E-F, E-R, F-R and R-T; got {a!r} ({kinds[a]}) -> {b!r} ({kinds[b]}). "
                                       "Fact/Requirement relationships use consistency edges; data premises use Fact->Requirement")
                    continue
                pair = (e["kind"], a, b)
            if pair in pairs:
                edge_errors.append(f"duplicate edge endpoints: {key} and {pairs[pair]} both connect {a} to {b} ({e['kind']}); "
                                   "keep one edge per endpoint pair. If one already exists in the Task Profile, remove "
                                   "the other from your file. Use parents to manage support links")
                continue
            pairs[pair] = key
        if edge_errors:
            raise ValueError("Invalid edge endpoints: " + "; ".join(edge_errors))

        # A semantic Requirement is only meaningful when it is scoped to at
        # least one declared output Target.  The generic parent check below
        # catches orphaned nodes, but it cannot catch a Requirement that has
        # valid Evidence/Fact parents and simply forgot its Target child.  Do
        # this check while validating the proposed edit so such an edit is
        # rejected atomically before a profile version can be published.
        missing_targets = []
        for requirement_id in g["requirements"]:
            if is_schema_requirement_id(requirement_id):
                continue
            has_target = any(
                edge["kind"] == "directed"
                and edge["source"] == requirement_id
                and edge["target"] in g["targets"]
                for edge in g["edges"].values()
            )
            if not has_target:
                missing_targets.append(requirement_id)
        if missing_targets:
            raise ValueError(
                "Every semantic Requirement needs at least one directed Target child: "
                + ", ".join(sorted(missing_targets))
            )

        # Keep the graph invariant explicit even though the permitted node
        # type order already rules out most cycles.  Consistency edges are
        # undirected annotations and are intentionally excluded from this
        # topological check.
        indegree = {node_id: 0 for node_id in kinds}
        outgoing = {node_id: [] for node_id in kinds}
        for e in g["edges"].values():
            if e["kind"] == "consistency":
                continue
            outgoing[e["source"]].append(e["target"])
            indegree[e["target"]] += 1
        orphans = [nid for nid,degree in indegree.items() if kinds[nid] != 'evidence' and degree == 0]
        if orphans:
            raise ValueError('Every non-Evidence node needs a directed parent: ' + ', '.join(orphans))
        queue = [node_id for node_id, degree in indegree.items() if degree == 0]
        visited = 0
        while queue:
            node_id = queue.pop()
            visited += 1
            for target in outgoing[node_id]:
                indegree[target] -= 1
                if indegree[target] == 0:
                    queue.append(target)
        if visited != len(indegree):
            raise ValueError("directed task graph must be acyclic")

    @classmethod
    def descendants(cls, g, ids):
        found = set(ids)
        while True:
            expanded = found | {e["target"] for e in g["edges"].values()
                               if e["kind"] != "consistency" and e["source"] in found}
            if expanded == found:
                return found
            found = expanded

    @classmethod
    def ancestor_view(cls, g, work_ids):
        """Return the public induced view needed for the supplied work nodes.

        Agent views follow directed prerequisites backwards.  Evidence is kept
        only when its directed Evidence edge reaches a selected Fact or Requirement;
        Establishment status is removed from downstream delivery by the role projection.
        """
        selected = set(work_ids)
        changed = True
        while changed:
            changed = False
            for edge in g["edges"].values():
                if edge["kind"] != "consistency" and edge["target"] in selected and edge["source"] not in selected:
                    selected.add(edge["source"])
                    changed = True

        node_collections = {kind: {key: copy.deepcopy(value) for key, value in g[kind].items()
                                   if key in selected}
                            for kind in ("facts", "requirements", "targets")}
        evidence_ids = {edge["source"] for edge in g["edges"].values()
                        if edge["kind"] == "directed" and edge["source"] in g["evidence"]
                        and edge["target"] in selected}
        node_collections["evidence"] = {key: copy.deepcopy(value) for key, value in g["evidence"].items()
                                        if key in evidence_ids}
        node_collections["edges"] = {key: copy.deepcopy(edge) for key, edge in g["edges"].items()
                                     if edge["source"] in selected and edge["target"] in selected}
        return dict(version=g.get("version", 0), **node_collections)

    @classmethod
    def impact(cls, before, after):
        before_content, after_content = cls.content(before), cls.content(after)
        changed = set()
        for kind in ("facts", "requirements", "targets"):
            changed.update(k for k in before[kind].keys() | after[kind].keys()
                           if before_content[kind].get(k) != after_content[kind].get(k))
        old_edges, new_edges = before_content["edges"], after_content["edges"]
        for key in old_edges.keys() | new_edges.keys():
            old, new = old_edges.get(key), new_edges.get(key)
            if old != new:
                for edge in (old, new):
                    if edge:
                        changed.update((edge["source"], edge["target"]))
        affected = cls.descendants(before, changed) | cls.descendants(after, changed)
        review = {end for graph in (before, after) for e in graph["edges"].values()
                  if e["kind"] == "consistency" and {e["source"], e["target"]} & affected
                  for end in (e["source"], e["target"])}
        for key in before["edges"].keys() | after["edges"].keys():
            if before["edges"].get(key) != after["edges"].get(key):
                for graph in (before, after):
                    edge = graph["edges"].get(key)
                    if edge and edge["kind"] == "consistency":
                        review.update((edge["source"], edge["target"]))
        return dict(changed_ids=sorted(changed), affected_ids=sorted(affected), review_ids=sorted(review))

    @classmethod
    def established(cls, g, node_id):
        return cls.nodes(g).get(node_id, {}).get("status") == "established"

    @classmethod
    def confirmation_problem(cls, g, nid):
        supports = [g["evidence"][e["source"]] for e in g["edges"].values()
                    if e["kind"] == "directed" and e["source"] in g["evidence"] and e["target"] == nid
                    and g["evidence"][e["source"]].get("scope",{}).get("successful") is not False]
        if nid in g["facts"]:
            return ("an established Fact needs the instruction, a source schema, a successful query result or an answer "
                    "among its parents") if not any(
                e["kind"] in {"instruction", "user_answer", "source_schema", "query_result"} for e in supports) else None
        origins = {e["kind"] for e in supports}
        problems = []
        if not origins & {"instruction", "user_answer", "target_schema"}:
            problems.append("an established Requirement needs the instruction, the target schema or an answer among its "
                            "parents; Facts alone cannot establish it")
        # Evidence origin is structural; whether its content supports the prose is
        # the Profiler's responsibility, never a string-matching rule in the framework.
        pending = [e["source"] for e in g["edges"].values()
                   if e["kind"] == "directed" and e["source"] in g["facts"]
                   and e["target"] == nid and not cls.established(g, e["source"])]
        if pending:
            problems.append("its parent Facts must be established first: " + ", ".join(pending)
                            + "; until then keep this Requirement as hypothesis")
        return "; ".join(problems) or None

    @classmethod
    def can_confirm(cls, g, nid):
        return cls.confirmation_problem(g, nid) is None

    @classmethod
    def reference_problems(cls, g, target_ids, basis_ids):
        """Name each misplaced or unknown ID so the caller can correct it."""
        names = dict(evidence='an Evidence', facts='a Fact', requirements='a Requirement', targets='a Target', edges='an edge')
        def where(nid, expected):
            kind = next((k for k in COLLECTIONS if nid in g[k]), None)
            return f"{nid!r} is {names[kind]} ID, not {expected}" if kind else f"{nid!r} is not in this round's Task Profile"
        problems = ([where(nid, 'a Fact or Requirement') for nid in basis_ids if nid not in cls.nodes(g)]
                    + [where(nid, 'a Target') for nid in target_ids if nid not in g["targets"]])
        if problems:
            return ("; ".join(problems) + ". Use IDs from the task knowledge you received, including its Fact catalog "
                    "and Requirement catalog. Nothing was changed.")
        return None

    @classmethod
    def basis(cls, g, target_ids, basis_ids):
        problem = cls.reference_problems(g, target_ids, basis_ids)
        if problem:
            raise ValueError(problem)
        return cls.ancestor_view(g, set(target_ids) | set(basis_ids))

    @classmethod
    def test_basis(cls, g, target_ids, basis_ids):
        """Read explicit test premises and target types without sibling rules."""
        problem = cls.reference_problems(g, target_ids, basis_ids)
        if problem:
            raise ValueError(problem)
        result = cls.basis(g, [], basis_ids)
        schema_ids = {e['source'] for e in g['edges'].values()
                      if e['target'] in target_ids and is_schema_requirement_id(e['source'])}
        schema = cls.ancestor_view(g, schema_ids)
        for kind in COLLECTIONS:
            result[kind].update(schema[kind])
        result['targets'].update({tid:copy.deepcopy(g['targets'][tid]) for tid in target_ids})
        selected = set(result['evidence']) | set(cls.nodes(result)) | set(result['targets'])
        result['edges'] = {eid:copy.deepcopy(e) for eid,e in g['edges'].items()
                           if {e['source'], e['target']} <= selected}
        return result

    @classmethod
    def diff(cls, before, after, *, current=None):
        changes = {}
        for kind in COLLECTIONS + ('fact_catalog', 'requirement_catalog'):
            old, new = before.get(kind, {}), after.get(kind, {})
            added = {k: v for k, v in new.items() if k not in old}
            updated = {k: v for k, v in new.items() if k in old and v != old[k]}
            deleted = sorted(old.keys() - new.keys())
            if added or updated or deleted:
                outside = []
                if current is not None:
                    source_kind = {'fact_catalog':'facts', 'requirement_catalog':'requirements'}.get(kind, kind)
                    outside = [nid for nid in deleted if nid in current[source_kind]]
                    deleted = [nid for nid in deleted if nid not in current[source_kind]]
                changes[kind] = dict(added=added, updated=updated, deleted=deleted)
                if outside:
                    changes[kind]['out_of_view'] = outside
        return dict(base_version=before["version"], version=after["version"], changes=copy.deepcopy(changes), **cls.impact(before, after))
