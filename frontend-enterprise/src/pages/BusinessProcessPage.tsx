import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';

import AppHeader from '../components/AppHeader';
import { api, streamPost, TENANT_ID } from '../api/client';
import { employeeDisplayName, employeeDisplayNameWithCreator } from '../employee';
import type { AgentProfileRead } from '../types';

export type BusinessProcessPageProps = {
  currentUser: { display_name?: string; username: string };
  isAdmin: boolean;
  onLogout: () => void;
};

type Dict = Record<string, unknown>;

type NodeFormField = { key: string; label?: string; type?: string; required?: boolean; options?: string[] };
type NodeArtifact = { key: string; name?: string; required?: boolean; kind?: string };
type NodeCheck = { key: string; label?: string; required?: boolean };

type ProcessNode = {
  node_id: string;
  type: string;
  name: string;
  instruction?: string;
  assignee?: { type: string; ref: string; mode: string };
  executor?: { mode: string; agent_id?: string; sop_skill_id?: string; instruction?: string };
  form?: NodeFormField[];
  artifacts?: NodeArtifact[];
  checks?: NodeCheck[];
  admission?: { require_artifacts?: boolean; require_checks?: boolean; require_approval?: boolean };
  sla?: { duration_seconds?: number; escalate_to?: string; escalate_ref?: string };
  reject_to?: string | null;
  subprocess?: { definition_key: string; input_mapping?: Record<string, string> };
  join_policy?: string;
};

type AssistantDraft = {
  id: string;
  kind: string;
  title?: string;
  summary?: string;
  status?: string;
  payload: Dict;
  warnings?: string[];
  missing_info?: string[];
};

type AssistantTurnResult = {
  reply: string;
  questions?: string[];
  drafts?: AssistantDraft[];
  warnings?: string[];
};

type AssistantPreview = {
  definition: ProcessDefinition;
  reply: string;
  warnings: string[];
  questions: string[];
  source: 'flow' | 'stage';
};

type EdgeSelection = { kind: 'edge'; index: number } | { kind: 'reject'; source: string } | null;
type TriggerSelection = { kind: 'manual' } | { kind: 'config'; index: number } | null;
type VisualEdge = { kind: 'edge'; index: number; source: string; target: string; condition?: Dict | null; label?: string }
  | { kind: 'reject'; source: string; target: string; label: string };

type ProcessEdge = {
  source: string;
  target: string;
  condition?: Dict | null;
  priority?: number;
  label?: string;
};

type ProcessDefinition = {
  process_id: string;
  name: string;
  description?: string;
  category?: string;
  start_form?: ProcessNode['form'];
  triggers?: { type: string; name?: string; config?: Dict; enabled?: boolean }[];
  nodes: ProcessNode[];
  edges: ProcessEdge[];
  start_node_id?: string;
};

type DefinitionItem = {
  id: string;
  key: string;
  name: string;
  description?: string;
  category?: string;
  status: string;
  current_version_id?: string | null;
  current_version_no?: number | null;
  draft_version_id?: string | null;
  versions?: { id: string; version_no: number; status: string; definition: ProcessDefinition }[];
};

type TemplateItem = {
  key: string;
  name: string;
  category?: string;
  description?: string;
  definition?: ProcessDefinition;
};

type InstanceItem = {
  id: string;
  definition_id: string;
  definition_key?: string;
  definition_name?: string;
  title: string;
  status: string;
  current_node_ids: string[];
  variables?: Dict;
  started_at?: string;
  ended_at?: string;
};

type FileArtifactValue = {
  key: string;
  name: string;
  file_name: string;
  kind: 'file';
  storage_path: string;
  size: number;
  content_type: string;
};

type TaskItem = {
  id: string;
  instance_id: string;
  instance_title: string;
  node_id: string;
  node_name: string;
  node_type: string;
  execution_mode: string;
  status: string;
  assignee_type?: string;
  assignee_ref?: string;
  assign_mode?: string;
  instruction?: string;
  form: { key: string; label?: string; type?: string; required?: boolean; options?: string[] }[];
  artifacts_spec: { key: string; name?: string; required?: boolean; kind?: string }[];
  checks_spec: { key: string; label?: string; required?: boolean }[];
  submission?: Dict;
  checks?: Dict;
  artifacts?: Dict[];
  due_at?: string;
  escalation_level?: number;
  participants?: { user_id: string; status: string }[];
};

type InstanceDetail = {
  instance: InstanceItem;
  definition: ProcessDefinition | null;
  tasks: TaskItem[];
  events: { id: string; event_type: string; payload?: Dict; created_at?: string }[];
};

type NotificationItem = {
  id: string;
  title: string;
  body: string;
  kind: string;
  read: boolean;
  instance_id?: string;
  task_id?: string;
  created_at?: string;
};

type Stats = {
  total_instances: number;
  completed_instances: number;
  closed_instances: number;
  completion_rate: number;
  avg_duration_seconds: number;
  by_status: Record<string, number>;
  node_avg_stay_seconds: Record<string, { count: number; avg_seconds: number }>;
  sla_on_time_rate: number;
};

type TabKey = 'library' | 'templates' | 'center' | 'todos' | 'notifications' | 'stats';

const PROCESS_TABS: { key: TabKey; label: string }[] = [
  { key: 'library', label: '流程库' },
  { key: 'templates', label: '模板库' },
  { key: 'center', label: '流程中心' },
  { key: 'todos', label: '我的待办' },
  { key: 'notifications', label: '通知' },
  { key: 'stats', label: '统计' },
];

const NODE_TYPE_LABELS: Record<string, string> = {
  human: '人工处理',
  agent: '数字员工',
  sop: 'SOP 执行',
  approval: '审批',
  branch: '条件分支',
  parallel: '并行',
  join: '汇聚',
  subprocess: '子流程',
  end: '结束',
};
const NODE_TYPE_DESCRIPTIONS: Record<string, string> = {
  human: '指派给角色或部门的人手动处理，提交表单、产出物与检查项',
  approval: '审批人同意或驳回；驳回可退回指定阶段重新处理',
  agent: '由指定数字员工按阶段指令自动执行并产出结果',
  sop: '由指定数字员工按 SOP 技能会话执行',
  end: '流程终点，到达后流程实例完成',
  branch: '按出线条件自动选择一个后续阶段',
  parallel: '同时开启所有后续阶段，各自独立处理',
  join: '等待多个分支汇合后再继续，可配置等待全部或任一',
  subprocess: '启动另一个已发布流程作为子流程，完成后回到本流程',
};
const NODE_TYPE_GROUPS: { label: string; types: string[] }[] = [
  { label: '常用', types: ['human', 'approval', 'agent', 'sop', 'end'] },
  { label: '高级', types: ['branch', 'parallel', 'join', 'subprocess'] },
];
const NODE_TYPES = NODE_TYPE_GROUPS.flatMap((group) => group.types);
const TRIGGER_TYPE_LABELS: Record<string, string> = {
  schedule: '定时触发',
  webhook: 'Webhook',
  event: '事件触发',
};
const CANVAS_NODE_W = 190;
const CANVAS_NODE_H = 84;
const TRIGGER_W = 168;
const TRIGGER_H = 64;
const TRIGGER_STEP = 84;
const TRIGGER_LEFT = 20;

const STATUS_LABELS: Record<string, string> = {
  running: '进行中',
  completed: '已完成',
  terminated: '已终止',
  cancelled: '已取消',
  rejected: '已驳回',
  suspended: '已挂起',
  withdrawn: '已撤回',
  draft: '草稿',
  published: '已发布',
  disabled: '已停用',
  pending: '待处理',
  claimed: '已认领',
  waiting_input: '待补充',
  failed: '失败',
};

function statusLabel(value: string): string {
  return STATUS_LABELS[value] || value;
}

function text(value: unknown): string {
  return typeof value === 'string' ? value : value == null ? '' : String(value);
}

function errorText(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

function emptyDefinition(): ProcessDefinition {
  return {
    process_id: `process_${Date.now().toString(36)}`,
    name: '新业务流程',
    description: '',
    category: 'custom',
    start_form: [],
    triggers: [],
    start_node_id: 'n_start',
    nodes: [
      {
        node_id: 'n_start',
        type: 'human',
        name: '发起处理',
        instruction: '',
        assignee: { type: 'role', ref: 'member', mode: 'any' },
        admission: { require_artifacts: false, require_checks: false },
      },
      { node_id: 'n_end', type: 'end', name: '结束' },
    ],
    edges: [{ source: 'n_start', target: 'n_end', priority: 0 }],
  };
}

function computeLayout(
  definition: ProcessDefinition,
  triggerCount: number,
): Record<string, { x: number; y: number; col: number; row: number }> {
  const depths: Record<string, number> = {};
  const queue: string[] = [definition.start_node_id || definition.nodes[0]?.node_id || ''];
  if (queue[0]) depths[queue[0]] = 0;
  let guard = 0;
  while (queue.length && guard < 200) {
    guard += 1;
    const current = queue.shift() as string;
    const depth = depths[current] ?? 0;
    const targets = definition.edges
      .filter((edge) => edge.source === current && !(edge.label || '').startsWith('reject'))
      .map((edge) => edge.target);
    targets.forEach((target) => {
      const nextDepth = depth + 1;
      if (depths[target] === undefined || depths[target] > nextDepth) {
        depths[target] = nextDepth;
        queue.push(target);
      }
    });
  }
  const columns = new Map<number, string[]>();
  definition.nodes.forEach((node) => {
    const col = depths[node.node_id] ?? 0;
    const list = columns.get(col) || [];
    list.push(node.node_id);
    columns.set(col, list);
  });
  const baseX = triggerCount > 0 ? TRIGGER_LEFT + TRIGGER_W + 70 : 24;
  const layout: Record<string, { x: number; y: number; col: number; row: number }> = {};
  Array.from(columns.keys()).sort((a, b) => a - b).forEach((col) => {
    (columns.get(col) || []).forEach((nodeId, row) => {
      layout[nodeId] = { x: baseX + col * 230, y: 24 + row * 120, col, row };
    });
  });
  return layout;
}

function conditionLabel(condition?: Dict | null): string {
  if (!condition) return '';
  if ('all' in condition || 'any' in condition) return '条件组合';
  if ('not' in condition) return '取反条件';
  const field = text(condition.field).replace(/^form\./, '');
  const op = text(condition.op);
  if (!field) return '条件';
  if (condition.value === undefined) return `${field} ${op}`.trim();
  const value = Array.isArray(condition.value) ? condition.value.join('/') : text(condition.value);
  return `${field} ${op} ${value}`.trim();
}

function isValidDefinitionPayload(payload: Dict): payload is Dict & ProcessDefinition {
  const nodes = payload.nodes;
  const edges = payload.edges;
  if (!Array.isArray(nodes) || nodes.length === 0 || !Array.isArray(edges)) return false;
  const nodeIds = new Set<string>();
  for (const item of nodes) {
    if (!item || typeof item !== 'object') return false;
    const node = item as ProcessNode;
    if (!node.node_id || !node.type) return false;
    nodeIds.add(node.node_id);
  }
  if (!(nodes as ProcessNode[]).some((node) => node.type === 'end')) return false;
  for (const item of edges) {
    const edge = item as ProcessEdge;
    if (!edge || !nodeIds.has(edge.source) || !nodeIds.has(edge.target)) return false;
  }
  return true;
}

const FIELD_BASE = 'rounded-[7px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[7px] py-[4px] text-[11px] text-[#18181a] outline-none focus:border-[#9aa0ab]';
const FIELD_CLS = `w-full ${FIELD_BASE}`;
const LABEL_CLS = 'flex flex-col gap-[2px] text-[10px] text-[#757f9c]';

function DrawerSection({ title, defaultOpen = false, children }: { title: string; defaultOpen?: boolean; children: ReactNode }) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <div className="rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-white">
      <button
        type="button"
        onClick={() => setOpen((value) => !value)}
        className="flex w-full items-center justify-between px-[10px] py-[8px] text-left text-[12px] font-semibold text-[#18181a]"
      >
        <span>{title}</span>
        <span className="text-[10px] font-normal text-[#9aa0ab]">{open ? '收起' : '展开'}</span>
      </button>
      {open && (
        <div className="flex flex-col gap-[6px] border-t border-[#eef0f5] px-[10px] py-[8px]">{children}</div>
      )}
    </div>
  );
}

export default function BusinessProcessPage({ currentUser, isAdmin, onLogout }: BusinessProcessPageProps) {
  const [activeTab, setActiveTab] = useState<TabKey>('library');
  const [definitions, setDefinitions] = useState<DefinitionItem[]>([]);
  const [templates, setTemplates] = useState<TemplateItem[]>([]);
  const [instances, setInstances] = useState<InstanceItem[]>([]);
  const [todos, setTodos] = useState<TaskItem[]>([]);
  const [notifications, setNotifications] = useState<NotificationItem[]>([]);
  const [stats, setStats] = useState<Stats | null>(null);
  const [agents, setAgents] = useState<AgentProfileRead[]>([]);
  const [agentsLoadError, setAgentsLoadError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [editing, setEditing] = useState<ProcessDefinition | null>(null);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [selectedNodeId, setSelectedNodeId] = useState<string>('');
  const [nodeJsonText, setNodeJsonText] = useState('');
  const [nodeJsonError, setNodeJsonError] = useState<string | null>(null);
  const [selectedEdge, setSelectedEdge] = useState<EdgeSelection>(null);
  const [edgeConditionText, setEdgeConditionText] = useState('');
  const [edgeConditionError, setEdgeConditionError] = useState<string | null>(null);
  const [selectedTrigger, setSelectedTrigger] = useState<TriggerSelection>(null);
  const [connectingFrom, setConnectingFrom] = useState<string | null>(null);
  const [aiInput, setAiInput] = useState('');
  const [stageAiInput, setStageAiInput] = useState('');
  const [aiBusy, setAiBusy] = useState(false);
  const [aiStatus, setAiStatus] = useState('');
  const [aiError, setAiError] = useState<string | null>(null);
  const [aiPreview, setAiPreview] = useState<AssistantPreview | null>(null);
  const [aiHistory, setAiHistory] = useState<{ role: 'user' | 'assistant'; content: string }[]>([]);
  const [aiReply, setAiReply] = useState('');
  const aiAbortRef = useRef<AbortController | null>(null);
  const [publishImpact, setPublishImpact] = useState<{ definitionId: string; impact: number; versionId?: string } | null>(null);

  const [startDefinitionKey, setStartDefinitionKey] = useState('');
  const [startTitle, setStartTitle] = useState('');
  const [startFormValues, setStartFormValues] = useState<Record<string, string>>({});
  const [detail, setDetail] = useState<InstanceDetail | null>(null);
  const [activeTask, setActiveTask] = useState<TaskItem | null>(null);
  const [taskFormValues, setTaskFormValues] = useState<Record<string, string>>({});
  const [taskChecks, setTaskChecks] = useState<Record<string, boolean>>({});
  const [taskArtifacts, setTaskArtifacts] = useState<Record<string, string>>({});
  const [taskFileArtifacts, setTaskFileArtifacts] = useState<Record<string, FileArtifactValue>>({});
  const [taskUploadingKey, setTaskUploadingKey] = useState<string | null>(null);
  const [taskComment, setTaskComment] = useState('');
  const [transferUserId, setTransferUserId] = useState('');
  const [actionBusy, setActionBusy] = useState(false);

  const publishedDefinitions = useMemo(
    () => definitions.filter((item) => item.status === 'published'),
    [definitions],
  );
  const selectedDefinition = useMemo(
    () => definitions.find((item) => item.id === editingId) || null,
    [definitions, editingId],
  );

  const currentDefinition = useMemo<ProcessDefinition | null>(() => {
    if (!startDefinitionKey) return null;
    const row = definitions.find((item) => item.key === startDefinitionKey);
    const version = row?.versions?.find((item) => item.status === 'published');
    return version?.definition || null;
  }, [startDefinitionKey, definitions]);

  async function refreshAll() {
    setLoading(true);
    setError(null);
    try {
      const [defs, tpls, insts, todoList, notes] = await Promise.all([
        api.get<DefinitionItem[]>(`/api/enterprise/itc/business-processes/definitions?tenant_id=${TENANT_ID}`),
        api.get<TemplateItem[]>(`/api/enterprise/itc/business-processes/templates?tenant_id=${TENANT_ID}`),
        api.get<InstanceItem[]>(`/api/enterprise/itc/business-processes/instances?tenant_id=${TENANT_ID}`),
        api.get<TaskItem[]>(`/api/enterprise/itc/business-processes/my-todos?tenant_id=${TENANT_ID}`),
        api.get<NotificationItem[]>(`/api/enterprise/itc/business-processes/notifications?tenant_id=${TENANT_ID}`),
      ]);
      setDefinitions(Array.isArray(defs) ? defs : []);
      setTemplates(Array.isArray(tpls) ? tpls : []);
      setInstances(Array.isArray(insts) ? insts : []);
      setTodos(Array.isArray(todoList) ? todoList : []);
      setNotifications(Array.isArray(notes) ? notes : []);
      if (isAdmin) {
        try {
          setStats(await api.get<Stats>(`/api/enterprise/itc/business-processes/stats?tenant_id=${TENANT_ID}`));
        } catch {
          setStats(null);
        }
      }
      if (!startDefinitionKey && defs.length > 0) {
        const firstPublished = defs.find((item) => item.status === 'published') || defs[0];
        if (firstPublished) setStartDefinitionKey(firstPublished.key);
      }
    } catch (err) {
      setError(errorText(err, '加载业务流程数据失败'));
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void refreshAll();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isAdmin]);

  useEffect(() => {
    let active = true;
    setAgentsLoadError(null);
    api.get<AgentProfileRead[]>(`/api/enterprise/agents?tenant_id=${TENANT_ID}&scope=visible&view=summary`)
      .then((rows) => {
        if (active) {
          setAgents(
            Array.isArray(rows)
              ? rows.filter((row) => row.status === 'active' && !row.is_overall)
              : [],
          );
        }
      })
      .catch(() => {
        if (active) {
          setAgents([]);
          setAgentsLoadError('可用数字员工列表加载失败');
        }
      });
    return () => {
      active = false;
    };
  }, []);

  function resetCanvasAssist() {
    setSelectedEdge(null);
    setSelectedTrigger(null);
    setConnectingFrom(null);
    setAiInput('');
    setStageAiInput('');
    setAiBusy(false);
    setAiStatus('');
    setAiError(null);
    setAiPreview(null);
    setAiHistory([]);
    setAiReply('');
    aiAbortRef.current?.abort();
    aiAbortRef.current = null;
  }

  function startCreate() {
    const definition = emptyDefinition();
    resetCanvasAssist();
    setEditing(definition);
    setEditingId(null);
    setNotice(null);
    setPublishImpact(null);
    selectNode(definition, 'n_start');
    setActiveTab('library');
  }

  function startEditDefinition(row: DefinitionItem) {
    const version = row.versions?.find((item) => item.id === row.draft_version_id)
      || row.versions?.find((item) => item.id === row.current_version_id)
      || row.versions?.[0];
    const definition = version?.definition || emptyDefinition();
    resetCanvasAssist();
    setEditing(definition);
    setEditingId(row.id);
    setNotice(null);
    setPublishImpact(null);
    selectNode(definition, definition.start_node_id || definition.nodes[0]?.node_id || '');
  }

  function selectNode(definition: ProcessDefinition, nodeId: string) {
    setSelectedNodeId(nodeId);
    setSelectedEdge(null);
    setSelectedTrigger(null);
    setNodeJsonError(null);
    const node = definition.nodes.find((item) => item.node_id === nodeId);
    setNodeJsonText(node ? JSON.stringify(node, null, 2) : '');
  }

  function clearCanvasSelection() {
    setSelectedEdge(null);
    setSelectedTrigger(null);
    setConnectingFrom(null);
  }

  function updateEditing(next: ProcessDefinition) {
    setEditing(next);
  }

  function updateNodeField(field: keyof ProcessNode, value: unknown) {
    if (!editing) return;
    let updated: ProcessNode | undefined;
    const nodes = editing.nodes.map((node) => {
      if (node.node_id !== selectedNodeId) return node;
      updated = { ...node, [field]: value } as ProcessNode;
      return updated;
    });
    updateEditing({ ...editing, nodes });
    if (updated) setNodeJsonText(JSON.stringify(updated, null, 2));
  }

  function applyNodeJson() {
    if (!editing || !selectedNode) return;
    try {
      const parsed = JSON.parse(nodeJsonText) as ProcessNode;
      if (!parsed || typeof parsed !== 'object' || !parsed.node_id || !parsed.type || !parsed.name) {
        throw new Error('节点 JSON 至少需要 node_id、type、name');
      }
      const nodes = editing.nodes.map((node) => (
        node.node_id === selectedNode.node_id ? parsed : node
      ));
      updateEditing({ ...editing, nodes });
      setSelectedNodeId(parsed.node_id);
      setNodeJsonError(null);
      setNotice('已应用阶段高级 JSON 配置');
    } catch (err) {
      setNodeJsonError(errorText(err, '节点 JSON 格式不正确'));
    }
  }

  function patchSelectedNode(patch: Partial<ProcessNode>) {
    if (!editing || !selectedNode) return;
    let updated: ProcessNode | undefined;
    const nodes = editing.nodes.map((node) => {
      if (node.node_id !== selectedNode.node_id) return node;
      updated = { ...node, ...patch } as ProcessNode;
      return updated;
    });
    updateEditing({ ...editing, nodes });
    if (updated) setNodeJsonText(JSON.stringify(updated, null, 2));
  }

  function renameSelectedNode(nextId: string) {
    if (!editing || !selectedNode) return;
    const oldId = selectedNode.node_id;
    if (!nextId.trim() || nextId === oldId) return;
    if (editing.nodes.some((node) => node.node_id === nextId)) {
      setNodeJsonError('节点 ID 已存在');
      return;
    }
    const nodes = editing.nodes.map((node) => {
      let next = node;
      if (node.node_id === oldId) next = { ...next, node_id: nextId };
      if (next.reject_to === oldId) next = { ...next, reject_to: nextId };
      return next;
    });
    const edges = editing.edges.map((edge) => ({
      ...edge,
      source: edge.source === oldId ? nextId : edge.source,
      target: edge.target === oldId ? nextId : edge.target,
    }));
    const next = {
      ...editing,
      nodes,
      edges,
      start_node_id: editing.start_node_id === oldId ? nextId : editing.start_node_id,
    };
    updateEditing(next);
    setSelectedNodeId(nextId);
    const updated = nodes.find((node) => node.node_id === nextId);
    if (updated) setNodeJsonText(JSON.stringify(updated, null, 2));
    setNodeJsonError(null);
  }

  function updateNodeList(field: 'form' | 'artifacts' | 'checks', index: number, patch: Dict) {
    if (!selectedNode) return;
    const list = [...(((selectedNode[field] as unknown as Dict[]) || []))];
    list[index] = { ...(list[index] || {}), ...patch };
    patchSelectedNode({ [field]: list } as unknown as Partial<ProcessNode>);
  }

  function addNodeListItem(field: 'form' | 'artifacts' | 'checks') {
    if (!selectedNode) return;
    const list = [...(((selectedNode[field] as unknown as Dict[]) || []))];
    const index = list.length + 1;
    if (field === 'form') {
      list.push({ key: `field_${index}`, label: `字段 ${index}`, type: 'text', required: false });
    } else if (field === 'artifacts') {
      list.push({ key: `artifact_${index}`, name: `产出物 ${index}`, required: true, kind: 'text' });
    } else {
      list.push({ key: `check_${index}`, label: `检查项 ${index}`, required: true });
    }
    patchSelectedNode({ [field]: list } as unknown as Partial<ProcessNode>);
  }

  function removeNodeListItem(field: 'form' | 'artifacts' | 'checks', index: number) {
    if (!selectedNode) return;
    const list = ((selectedNode[field] as unknown as Dict[]) || []).filter((_, idx) => idx !== index);
    patchSelectedNode({ [field]: list } as unknown as Partial<ProcessNode>);
  }

  function updateNodeAdmission(patch: Partial<NonNullable<ProcessNode['admission']>>) {
    if (!selectedNode) return;
    const defaults = {
      require_artifacts: true,
      require_checks: true,
      require_approval: selectedNode.type === 'approval',
    };
    patchSelectedNode({ admission: { ...defaults, ...(selectedNode.admission || {}), ...patch } });
  }

  function updateNodeSla(patch: Dict, enabled?: boolean) {
    if (!selectedNode) return;
    if (enabled === false) {
      patchSelectedNode({ sla: undefined });
      return;
    }
    const base = {
      duration_seconds: 86400,
      escalate_to: 'admin',
      escalate_ref: '',
    };
    patchSelectedNode({ sla: { ...base, ...(selectedNode.sla || {}), ...patch } as ProcessNode['sla'] });
  }

  function addNode() {
    if (!editing) return;
    const nodeId = `n_${Date.now().toString(36)}`;
    const newNode: ProcessNode = {
      node_id: nodeId,
      type: 'human',
      name: '新阶段',
      instruction: '',
      assignee: { type: 'role', ref: 'member', mode: 'any' },
      admission: { require_artifacts: false, require_checks: false },
    };
    const next = { ...editing, nodes: [...editing.nodes, newNode] };
    updateEditing(next);
    selectNode(next, nodeId);
  }

  function removeSelectedNode() {
    if (!editing || !selectedNodeId) return;
    if (selectedNodeId === 'n_end') return;
    const next = {
      ...editing,
      nodes: editing.nodes.filter((node) => node.node_id !== selectedNodeId),
      edges: editing.edges.filter((edge) => edge.source !== selectedNodeId && edge.target !== selectedNodeId),
      start_node_id: editing.start_node_id === selectedNodeId ? editing.nodes.find((node) => node.node_id !== selectedNodeId)?.node_id : editing.start_node_id,
    };
    updateEditing(next);
    const first = next.nodes[0];
    if (first) selectNode(next, first.node_id);
  }

  function addEdgeBetween(source: string, target: string) {
    if (!editing) return;
    if (source === target) {
      setConnectingFrom(null);
      setNotice('不能连接到同一个阶段');
      return;
    }
    if (editing.edges.some((edge) => edge.source === source && edge.target === target)) {
      setConnectingFrom(null);
      setNotice('这两个阶段之间已有连线');
      return;
    }
    const next = { ...editing, edges: [...editing.edges, { source, target, priority: 0, label: '' }] };
    updateEditing(next);
    setSelectedEdge({ kind: 'edge', index: editing.edges.length });
    setEdgeConditionText('');
    setEdgeConditionError(null);
    setSelectedTrigger(null);
    setConnectingFrom(null);
  }

  function selectNormalEdge(index: number) {
    const edge = editing?.edges[index];
    if (!edge) return;
    setSelectedEdge({ kind: 'edge', index });
    setEdgeConditionText(edge.condition ? JSON.stringify(edge.condition, null, 2) : '');
    setEdgeConditionError(null);
    setSelectedTrigger(null);
    setConnectingFrom(null);
  }

  function selectRejectEdge(source: string) {
    setSelectedEdge({ kind: 'reject', source });
    setEdgeConditionError(null);
    setSelectedTrigger(null);
    setConnectingFrom(null);
  }

  function updateEdge(index: number, patch: Partial<ProcessEdge>) {
    if (!editing) return;
    updateEditing({
      ...editing,
      edges: editing.edges.map((edge, idx) => (idx === index ? { ...edge, ...patch } : edge)),
    });
  }

  function changeEdgeCondition(index: number, raw: string) {
    setEdgeConditionText(raw);
    if (!raw.trim()) {
      updateEdge(index, { condition: null });
      setEdgeConditionError(null);
      return;
    }
    try {
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        throw new Error('条件必须是 JSON 对象');
      }
      updateEdge(index, { condition: parsed as Dict });
      setEdgeConditionError(null);
    } catch {
      setEdgeConditionError('条件 JSON 格式不正确');
    }
  }

  function removeEdge(index: number) {
    if (!editing) return;
    updateEditing({ ...editing, edges: editing.edges.filter((_, idx) => idx !== index) });
    setSelectedEdge(null);
    setEdgeConditionText('');
    setEdgeConditionError(null);
  }

  function updateRejectTarget(source: string, target: string) {
    if (!editing) return;
    const nodes = editing.nodes.map((node) => (
      node.node_id === source ? { ...node, reject_to: target || null } as ProcessNode : node
    ));
    updateEditing({ ...editing, nodes });
    if (!target) setSelectedEdge(null);
  }

  function updateTrigger(index: number, patch: Partial<{ type: string; name?: string; config?: Dict; enabled?: boolean }>) {
    if (!editing) return;
    const triggers = (editing.triggers || []).map((item, idx) => (idx === index ? { ...item, ...patch } : item));
    updateEditing({ ...editing, triggers });
  }

  function updateTriggerConfig(index: number, patch: Dict) {
    if (!editing) return;
    const trigger = (editing.triggers || [])[index];
    if (!trigger) return;
    updateTrigger(index, { config: { ...(trigger.config || {}), ...patch } });
  }

  function addTrigger() {
    if (!editing) return;
    const index = (editing.triggers || []).length;
    updateEditing({
      ...editing,
      triggers: [...(editing.triggers || []), { type: 'schedule', name: '定时触发', config: { interval_seconds: 3600 }, enabled: true }],
    });
    setSelectedTrigger({ kind: 'config', index });
    setSelectedEdge(null);
  }

  function removeTrigger(index: number) {
    if (!editing) return;
    updateEditing({ ...editing, triggers: (editing.triggers || []).filter((_, idx) => idx !== index) });
    setSelectedTrigger(null);
  }

  async function runProcessAssistant(rawMessage: string, source: 'flow' | 'stage' = 'flow') {
    const messageText = rawMessage.trim();
    if (!editing || !messageText || aiBusy) return;
    if (source === 'stage' && !selectedNode) {
      setAiError('请先在画布中选择一个阶段');
      return;
    }
    const scopedMessage = source === 'stage' && selectedNode
      ? `【只修改阶段「${selectedNode.name}」(node_id=${selectedNode.node_id})，其他阶段、连线和流程基础信息保持不变】${messageText}`
      : messageText;
    const outgoingHistory = aiHistory;
    const outgoingDrafts: AssistantDraft[] = [{
      id: 'current-process',
      kind: 'business_process',
      title: editing.name || '当前流程',
      summary: editing.description || '',
      status: 'ready',
      payload: editing as unknown as Dict,
      warnings: [],
      missing_info: [],
    }];
    setAiBusy(true);
    setAiError(null);
    setAiStatus('正在连接流程配置助手…');
    setAiPreview(null);
    setNotice(null);
    setAiHistory((prev) => [...prev, { role: 'user', content: messageText }]);
    if (source === 'flow') setAiInput('');
    else setStageAiInput('');
    const controller = new AbortController();
    aiAbortRef.current = controller;
    let gotResult = false;
    try {
      await streamPost(
        '/api/enterprise/itc/agent-config/business-process/turns/stream',
        {
          tenant_id: TENANT_ID,
          message: scopedMessage,
          history: outgoingHistory,
          drafts: outgoingDrafts,
        },
        (event) => {
          if (event.event === 'status') {
            setAiStatus(text(event.data.text) || '正在生成流程配置…');
          } else if (event.event === 'turn_result') {
            gotResult = true;
            const data = event.data as unknown as AssistantTurnResult;
            const drafts = Array.isArray(data.drafts) ? data.drafts : [];
            const draft = drafts.find((item) => item.id === 'current-process')
              || drafts.find((item) => item.kind === 'business_process');
            const reply = text(data.reply) || '流程配置助手已返回结果。';
            const warnings = Array.isArray(data.warnings) ? data.warnings.map(String) : [];
            const questions = Array.isArray(data.questions) ? data.questions.map(String) : [];
            setAiReply(questions.length > 0 ? `${reply} 需要确认：${questions.join('；')}` : reply);
            setAiHistory((prev) => [...prev, { role: 'assistant', content: [reply, ...questions].join('\n') }]);
            if (draft && isValidDefinitionPayload(draft.payload)) {
              setAiPreview({
                definition: draft.payload as unknown as ProcessDefinition,
                reply,
                warnings,
                questions,
                source,
              });
            } else {
              const extra = [...(draft?.warnings || []), ...warnings].join('；');
              setAiError(`AI 返回的流程配置未通过校验${extra ? `：${extra}` : ''}`);
            }
          } else if (event.event === 'error') {
            setAiError(text(event.data.message) || 'AI 生成失败，请重试');
          }
        },
        controller.signal,
      );
      if (!gotResult) setAiError('AI 生成结束但未返回流程配置，请重试。');
    } catch (err) {
      if (!(err instanceof DOMException && err.name === 'AbortError')) {
        setAiError(errorText(err, 'AI 生成失败，请重试'));
      }
    } finally {
      setAiBusy(false);
      setAiStatus('');
      aiAbortRef.current = null;
    }
  }

  function applyAiPreview() {
    if (!aiPreview || !editing) return;
    const next = aiPreview.definition;
    const nextSelected = next.nodes.some((node) => node.node_id === selectedNodeId)
      ? selectedNodeId
      : next.start_node_id || next.nodes[0]?.node_id || '';
    setEditing(next);
    selectNode(next, nextSelected);
    setAiPreview(null);
    setNotice('已应用 AI 流程配置，可继续在画布微调后保存草稿');
  }

  function discardAiPreview() {
    setAiPreview(null);
    setAiReply('');
  }

  async function saveDraft() {
    if (!editing || actionBusy) return;
    setActionBusy(true);
    setError(null);
    setNotice(null);
    try {
      if (editingId) {
        await api.put(
          `/api/enterprise/itc/business-processes/definitions/${editingId}?tenant_id=${TENANT_ID}`,
          { definition: editing, changelog: '画布修改' },
        );
        setNotice('草稿已保存');
      } else {
        const created = await api.post<DefinitionItem>(
          `/api/enterprise/itc/business-processes/definitions?tenant_id=${TENANT_ID}`,
          { definition: editing, changelog: '画布创建' },
        );
        setEditingId(created.id);
        setNotice(`已创建流程草稿「${created.name}」，点击发布后即可发起`);
      }
      await refreshAll();
    } catch (err) {
      setError(errorText(err, '保存失败'));
    } finally {
      setActionBusy(false);
    }
  }

  async function publishDefinition() {
    if (!editingId || actionBusy) return;
    setActionBusy(true);
    setError(null);
    setNotice(null);
    try {
      const result = await api.post<{ impact_running_instances: number; version: { id: string } }>(
        `/api/enterprise/itc/business-processes/definitions/${editingId}/publish?tenant_id=${TENANT_ID}`,
        {},
      );
      setNotice(
        result.impact_running_instances > 0
          ? `发布成功，有 ${result.impact_running_instances} 个运行中实例仍锁定旧版本，可选择继续旧版或迁移到新版`
          : '发布成功，可在流程中心发起',
      );
      if (result.impact_running_instances > 0) {
        setPublishImpact({ definitionId: editingId, impact: result.impact_running_instances, versionId: result.version?.id });
      } else {
        setPublishImpact(null);
      }
      await refreshAll();
    } catch (err) {
      setError(errorText(err, '发布失败'));
    } finally {
      setActionBusy(false);
    }
  }

  async function migrateRunning() {
    if (!publishImpact?.versionId) return;
    setActionBusy(true);
    try {
      await api.post(
        `/api/enterprise/itc/business-processes/definitions/${publishImpact.definitionId}/migrate?tenant_id=${TENANT_ID}`,
        { version_id: publishImpact.versionId },
      );
      setNotice('运行中实例已迁移到新版本');
      setPublishImpact(null);
      await refreshAll();
    } catch (err) {
      setError(errorText(err, '迁移失败'));
    } finally {
      setActionBusy(false);
    }
  }

  async function useTemplate(templateKey: string) {
    if (actionBusy) return;
    setActionBusy(true);
    setError(null);
    try {
      const created = await api.post<DefinitionItem>(
        `/api/enterprise/itc/business-processes/templates/${encodeURIComponent(templateKey)}/use?tenant_id=${TENANT_ID}`,
        {},
      );
      setNotice(`已从模板复制流程「${created.name}」`);
      await refreshAll();
      setActiveTab('library');
      startEditDefinition(created);
    } catch (err) {
      setError(errorText(err, '使用模板失败'));
    } finally {
      setActionBusy(false);
    }
  }

  async function startInstance() {
    if (!currentDefinition || actionBusy) return;
    setActionBusy(true);
    setError(null);
    try {
      const form: Dict = {};
      (currentDefinition.start_form || []).forEach((field) => {
        const value = startFormValues[field.key] ?? '';
        if (field.type === 'multiselect') {
          form[field.key] = value.split(',').map((item) => item.trim()).filter(Boolean);
        } else if (field.type === 'number' && value !== '') {
          form[field.key] = Number(value);
        } else {
          form[field.key] = value;
        }
      });
      const instance = await api.post<InstanceItem>(
        `/api/enterprise/itc/business-processes/instances?tenant_id=${TENANT_ID}`,
        {
          definition_key: startDefinitionKey,
          title: startTitle.trim() || undefined,
          form,
        },
      );
      setNotice(`已发起流程「${instance.title}」`);
      setStartTitle('');
      setStartFormValues({});
      await refreshAll();
      setActiveTab('center');
      await openInstance(instance.id);
    } catch (err) {
      setError(errorText(err, '发起失败'));
    } finally {
      setActionBusy(false);
    }
  }

  async function openInstance(instanceId: string) {
    setError(null);
    try {
      const data = await api.get<InstanceDetail>(
        `/api/enterprise/itc/business-processes/instances/${instanceId}?tenant_id=${TENANT_ID}`,
      );
      setDetail(data);
      const openTask = data.tasks.find((task) => ['pending', 'claimed', 'waiting_input'].includes(task.status));
      if (openTask) prepareTask(openTask);
    } catch (err) {
      setError(errorText(err, '加载实例失败'));
    }
  }

  function prepareTask(task: TaskItem) {
    setActiveTask(task);
    const formValues: Record<string, string> = {};
    (task.form || []).forEach((field) => {
      const current = task.submission?.[field.key];
      formValues[field.key] = Array.isArray(current) ? current.join(',') : text(current);
    });
    setTaskFormValues(formValues);
    const checks: Record<string, boolean> = {};
    (task.checks_spec || []).forEach((spec) => {
      checks[spec.key] = Boolean(task.checks?.[spec.key]);
    });
    setTaskChecks(checks);
    const artifacts: Record<string, string> = {};
    const fileArtifacts: Record<string, FileArtifactValue> = {};
    const existing = new Map((task.artifacts || []).map((item) => [text(item.key), item]));
    (task.artifacts_spec || []).forEach((spec) => {
      const item = existing.get(spec.key);
      if (spec.kind === 'file' && item?.storage_path) {
        fileArtifacts[spec.key] = {
          key: spec.key,
          name: text(item.name) || spec.name || spec.key,
          file_name: text(item.file_name) || text(item.name) || spec.name || spec.key,
          kind: 'file',
          storage_path: text(item.storage_path),
          size: Number(item.size) || 0,
          content_type: text(item.content_type),
        };
      }
      artifacts[spec.key] = text(item?.content || item?.url || '');
    });
    setTaskArtifacts(artifacts);
    setTaskFileArtifacts(fileArtifacts);
    setTaskUploadingKey(null);
    setTaskComment('');
  }

  async function uploadTaskArtifact(specKey: string, file: File) {
    if (!activeTask) return;
    setTaskUploadingKey(specKey);
    setError(null);
    try {
      const form = new FormData();
      form.append('spec_key', specKey);
      form.append('file', file);
      const meta = await api.postForm<FileArtifactValue>(
        `/api/enterprise/itc/business-processes/tasks/${activeTask.id}/artifacts/upload?tenant_id=${TENANT_ID}`,
        form,
      );
      setTaskFileArtifacts((prev) => ({ ...prev, [specKey]: meta }));
      setNotice(`已上传：${meta.file_name}`);
    } catch (err) {
      setError(errorText(err, '上传失败'));
    } finally {
      setTaskUploadingKey(null);
    }
  }

  async function openTask(taskId: string) {
    setError(null);
    try {
      const task = await api.get<TaskItem>(
        `/api/enterprise/itc/business-processes/tasks/${taskId}?tenant_id=${TENANT_ID}`,
      );
      prepareTask(task);
      setActiveTask(task);
    } catch (err) {
      setError(errorText(err, '加载任务失败'));
    }
  }

  async function submitActiveTask(decision: 'submit' | 'approve' | 'reject') {
    if (!activeTask || actionBusy) return;
    if (decision === 'reject') {
      setActionBusy(true);
      try {
        await api.post(
          `/api/enterprise/itc/business-processes/tasks/${activeTask.id}/reject?tenant_id=${TENANT_ID}`,
          { submission: {}, checks: {}, artifacts: [], comment: taskComment.trim() },
        );
        setNotice('已驳回');
        setActiveTask(null);
        await refreshAll();
        if (detail) await openInstance(detail.instance.id);
      } catch (err) {
        setError(errorText(err, '驳回失败'));
      } finally {
        setActionBusy(false);
      }
      return;
    }
    setActionBusy(true);
    try {
      const submission: Dict = {};
      (activeTask.form || []).forEach((field) => {
        const value = taskFormValues[field.key] ?? '';
        if (field.type === 'number' && value !== '') submission[field.key] = Number(value);
        else if (field.type === 'multiselect') submission[field.key] = value.split(',').map((v) => v.trim()).filter(Boolean);
        else submission[field.key] = value;
      });
      const artifacts = (activeTask.artifacts_spec || [])
        .map((spec) => {
          if (spec.kind === 'file') {
            const uploaded = taskFileArtifacts[spec.key];
            if (!uploaded?.storage_path) return null;
            return {
              key: spec.key,
              name: spec.name || spec.key,
              file_name: uploaded.file_name,
              kind: 'file',
              storage_path: uploaded.storage_path,
              size: uploaded.size,
              content_type: uploaded.content_type,
            };
          }
          const value = taskArtifacts[spec.key] || '';
          if (!value.trim()) return null;
          return spec.kind === 'link'
            ? { key: spec.key, name: spec.name || spec.key, url: value.trim(), kind: 'link' }
            : { key: spec.key, name: spec.name || spec.key, content: value.trim(), kind: spec.kind || 'text' };
        })
        .filter(Boolean);
      const endpoint = decision === 'approve' ? 'approve' : 'submit';
      await api.post(
        `/api/enterprise/itc/business-processes/tasks/${activeTask.id}/${endpoint}?tenant_id=${TENANT_ID}`,
        { submission, checks: taskChecks, artifacts, comment: taskComment.trim(), decision },
      );
      setNotice(decision === 'approve' ? '已审批通过' : '已提交');
      setActiveTask(null);
      await refreshAll();
      if (detail) await openInstance(detail.instance.id);
      else if (activeTask.instance_id) await openInstance(activeTask.instance_id);
    } catch (err) {
      setError(errorText(err, '提交失败'));
    } finally {
      setActionBusy(false);
    }
  }

  async function instanceAction(instanceId: string, action: 'withdraw' | 'suspend' | 'resume' | 'terminate') {
    if (actionBusy) return;
    setActionBusy(true);
    setError(null);
    try {
      await api.post(
        `/api/enterprise/itc/business-processes/instances/${instanceId}/${action}?tenant_id=${TENANT_ID}`,
        action === 'terminate' ? { reason: '管理员终止' } : {},
      );
      setNotice(`已执行：${action}`);
      await refreshAll();
      if (detail?.instance.id === instanceId) await openInstance(instanceId);
    } catch (err) {
      setError(errorText(err, '操作失败'));
    } finally {
      setActionBusy(false);
    }
  }

  async function taskAdminAction(taskId: string, action: 'transfer' | 'force', decision = 'approve') {
    if (actionBusy) return;
    setActionBusy(true);
    setError(null);
    try {
      if (action === 'transfer') {
        if (!transferUserId.trim()) throw new Error('请填写转交目标用户 ID');
        await api.post(
          `/api/enterprise/itc/business-processes/tasks/${taskId}/transfer?tenant_id=${TENANT_ID}`,
          { user_id: transferUserId.trim(), comment: taskComment.trim() },
        );
      } else {
        await api.post(
          `/api/enterprise/itc/business-processes/tasks/${taskId}/force?tenant_id=${TENANT_ID}`,
          { decision, submission: {}, checks: {}, artifacts: [], comment: taskComment.trim() },
        );
      }
      setNotice(action === 'transfer' ? '已转交' : '已强制流转');
      setActiveTask(null);
      await refreshAll();
      if (detail) await openInstance(detail.instance.id);
    } catch (err) {
      setError(errorText(err, '操作失败'));
    } finally {
      setActionBusy(false);
    }
  }

  async function markNotificationRead(id: string) {
    try {
      await api.post(`/api/enterprise/itc/business-processes/notifications/${id}/read?tenant_id=${TENANT_ID}`, {});
      setNotifications((prev) => prev.map((item) => (item.id === id ? { ...item, read: true } : item)));
    } catch (err) {
      setError(errorText(err, '标记已读失败'));
    }
  }

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setConnectingFrom(null);
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  const triggerSlots = useMemo(() => {
    if (!editing) return [];
    return [
      { kind: 'manual' as const, index: -1 },
      ...(editing.triggers || []).map((_, index) => ({ kind: 'config' as const, index })),
    ];
  }, [editing]);
  const layout = useMemo(
    () => (editing ? computeLayout(editing, triggerSlots.length) : {}),
    [editing, triggerSlots.length],
  );
  const selectedNode = editing?.nodes.find((node) => node.node_id === selectedNodeId) || null;
  const visualEdges = useMemo<VisualEdge[]>(() => {
    if (!editing) return [];
    const list: VisualEdge[] = editing.edges.map((edge, index) => ({
      kind: 'edge',
      index,
      source: edge.source,
      target: edge.target,
      condition: edge.condition,
      label: edge.label,
    }));
    editing.nodes.forEach((node) => {
      if (node.reject_to && editing.nodes.some((item) => item.node_id === node.reject_to)) {
        list.push({ kind: 'reject', source: node.node_id, target: node.reject_to, label: '驳回' });
      }
    });
    return list;
  }, [editing]);
  const selectedTriggerData = selectedTrigger?.kind === 'config'
    ? (editing?.triggers || [])[selectedTrigger.index] || null
    : null;
  const selectedNormalEdge = selectedEdge?.kind === 'edge'
    ? editing?.edges[selectedEdge.index] || null
    : null;
  const selectedRejectSource = selectedEdge?.kind === 'reject'
    ? editing?.nodes.find((node) => node.node_id === selectedEdge.source) || null
    : null;
  const startNodeId = editing?.start_node_id || editing?.nodes[0]?.node_id || '';
  const canvasWidth = editing
    ? Math.max(620, ...editing.nodes.map((node) => (layout[node.node_id]?.x || 0) + 230), TRIGGER_LEFT + TRIGGER_W + 40)
    : 620;
  const canvasHeight = editing
    ? Math.max(300, ...editing.nodes.map((node) => (layout[node.node_id]?.y || 0) + 200), triggerSlots.length * TRIGGER_STEP + 40)
    : 300;
  const name = currentUser.display_name || currentUser.username;

  return (
    <div className="min-h-full box-border px-[48px] pt-[32px] pb-[43px] max-[900px]:px-[16px]">
      <AppHeader
        title="业务流程"
        description="配置跨角色协作的业务流程，支持人机混合执行、分支/并行/会签/子流程、准入校验、版本与运行管理"
        userName={name}
        onLogout={onLogout}
      />

      <div className="mt-[16px] flex flex-wrap items-center gap-[8px]">
        {PROCESS_TABS.filter((tab) => tab.key !== 'stats' || isAdmin).map((tab) => (
          <button
            key={tab.key}
            type="button"
            onClick={() => setActiveTab(tab.key)}
            className={`h-[32px] rounded-[10px] px-[12px] text-[12px] ${
              activeTab === tab.key
                ? 'bg-[#18181a] text-white'
                : 'border-[0.5px] border-[#e3e7f1] bg-white text-[#464c5e] hover:bg-[#f6f6f6]'
            }`}
          >
            {tab.label}
            {tab.key === 'todos' && todos.length > 0 ? `（${todos.length}）` : ''}
          </button>
        ))}
        <button
          type="button"
          onClick={() => void refreshAll()}
          disabled={loading}
          className="ml-auto h-[32px] rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-white px-[12px] text-[12px] text-[#464c5e] hover:bg-[#f6f6f6] disabled:opacity-50"
        >
          {loading ? '加载中…' : '刷新'}
        </button>
        {isAdmin && activeTab === 'library' && (
          <button
            type="button"
            onClick={startCreate}
            className="h-[32px] rounded-[10px] bg-[#18181a] px-[14px] text-[12px] text-white"
          >
            新建流程
          </button>
        )}
      </div>

      {error && (
        <div className="mt-[12px] rounded-[14px] border-[0.5px] border-[#f5d0d0] bg-[#fce7e7] px-[16px] py-[10px] text-[13px] text-[#d20b0b]">
          {error}
        </div>
      )}
      {notice && (
        <div className="mt-[12px] rounded-[14px] border-[0.5px] border-[#bfe6cf] bg-[#e8f7ee] px-[16px] py-[10px] text-[13px] text-[#1f8a4c]">
          {notice}
        </div>
      )}

      {activeTab === 'library' && (
        <div className="mt-[16px] grid grid-cols-1 items-start gap-[16px] xl:grid-cols-[320px_minmax(0,1fr)]">
          <section className="rounded-[16px] border-[0.5px] border-[#e3e7f1] bg-white">
            <div className="border-b border-[#eef0f5] px-[14px] py-[12px] text-[14px] font-semibold text-[#18181a]">
              {`租户流程库（${definitions.length}）`}
            </div>
            <div className="flex max-h-[70vh] flex-col gap-[8px] overflow-y-auto p-[12px]">
              {definitions.length === 0 && (
                <div className="rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[12px] py-[12px] text-[12px] text-[#757f9c]">
                  还没有业务流程。可新建流程，或从「模板库」复制一个模板。
                </div>
              )}
              {definitions.map((row) => (
                <button
                  key={row.id}
                  type="button"
                  onClick={() => startEditDefinition(row)}
                  className={`w-full rounded-[12px] border-[0.5px] px-[12px] py-[10px] text-left ${
                    editingId === row.id
                      ? 'border-[#18181a] bg-[#f6f6f6]'
                      : 'border-[#e3e7f1] bg-white hover:bg-[#fafbfc]'
                  }`}
                >
                  <div className="flex items-center gap-[6px]">
                    <span className="truncate text-[13px] font-semibold text-[#18181a]">{row.name}</span>
                    <span className={`ml-auto rounded-full px-[7px] py-[1px] text-[10px] ${
                      row.status === 'published' ? 'bg-[#e8f7ee] text-[#1f8a4c]' : 'bg-[#fff3e0] text-[#a25a00]'
                    }`}>
                      {statusLabel(row.status)}
                    </span>
                  </div>
                  <div className="mt-[4px] truncate text-[11px] text-[#757f9c]">{row.key}</div>
                  <div className="mt-[4px] text-[11px] text-[#9aa0ab]">
                    {row.current_version_no ? `当前 v${row.current_version_no}` : '未发布'}
                    {row.draft_version_id ? ' · 有草稿' : ''}
                  </div>
                </button>
              ))}
            </div>
          </section>

          <section className="rounded-[16px] border-[0.5px] border-[#e3e7f1] bg-white">
            {!editing ? (
              <div className="px-[18px] py-[24px] text-[13px] text-[#757f9c]">
                在左侧选择一个流程进行画布编辑，或点击右上角「新建流程」。
              </div>
            ) : (
              <div>
                <div className="flex flex-wrap items-center gap-[8px] border-b border-[#eef0f5] px-[14px] py-[12px]">
                  <span className="text-[14px] font-semibold text-[#18181a]">
                    {editingId ? `编辑：${editing.name}` : '新建流程'}
                  </span>
                  {selectedDefinition?.current_version_no ? (
                    <span className="text-[11px] text-[#9aa0ab]">{`当前发布 v${selectedDefinition.current_version_no}`}</span>
                  ) : null}
                  <div className="ml-auto flex flex-wrap gap-[8px]">
                    {isAdmin && (
                      <>
                        <button
                          type="button"
                          onClick={() => void saveDraft()}
                          disabled={actionBusy}
                          className="h-[30px] rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-white px-[12px] text-[12px] text-[#464c5e] hover:bg-[#f6f6f6] disabled:opacity-50"
                        >
                          保存草稿
                        </button>
                        <button
                          type="button"
                          onClick={() => void publishDefinition()}
                          disabled={actionBusy || !editingId}
                          className="h-[30px] rounded-[10px] bg-[#18181a] px-[12px] text-[12px] text-white disabled:opacity-40"
                        >
                          发布版本
                        </button>
                      </>
                    )}
                  </div>
                </div>

                {publishImpact && (
                  <div className="mx-[14px] mt-[12px] rounded-[10px] border-[0.5px] border-[#f3d28b] bg-[#fff8e8] px-[12px] py-[9px] text-[12px] text-[#6f4500]">
                    当前有 {publishImpact.impact} 个运行中实例仍锁定在旧版本。
                    <button
                      type="button"
                      onClick={() => void migrateRunning()}
                      className="ml-[8px] underline"
                    >
                      全部迁移到新版
                    </button>
                    <span className="ml-[8px]">不清空则继续按旧版运行。</span>
                  </div>
                )}

                <div className="border-b border-[#eef0f5] px-[14px] py-[12px]">
                  <div className="grid grid-cols-1 gap-[8px] md:grid-cols-[1.1fr_0.9fr]">
                    <label className={LABEL_CLS}>
                      流程名称
                      <input
                        value={editing.name}
                        onChange={(event) => updateEditing({ ...editing, name: event.target.value })}
                        className={FIELD_CLS}
                      />
                    </label>
                    <label className={LABEL_CLS}>
                      流程标识（key）
                      <input
                        value={editing.process_id}
                        onChange={(event) => updateEditing({ ...editing, process_id: event.target.value })}
                        className={`${FIELD_CLS} font-mono`}
                      />
                    </label>
                    <label className={`${LABEL_CLS} md:col-span-2`}>
                      流程描述
                      <input
                        value={editing.description || ''}
                        onChange={(event) => updateEditing({ ...editing, description: event.target.value })}
                        className={FIELD_CLS}
                      />
                    </label>
                  </div>
                </div>

                {isAdmin && (
                  <div className="mx-[14px] mt-[12px] rounded-[12px] border-[0.5px] border-[#d9e0f0] bg-[#f7f9ff] p-[10px]">
                    <div className="flex flex-wrap items-center gap-[6px]">
                      <span className="rounded-[6px] bg-[#18181a] px-[6px] py-[2px] text-[10px] text-white">流程配置助手</span>
                      <span className="text-[11px] text-[#757f9c]">系统内置 AI 智能体，用自然语言生成或改写流程</span>
                      {aiBusy && <span className="ml-auto text-[11px] text-[#757f9c]">{aiStatus || '生成中…'}</span>}
                    </div>
                    <div className="mt-[8px] flex gap-[6px]">
                      <input
                        value={aiInput}
                        onChange={(event) => setAiInput(event.target.value)}
                        onKeyDown={(event) => {
                          if (event.key === 'Enter' && !event.shiftKey) {
                            event.preventDefault();
                            void runProcessAssistant(aiInput, 'flow');
                          }
                        }}
                        placeholder="用一句话描述流程，例如：做一个请假审批流程，员工提交申请 → 主管审批 → HR 备案"
                        className="min-w-0 flex-1 rounded-[8px] border-[0.5px] border-[#e3e7f1] bg-white px-[10px] py-[6px] text-[12px]"
                      />
                      <button
                        type="button"
                        onClick={() => void runProcessAssistant(aiInput, 'flow')}
                        disabled={aiBusy || !aiInput.trim()}
                        className="h-[32px] rounded-[8px] bg-[#18181a] px-[12px] text-[12px] text-white disabled:opacity-40"
                      >
                        {aiBusy ? '生成中…' : '生成 / 改写'}
                      </button>
                    </div>
                    {aiError && <div className="mt-[6px] text-[12px] text-[#d20b0b]">{aiError}</div>}
                    {aiReply && !aiPreview && (
                      <div className="mt-[6px] whitespace-pre-wrap text-[12px] text-[#464c5e]">{aiReply}</div>
                    )}
                    {aiPreview && (
                      <div className="mt-[8px] rounded-[10px] border-[0.5px] border-[#cbd5ea] bg-white p-[10px]">
                        <div className="flex flex-wrap items-center gap-[6px]">
                          <span className="text-[12px] font-semibold text-[#18181a]">AI 配置预览</span>
                          <span className="rounded-full bg-[#eef2ff] px-[6px] py-[1px] text-[10px] text-[#4a5a9a]">
                            {aiPreview.source === 'stage' ? '阶段修改' : '流程生成 / 改写'}
                          </span>
                          <div className="ml-auto flex gap-[6px]">
                            <button
                              type="button"
                              onClick={discardAiPreview}
                              className="h-[26px] rounded-[8px] border-[0.5px] border-[#e3e7f1] bg-white px-[8px] text-[11px] text-[#464c5e]"
                            >
                              放弃
                            </button>
                            <button
                              type="button"
                              onClick={applyAiPreview}
                              className="h-[26px] rounded-[8px] bg-[#18181a] px-[10px] text-[11px] text-white"
                            >
                              应用到画布
                            </button>
                          </div>
                        </div>
                        <div className="mt-[6px] whitespace-pre-wrap text-[12px] text-[#464c5e]">{aiPreview.reply}</div>
                        <div className="mt-[6px] text-[11px] text-[#757f9c]">
                          {`${aiPreview.definition.name} · ${aiPreview.definition.nodes.length} 个阶段 · ${aiPreview.definition.edges.length} 条连线`}
                        </div>
                        <div className="mt-[4px] flex flex-wrap gap-[4px]">
                          {aiPreview.definition.nodes.filter((node) => node.type !== 'end').map((node) => (
                            <span
                              key={node.node_id}
                              className="rounded-[5px] bg-[#f2f3f7] px-[6px] py-[1px] text-[10px] text-[#464c5e]"
                            >
                              {node.name || node.node_id}
                            </span>
                          ))}
                        </div>
                        {aiPreview.warnings.length > 0 && (
                          <div className="mt-[6px] text-[11px] text-[#a25a00]">{aiPreview.warnings.join('；')}</div>
                        )}
                        {aiPreview.questions.length > 0 && (
                          <div className="mt-[4px] text-[11px] text-[#757f9c]">{`待确认：${aiPreview.questions.join('；')}`}</div>
                        )}
                      </div>
                    )}
                  </div>
                )}

                <div className="grid grid-cols-1 gap-[14px] p-[14px] min-[1150px]:grid-cols-[minmax(0,1fr)_330px]">
                  <div>
                    <div className="mb-[8px] flex flex-wrap items-center justify-between gap-[6px]">
                      <span className="text-[12px] font-semibold text-[#18181a]">流程画布</span>
                      <div className="flex flex-wrap items-center gap-[6px]">
                        <span className="text-[11px] text-[#9aa0ab]">从节点右侧圆点拖到目标节点连线；点击连线或触发节点即可配置</span>
                        <button
                          type="button"
                          onClick={addNode}
                          className="h-[26px] rounded-[8px] border-[0.5px] border-[#e3e7f1] bg-white px-[8px] text-[11px] text-[#464c5e] hover:bg-[#f6f6f6]"
                        >
                          + 添加阶段
                        </button>
                        <button
                          type="button"
                          onClick={addTrigger}
                          className="h-[26px] rounded-[8px] border-[0.5px] border-[#e3e7f1] bg-white px-[8px] text-[11px] text-[#464c5e] hover:bg-[#f6f6f6]"
                        >
                          + 添加触发
                        </button>
                      </div>
                    </div>
                    {connectingFrom && (
                      <div className="mb-[6px] rounded-[8px] bg-[#fff8e8] px-[10px] py-[5px] text-[11px] text-[#6f4500]">
                        {`正在从「${editing.nodes.find((node) => node.node_id === connectingFrom)?.name || connectingFrom}」连线，请点击目标节点；按 Esc 取消`}
                      </div>
                    )}
                    <div className="relative rounded-[12px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc]">
                      <div className="overflow-auto p-[6px]">
                        <div
                          className="relative"
                          style={{ width: `${canvasWidth}px`, height: `${canvasHeight}px` }}
                          onClick={clearCanvasSelection}
                        >
                          <svg className="pointer-events-none absolute inset-0" width={canvasWidth} height={canvasHeight}>
                            <defs>
                              <marker id="bp-arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">
                                <path d="M0,0 L8,4 L0,8 z" fill="#9aa0ab" />
                              </marker>
                              <marker id="bp-arrow-active" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">
                                <path d="M0,0 L8,4 L0,8 z" fill="#18181a" />
                              </marker>
                              <marker id="bp-arrow-reject" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">
                                <path d="M0,0 L8,4 L0,8 z" fill="#d97706" />
                              </marker>
                            </defs>
                            {triggerSlots.map((_, index) => {
                              const startPos = layout[startNodeId];
                              if (!startPos) return null;
                              const x1 = TRIGGER_LEFT + TRIGGER_W;
                              const y1 = 24 + index * TRIGGER_STEP + TRIGGER_H / 2;
                              const x2 = startPos.x;
                              const y2 = startPos.y + 42;
                              const midX = (x1 + x2) / 2;
                              return (
                                <path
                                  key={`trigger-edge-${index}`}
                                  d={`M ${x1} ${y1} C ${midX} ${y1}, ${midX} ${y2}, ${x2} ${y2}`}
                                  fill="none"
                                  stroke="#c3c9d6"
                                  strokeWidth="1.4"
                                  strokeDasharray="3 3"
                                  markerEnd="url(#bp-arrow)"
                                />
                              );
                            })}
                            {visualEdges.map((edge) => {
                              const from = layout[edge.source];
                              const to = layout[edge.target];
                              if (!from || !to) return null;
                              const x1 = from.x + CANVAS_NODE_W;
                              const y1 = from.y + 42;
                              const x2 = to.x;
                              const y2 = to.y + 42;
                              const midX = (x1 + x2) / 2;
                              const isReject = edge.kind === 'reject';
                              let pathD: string;
                              if (isReject) {
                                const sx = from.x + CANVAS_NODE_W / 2;
                                const sy = from.y + CANVAS_NODE_H;
                                const tx = to.x + CANVAS_NODE_W / 2;
                                const ty = to.y + CANVAS_NODE_H;
                                const dip = Math.max(sy, ty) + 34;
                                pathD = `M ${sx} ${sy} C ${sx} ${dip}, ${tx} ${dip}, ${tx} ${ty}`;
                              } else {
                                const backward = x2 <= x1 + 20;
                                pathD = backward
                                  ? `M ${x1} ${y1} C ${x1 + 90} ${y1}, ${x2 - 90} ${y2}, ${x2} ${y2}`
                                  : `M ${x1} ${y1} C ${midX} ${y1}, ${midX} ${y2}, ${x2} ${y2}`;
                              }
                              const isSelected = edge.kind === 'edge'
                                ? selectedEdge?.kind === 'edge' && selectedEdge.index === edge.index
                                : selectedEdge?.kind === 'reject' && selectedEdge.source === edge.source;
                              const stroke = isReject || (edge.kind === 'edge' && edge.condition) ? '#d97706' : '#9aa0ab';
                              const selectThis = () => {
                                if (edge.kind === 'edge') selectNormalEdge(edge.index);
                                else selectRejectEdge(edge.source);
                              };
                              return (
                                <g key={edge.kind === 'edge' ? `edge-${edge.index}` : `reject-${edge.source}`}>
                                  <path
                                    d={pathD}
                                    fill="none"
                                    stroke="transparent"
                                    strokeWidth="14"
                                    style={{ pointerEvents: 'stroke', cursor: 'pointer' }}
                                    onClick={(event) => {
                                      event.stopPropagation();
                                      selectThis();
                                    }}
                                  />
                                  <path
                                    d={pathD}
                                    fill="none"
                                    stroke={isSelected ? '#18181a' : stroke}
                                    strokeWidth={isSelected ? 2.4 : 1.6}
                                    strokeDasharray={isReject ? '5 4' : undefined}
                                    markerEnd={isSelected ? 'url(#bp-arrow-active)' : stroke === '#d97706' ? 'url(#bp-arrow-reject)' : 'url(#bp-arrow)'}
                                    style={{ pointerEvents: 'none' }}
                                  />
                                </g>
                              );
                            })}
                          </svg>

                          {visualEdges.map((edge) => {
                            const from = layout[edge.source];
                            const to = layout[edge.target];
                            if (!from || !to) return null;
                            const labelText = edge.kind === 'reject'
                              ? '驳回'
                              : conditionLabel(edge.condition) || edge.label || '';
                            if (!labelText) return null;
                            const midX = (from.x + CANVAS_NODE_W + to.x) / 2;
                            const midY = (from.y + to.y) / 2 + 42;
                            const isRejectLabel = edge.kind === 'reject';
                            const labelLeft = isRejectLabel
                              ? (from.x + to.x + CANVAS_NODE_W) / 2 - 18
                              : Math.max(8, midX - 34);
                            const labelTop = isRejectLabel
                              ? Math.max(from.y, to.y) + CANVAS_NODE_H + 16
                              : Math.max(8, midY - 12);
                            const isSelected = edge.kind === 'edge'
                              ? selectedEdge?.kind === 'edge' && selectedEdge.index === edge.index
                              : selectedEdge?.kind === 'reject' && selectedEdge.source === edge.source;
                            const isWarning = edge.kind === 'reject' || Boolean(edge.kind === 'edge' && edge.condition);
                            return (
                              <button
                                key={`edge-label-${edge.kind === 'edge' ? edge.index : edge.source}`}
                                type="button"
                                style={{ left: `${labelLeft}px`, top: `${labelTop}px` }}
                                onClick={(event) => {
                                  event.stopPropagation();
                                  if (edge.kind === 'edge') selectNormalEdge(edge.index);
                                  else selectRejectEdge(edge.source);
                                }}
                                className={`absolute z-10 max-w-[120px] truncate rounded-full border px-[6px] py-[1px] text-[10px] ${
                                  isSelected
                                    ? 'border-[#18181a] bg-[#18181a] text-white'
                                    : isWarning
                                      ? 'border-[#f0d7a8] bg-[#fff8e8] text-[#8a5600]'
                                      : 'border-[#dfe3ee] bg-white text-[#757f9c]'
                                }`}
                              >
                                {labelText}
                              </button>
                            );
                          })}

                          <span className="absolute left-[20px] top-[4px] text-[10px] text-[#9aa0ab]">触发方式</span>

                          {triggerSlots.map((slot, index) => {
                            const trigger = slot.kind === 'config' ? (editing.triggers || [])[slot.index] : null;
                            const isManual = slot.kind === 'manual';
                            const selected = selectedTrigger?.kind === slot.kind
                              && (isManual || (selectedTrigger?.kind === 'config' && selectedTrigger.index === slot.index));
                            const typeLabel = isManual
                              ? '手动'
                              : TRIGGER_TYPE_LABELS[trigger?.type || 'schedule'] || trigger?.type || '触发';
                            return (
                              <button
                                key={isManual ? 'trigger-manual' : `trigger-${slot.kind === 'config' ? slot.index : index}`}
                                type="button"
                                onClick={(event) => {
                                  event.stopPropagation();
                                  setSelectedTrigger(isManual ? { kind: 'manual' } : { kind: 'config', index: slot.kind === 'config' ? slot.index : 0 });
                                  setSelectedEdge(null);
                                  setConnectingFrom(null);
                                }}
                                style={{ left: `${TRIGGER_LEFT}px`, top: `${24 + index * TRIGGER_STEP}px`, width: `${TRIGGER_W}px` }}
                                className={`absolute min-h-[64px] rounded-[10px] border-[1.5px] bg-white px-[9px] py-[7px] text-left shadow-sm ${
                                  selected ? 'border-[#18181a]' : 'border-[#e3e7f1] hover:border-[#757f9c]'
                                }`}
                              >
                                <div className="flex items-center gap-[4px]">
                                  <span className="rounded-[4px] bg-[#eef2ff] px-[4px] py-[1px] text-[9px] text-[#4a5a9a]">
                                    {typeLabel}
                                  </span>
                                  {!isManual && (
                                    <span className={`ml-auto h-[6px] w-[6px] rounded-full ${trigger?.enabled === false ? 'bg-[#c3c9d6]' : 'bg-[#1f8a4c]'}`} />
                                  )}
                                </div>
                                <div className="mt-[3px] truncate text-[11px] font-semibold text-[#18181a]">
                                  {isManual ? '手动发起' : trigger?.name || typeLabel}
                                </div>
                                <div className="mt-[1px] truncate text-[9px] text-[#9aa0ab]">
                                  {isManual ? '内置，发布后可发起' : trigger?.enabled === false ? '已停用' : '已启用'}
                                </div>
                              </button>
                            );
                          })}

                          {editing.nodes.map((node) => {
                            const pos = layout[node.node_id];
                            if (!pos) return null;
                            const selected = node.node_id === selectedNodeId && !selectedEdge && !selectedTrigger;
                            const isStart = node.node_id === startNodeId;
                            const isTargetReady = Boolean(connectingFrom) && connectingFrom !== node.node_id;
                            const selectedExecutorAgent = node.executor?.agent_id
                              ? agents.find((agent) => agent.id === node.executor?.agent_id)
                              : undefined;
                            const ownerText = ['human', 'approval'].includes(node.type)
                              ? (node.assignee?.ref
                                ? `${node.assignee.type === 'dept' ? '部门' : '角色'}:${node.assignee.ref}${node.assignee.mode === 'all' ? ' · 会签' : ''}`
                                : '')
                              : ['agent', 'sop'].includes(node.type) && node.executor
                                ? `${node.executor.mode === 'sop_session' ? 'SOP 执行' : '数字员工执行'}${
                                  node.executor.agent_id
                                    ? ` · ${selectedExecutorAgent ? employeeDisplayName(selectedExecutorAgent) : node.executor.agent_id}`
                                    : ''
                                }`
                                : '';
                            return (
                              <button
                                key={node.node_id}
                                type="button"
                                onClick={(event) => {
                                  event.stopPropagation();
                                  if (connectingFrom) {
                                    if (connectingFrom !== node.node_id) addEdgeBetween(connectingFrom, node.node_id);
                                    else setConnectingFrom(null);
                                    return;
                                  }
                                  selectNode(editing, node.node_id);
                                }}
                                onMouseUp={() => {
                                  if (connectingFrom && connectingFrom !== node.node_id) {
                                    addEdgeBetween(connectingFrom, node.node_id);
                                  }
                                }}
                                style={{ left: `${pos.x}px`, top: `${pos.y}px`, width: `${CANVAS_NODE_W}px` }}
                                className={`absolute min-h-[84px] rounded-[10px] border-[1.5px] px-[10px] py-[8px] text-left shadow-sm ${
                                  isTargetReady
                                    ? 'border-[#2563eb] bg-[#f5f8ff]'
                                    : selected
                                      ? 'border-[#18181a] bg-white'
                                      : 'border-[#e3e7f1] bg-white hover:border-[#757f9c]'
                                }`}
                              >
                                <div className="flex items-center gap-[5px]">
                                  <span className="truncate text-[12px] font-semibold text-[#18181a]">{node.name || node.node_id}</span>
                                  {isStart && (
                                    <span className="rounded-[4px] bg-[#18181a] px-[4px] py-[1px] text-[9px] text-white">起点</span>
                                  )}
                                </div>
                                <div className="mt-[3px] text-[10px] text-[#757f9c]">
                                  {NODE_TYPE_LABELS[node.type] || node.type}
                                </div>
                                <div className="mt-[2px] truncate text-[10px] text-[#9aa0ab]">{ownerText}</div>
                                <span
                                  title="拖动到目标节点完成连线"
                                  onMouseDown={(event) => {
                                    event.stopPropagation();
                                    setConnectingFrom(node.node_id);
                                    setSelectedEdge(null);
                                    setSelectedTrigger(null);
                                  }}
                                  onClick={(event) => {
                                    event.stopPropagation();
                                    setConnectingFrom(node.node_id);
                                    setSelectedEdge(null);
                                    setSelectedTrigger(null);
                                  }}
                                  className="absolute -right-[7px] top-[32px] flex h-[14px] w-[14px] cursor-crosshair items-center justify-center rounded-full border border-[#18181a] bg-white hover:bg-[#18181a]"
                                >
                                  <span className="h-[4px] w-[4px] rounded-full bg-[#18181a]" />
                                </span>
                              </button>
                            );
                          })}
                        </div>
                      </div>

                      {selectedNormalEdge && selectedEdge?.kind === 'edge' && (
                        <div className="absolute right-[12px] top-[12px] z-20 w-[300px] rounded-[12px] border-[0.5px] border-[#d9e0f0] bg-white p-[12px] shadow-lg">
                          <div className="mb-[8px] flex items-center justify-between">
                            <span className="text-[12px] font-semibold text-[#18181a]">编辑连线</span>
                            <button
                              type="button"
                              onClick={() => {
                                setSelectedEdge(null);
                                setEdgeConditionError(null);
                              }}
                              className="text-[11px] text-[#757f9c]"
                            >
                              关闭
                            </button>
                          </div>
                          <div className="grid grid-cols-2 gap-[6px]">
                            <label className={LABEL_CLS}>
                              起点
                              <select
                                value={selectedNormalEdge.source}
                                onChange={(event) => updateEdge(selectedEdge.index, { source: event.target.value })}
                                className={FIELD_CLS}
                              >
                                {editing.nodes.map((node) => (
                                  <option key={node.node_id} value={node.node_id}>{node.name || node.node_id}</option>
                                ))}
                              </select>
                            </label>
                            <label className={LABEL_CLS}>
                              终点
                              <select
                                value={selectedNormalEdge.target}
                                onChange={(event) => updateEdge(selectedEdge.index, { target: event.target.value })}
                                className={FIELD_CLS}
                              >
                                {editing.nodes.map((node) => (
                                  <option key={node.node_id} value={node.node_id}>{node.name || node.node_id}</option>
                                ))}
                              </select>
                            </label>
                          </div>
                          <label className={`${LABEL_CLS} mt-[6px]`}>
                            连线标签（可选）
                            <input
                              value={selectedNormalEdge.label || ''}
                              onChange={(event) => updateEdge(selectedEdge.index, { label: event.target.value })}
                              placeholder="例如：通过 / 金额大于 1 万"
                              className={FIELD_CLS}
                            />
                          </label>
                          <label className={`${LABEL_CLS} mt-[6px]`}>
                            条件（JSON，可留空）
                            <textarea
                              rows={3}
                              value={edgeConditionText}
                              onChange={(event) => changeEdgeCondition(selectedEdge.index, event.target.value)}
                              placeholder='例如 {"field":"form.priority","op":"eq","value":"P0"}'
                              className={`${FIELD_CLS} font-mono`}
                            />
                          </label>
                          <div className="mt-[4px] text-[10px] text-[#9aa0ab]">
                            支持 eq/neq/in/not_in/gt/gte/lt/lte/contains/is_empty/exists，可用 all/any/not 组合
                          </div>
                          {edgeConditionError && <div className="mt-[4px] text-[11px] text-[#d20b0b]">{edgeConditionError}</div>}
                          <div className="mt-[8px] flex justify-end">
                            <button
                              type="button"
                              onClick={() => removeEdge(selectedEdge.index)}
                              className="text-[11px] text-[#d20b0b]"
                            >
                              删除连线
                            </button>
                          </div>
                        </div>
                      )}

                      {selectedRejectSource && selectedEdge?.kind === 'reject' && (
                        <div className="absolute right-[12px] top-[12px] z-20 w-[300px] rounded-[12px] border-[0.5px] border-[#f0d7a8] bg-white p-[12px] shadow-lg">
                          <div className="mb-[8px] flex items-center justify-between">
                            <span className="text-[12px] font-semibold text-[#18181a]">驳回路径</span>
                            <button type="button" onClick={() => setSelectedEdge(null)} className="text-[11px] text-[#757f9c]">
                              关闭
                            </button>
                          </div>
                          <div className="mb-[6px] text-[11px] text-[#757f9c]">
                            {`阶段「${selectedRejectSource.name}」审批驳回时退回：`}
                          </div>
                          <select
                            value={selectedRejectSource.reject_to || ''}
                            onChange={(event) => updateRejectTarget(selectedRejectSource.node_id, event.target.value)}
                            className={FIELD_CLS}
                          >
                            <option value="">不退回（直接终止流程）</option>
                            {editing.nodes
                              .filter((node) => node.node_id !== selectedRejectSource.node_id && node.type !== 'end')
                              .map((node) => (
                                <option key={node.node_id} value={node.node_id}>{node.name || node.node_id}</option>
                              ))}
                          </select>
                          <div className="mt-[8px] flex justify-end">
                            <button
                              type="button"
                              onClick={() => {
                                updateRejectTarget(selectedRejectSource.node_id, '');
                                setSelectedEdge(null);
                              }}
                              className="text-[11px] text-[#d20b0b]"
                            >
                              删除驳回路径
                            </button>
                          </div>
                        </div>
                      )}

                      {selectedTrigger && editing && (
                        <div className="absolute right-[12px] top-[12px] z-20 w-[300px] rounded-[12px] border-[0.5px] border-[#d9e0f0] bg-white p-[12px] shadow-lg">
                          {selectedTrigger.kind === 'manual' ? (
                            <>
                              <div className="mb-[8px] flex items-center justify-between">
                                <span className="text-[12px] font-semibold text-[#18181a]">手动发起（内置）</span>
                                <button type="button" onClick={() => setSelectedTrigger(null)} className="text-[11px] text-[#757f9c]">
                                  关闭
                                </button>
                              </div>
                              <div className="text-[11px] leading-[17px] text-[#757f9c]">
                                流程发布后，有权限的角色或部门成员可在流程中心手动发起。也可以添加定时、Webhook 或事件触发。
                              </div>
                              <button
                                type="button"
                                onClick={addTrigger}
                                className="mt-[8px] h-[28px] w-full rounded-[8px] bg-[#18181a] text-[11px] text-white"
                              >
                                + 添加触发方式
                              </button>
                            </>
                          ) : selectedTrigger.kind === 'config' && selectedTriggerData ? (
                            <>
                              <div className="mb-[8px] flex items-center justify-between">
                                <span className="text-[12px] font-semibold text-[#18181a]">编辑触发方式</span>
                                <button type="button" onClick={() => setSelectedTrigger(null)} className="text-[11px] text-[#757f9c]">
                                  关闭
                                </button>
                              </div>
                              <div className="grid grid-cols-2 gap-[6px]">
                                <label className={LABEL_CLS}>
                                  类型
                                  <select
                                    value={selectedTriggerData.type}
                                    onChange={(event) => updateTrigger(selectedTrigger.index, { type: event.target.value })}
                                    className={FIELD_CLS}
                                  >
                                    <option value="schedule">定时</option>
                                    <option value="webhook">Webhook</option>
                                    <option value="event">事件</option>
                                  </select>
                                </label>
                                <label className={LABEL_CLS}>
                                  名称
                                  <input
                                    value={selectedTriggerData.name || ''}
                                    onChange={(event) => updateTrigger(selectedTrigger.index, { name: event.target.value })}
                                    className={FIELD_CLS}
                                  />
                                </label>
                              </div>
                              <label className="mt-[6px] flex items-center gap-[6px] text-[11px] text-[#464c5e]">
                                <input
                                  type="checkbox"
                                  checked={selectedTriggerData.enabled !== false}
                                  onChange={(event) => updateTrigger(selectedTrigger.index, { enabled: event.target.checked })}
                                />
                                启用该触发方式
                              </label>
                              {selectedTriggerData.type === 'schedule' && (
                                <label className={`${LABEL_CLS} mt-[6px]`}>
                                  间隔（秒）
                                  <input
                                    type="number"
                                    min={1}
                                    value={Number(selectedTriggerData.config?.interval_seconds || 3600)}
                                    onChange={(event) => updateTriggerConfig(selectedTrigger.index, { interval_seconds: Number(event.target.value) || 0 })}
                                    className={FIELD_CLS}
                                  />
                                </label>
                              )}
                              {selectedTriggerData.type === 'webhook' && (
                                <label className={`${LABEL_CLS} mt-[6px]`}>
                                  校验 Token
                                  <input
                                    value={text(selectedTriggerData.config?.token)}
                                    onChange={(event) => updateTriggerConfig(selectedTrigger.index, { token: event.target.value })}
                                    placeholder="回调时需携带的 token"
                                    className={`${FIELD_CLS} font-mono`}
                                  />
                                </label>
                              )}
                              {selectedTriggerData.type === 'event' && (
                                <label className={`${LABEL_CLS} mt-[6px]`}>
                                  事件类型
                                  <input
                                    value={text(selectedTriggerData.config?.event_type)}
                                    onChange={(event) => updateTriggerConfig(selectedTrigger.index, { event_type: event.target.value })}
                                    placeholder="例如：order.created"
                                    className={FIELD_CLS}
                                  />
                                </label>
                              )}
                              <div className="mt-[8px] flex justify-end">
                                <button
                                  type="button"
                                  onClick={() => removeTrigger(selectedTrigger.index)}
                                  className="text-[11px] text-[#d20b0b]"
                                >
                                  删除触发方式
                                </button>
                              </div>
                            </>
                          ) : null}
                        </div>
                      )}
                    </div>
                  </div>

                  <aside className="rounded-[12px] border-[0.5px] border-[#e3e7f1]">
                    {!selectedNode ? (
                      <div className="p-[12px] text-[12px] text-[#757f9c]">点击画布中的阶段进行配置</div>
                    ) : (
                      <div className="flex max-h-[76vh] flex-col gap-[8px] overflow-y-auto p-[12px]">
                        <div className="flex items-center justify-between">
                          <span className="text-[13px] font-semibold text-[#18181a]">阶段配置</span>
                          <button
                            type="button"
                            onClick={removeSelectedNode}
                            disabled={selectedNode.node_id === 'n_end' || selectedNode.type === 'end'}
                            className="text-[11px] text-[#9aa0ab] hover:text-[#d20b0b] disabled:opacity-30"
                          >
                            删除阶段
                          </button>
                        </div>

                        {isAdmin && (
                          <div className="rounded-[10px] border-[0.5px] border-[#d9e0f0] bg-[#f7f9ff] p-[8px]">
                            <div className="text-[11px] font-semibold text-[#18181a]">AI 修改当前阶段</div>
                            <div className="mt-[4px] flex gap-[4px]">
                              <input
                                value={stageAiInput}
                                onChange={(event) => setStageAiInput(event.target.value)}
                                onKeyDown={(event) => {
                                  if (event.key === 'Enter' && !event.shiftKey) {
                                    event.preventDefault();
                                    void runProcessAssistant(stageAiInput, 'stage');
                                  }
                                }}
                                placeholder="如：改成主管审批，增加审批意见字段"
                                className="min-w-0 flex-1 rounded-[6px] border-[0.5px] border-[#e3e7f1] bg-white px-[6px] py-[4px] text-[11px]"
                              />
                              <button
                                type="button"
                                onClick={() => void runProcessAssistant(stageAiInput, 'stage')}
                                disabled={aiBusy || !stageAiInput.trim()}
                                className="h-[28px] rounded-[6px] bg-[#18181a] px-[8px] text-[11px] text-white disabled:opacity-40"
                              >
                                {aiBusy ? '…' : '生成'}
                              </button>
                            </div>
                          </div>
                        )}

                        <DrawerSection title="基础信息" defaultOpen>
                          <label className={LABEL_CLS}>
                            名称
                            <input
                              value={selectedNode.name}
                              onChange={(event) => updateNodeField('name', event.target.value)}
                              className={FIELD_CLS}
                            />
                          </label>
                          <label className={LABEL_CLS}>
                            类型
                            <select
                              value={selectedNode.type}
                              onChange={(event) => updateNodeField('type', event.target.value)}
                              className={FIELD_CLS}
                            >
                              {!NODE_TYPES.includes(selectedNode.type) && (
                                <option value={selectedNode.type}>{`${NODE_TYPE_LABELS[selectedNode.type] || selectedNode.type}（${selectedNode.type}）`}</option>
                              )}
                              {NODE_TYPE_GROUPS.map((group) => (
                                <optgroup key={group.label} label={group.label}>
                                  {group.types.map((type) => (
                                    <option key={type} value={type}>{`${NODE_TYPE_LABELS[type] || type}（${type}）`}</option>
                                  ))}
                                </optgroup>
                              ))}
                            </select>
                          </label>
                          <div className="rounded-[7px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[8px] py-[6px] text-[10px] leading-[1.6] text-[#757f9c]">
                            <span className="font-semibold text-[#464c5e]">{`当前类型：${NODE_TYPE_LABELS[selectedNode.type] || selectedNode.type}`}</span>
                            {` —— ${NODE_TYPE_DESCRIPTIONS[selectedNode.type] || '自定义阶段类型'}`}
                          </div>
                          <label className={LABEL_CLS}>
                            阶段指令
                            <textarea
                              value={selectedNode.instruction || ''}
                              onChange={(event) => updateNodeField('instruction', event.target.value)}
                              rows={2}
                              placeholder="告诉处理人 / 数字员工本阶段要做什么"
                              className={FIELD_CLS}
                            />
                          </label>
                          {['human', 'approval'].includes(selectedNode.type) && (
                            <div className="grid grid-cols-3 gap-[6px]">
                              <label className={LABEL_CLS}>
                                指派类型
                                <select
                                  value={selectedNode.assignee?.type || 'role'}
                                  onChange={(event) => patchSelectedNode({
                                    assignee: {
                                      ...(selectedNode.assignee || { mode: 'any' }),
                                      type: event.target.value,
                                      ref: selectedNode.assignee?.ref || 'member',
                                    },
                                  })}
                                  className={FIELD_CLS}
                                >
                                  <option value="role">角色</option>
                                  <option value="dept">部门</option>
                                </select>
                              </label>
                              <label className={LABEL_CLS}>
                                角色 / 部门
                                <input
                                  value={selectedNode.assignee?.ref || ''}
                                  onChange={(event) => patchSelectedNode({
                                    assignee: {
                                      ...(selectedNode.assignee || { type: 'role', mode: 'any' }),
                                      ref: event.target.value,
                                    },
                                  })}
                                  className={FIELD_CLS}
                                />
                              </label>
                              <label className={LABEL_CLS}>
                                处理方式
                                <select
                                  value={selectedNode.assignee?.mode || 'any'}
                                  onChange={(event) => patchSelectedNode({
                                    assignee: {
                                      ...(selectedNode.assignee || { type: 'role', ref: '' }),
                                      mode: event.target.value,
                                    },
                                  })}
                                  className={FIELD_CLS}
                                >
                                  <option value="any">任一处理</option>
                                  <option value="all">全部会签</option>
                                </select>
                              </label>
                            </div>
                          )}
                          {['approval', 'human'].includes(selectedNode.type) && (
                            <label className={LABEL_CLS}>
                              驳回退回阶段
                              <select
                                value={selectedNode.reject_to || ''}
                                onChange={(event) => updateNodeField('reject_to', event.target.value || null)}
                                className={FIELD_CLS}
                              >
                                <option value="">不退回（直接终止流程）</option>
                                {editing.nodes
                                  .filter((node) => node.node_id !== selectedNode.node_id && node.type !== 'end')
                                  .map((node) => (
                                    <option key={node.node_id} value={node.node_id}>{node.name || node.node_id}</option>
                                  ))}
                              </select>
                            </label>
                          )}
                          {['agent', 'sop'].includes(selectedNode.type) && (
                            <div className="grid grid-cols-2 gap-[6px]">
                              <label className={LABEL_CLS}>
                                执行模式
                                <select
                                  value={selectedNode.executor?.mode || 'agent_auto'}
                                  onChange={(event) => updateNodeField('executor', {
                                    ...(selectedNode.executor || {}),
                                    mode: event.target.value,
                                  })}
                                  className={FIELD_CLS}
                                >
                                  <option value="agent_auto">数字员工自动执行</option>
                                  <option value="sop_session">绑定 SOP 会话</option>
                                </select>
                              </label>
                              <label className={LABEL_CLS}>
                                数字员工（账号内可见）
                                <select
                                  value={selectedNode.executor?.agent_id || ''}
                                  onChange={(event) => updateNodeField('executor', {
                                    ...(selectedNode.executor || { mode: 'agent_auto' }),
                                    agent_id: event.target.value,
                                  })}
                                  className={FIELD_CLS}
                                >
                                  <option value="">{agents.length === 0 ? '暂无可选数字员工' : '请选择数字员工'}</option>
                                  {selectedNode.executor?.agent_id && !agents.some((agent) => agent.id === selectedNode.executor?.agent_id) && (
                                    <option value={selectedNode.executor.agent_id}>
                                      {`历史/不可见：${selectedNode.executor.agent_id}`}
                                    </option>
                                  )}
                                  {agents.map((agent) => (
                                    <option key={agent.id} value={agent.id}>{employeeDisplayNameWithCreator(agent)}</option>
                                  ))}
                                </select>
                              </label>
                              {agentsLoadError && (
                                <div className="col-span-2 text-[10px] text-[#d20b0b]">{agentsLoadError}</div>
                              )}
                              {!agentsLoadError && agents.length === 0 && (
                                <div className="col-span-2 text-[10px] text-[#a25a00]">
                                  当前账号暂无可用的数字员工，请先在「我的数字员工」中确认员工已启用且对当前账号可见。
                                </div>
                              )}
                              <label className={`${LABEL_CLS} col-span-2`}>
                                SOP Skill ID
                                <input
                                  value={selectedNode.executor?.sop_skill_id || ''}
                                  onChange={(event) => updateNodeField('executor', {
                                    ...(selectedNode.executor || { mode: 'sop_session' }),
                                    sop_skill_id: event.target.value,
                                  })}
                                  className={`${FIELD_CLS} font-mono`}
                                />
                              </label>
                            </div>
                          )}
                          {selectedNode.type === 'subprocess' && (
                            <label className={LABEL_CLS}>
                              子流程标识（definition_key）
                              <input
                                value={selectedNode.subprocess?.definition_key || ''}
                                onChange={(event) => updateNodeField('subprocess', {
                                  ...(selectedNode.subprocess || { definition_key: '' }),
                                  definition_key: event.target.value,
                                })}
                                className={FIELD_CLS}
                              />
                            </label>
                          )}
                        </DrawerSection>

                        <DrawerSection title={`表单字段（${(selectedNode.form || []).length}）`}>
                          {(selectedNode.form || []).length === 0 && (
                            <div className="text-[11px] text-[#9aa0ab]">暂无表单字段</div>
                          )}
                          {(selectedNode.form || []).map((field, index) => (
                            <div key={index} className="rounded-[8px] border border-[#eef0f5] bg-[#fafbfc] p-[6px]">
                              <div className="flex gap-[4px]">
                                <input
                                  value={field.key || ''}
                                  placeholder="字段 key"
                                  onChange={(event) => updateNodeList('form', index, { key: event.target.value })}
                                  className={`${FIELD_BASE} min-w-0 flex-1 font-mono`}
                                />
                                <button
                                  type="button"
                                  onClick={() => removeNodeListItem('form', index)}
                                  className="px-[4px] text-[11px] text-[#9aa0ab] hover:text-[#d20b0b]"
                                >
                                  删除
                                </button>
                              </div>
                              <div className="mt-[4px] flex gap-[4px]">
                                <input
                                  value={field.label || ''}
                                  placeholder="显示名称"
                                  onChange={(event) => updateNodeList('form', index, { label: event.target.value })}
                                  className={`${FIELD_BASE} min-w-0 flex-1`}
                                />
                                <select
                                  value={field.type || 'text'}
                                  onChange={(event) => updateNodeList('form', index, { type: event.target.value })}
                                  className={`${FIELD_BASE} w-[86px] shrink-0`}
                                >
                                  {['text', 'textarea', 'number', 'date', 'select', 'multiselect', 'user', 'attachment'].map((type) => (
                                    <option key={type} value={type}>{type}</option>
                                  ))}
                                </select>
                              </div>
                              <label className="mt-[4px] flex items-center gap-[4px] text-[10px] text-[#757f9c]">
                                <input
                                  type="checkbox"
                                  checked={Boolean(field.required)}
                                  onChange={(event) => updateNodeList('form', index, { required: event.target.checked })}
                                />
                                必填
                              </label>
                              {(field.type === 'select' || field.type === 'multiselect') && (
                                <input
                                  value={(field.options || []).join(',')}
                                  placeholder="选项，用逗号分隔"
                                  onChange={(event) => updateNodeList('form', index, {
                                    options: event.target.value.split(',').map((item) => item.trim()).filter(Boolean),
                                  })}
                                  className={`${FIELD_CLS} mt-[4px]`}
                                />
                              )}
                            </div>
                          ))}
                          <button
                            type="button"
                            onClick={() => addNodeListItem('form')}
                            className="h-[26px] rounded-[8px] border-[0.5px] border-[#e3e7f1] bg-white px-[8px] text-[11px] text-[#464c5e]"
                          >
                            + 添加字段
                          </button>
                        </DrawerSection>

                        <DrawerSection title="产出物与检查项">
                          <div className="text-[11px] font-semibold text-[#18181a]">产出物</div>
                          {(selectedNode.artifacts || []).length === 0 && (
                            <div className="text-[11px] text-[#9aa0ab]">暂无产出物</div>
                          )}
                          {(selectedNode.artifacts || []).map((artifact, index) => (
                            <div key={index} className="rounded-[8px] border border-[#eef0f5] bg-[#fafbfc] p-[6px]">
                              <div className="flex gap-[4px]">
                                <input
                                  value={artifact.key || ''}
                                  placeholder="key"
                                  onChange={(event) => updateNodeList('artifacts', index, { key: event.target.value })}
                                  className={`${FIELD_BASE} min-w-0 flex-1 font-mono`}
                                />
                                <button
                                  type="button"
                                  onClick={() => removeNodeListItem('artifacts', index)}
                                  className="px-[4px] text-[11px] text-[#9aa0ab] hover:text-[#d20b0b]"
                                >
                                  删除
                                </button>
                              </div>
                              <div className="mt-[4px] flex gap-[4px]">
                                <input
                                  value={artifact.name || ''}
                                  placeholder="名称"
                                  onChange={(event) => updateNodeList('artifacts', index, { name: event.target.value })}
                                  className={`${FIELD_BASE} min-w-0 flex-1`}
                                />
                                <select
                                  value={artifact.kind || 'text'}
                                  onChange={(event) => updateNodeList('artifacts', index, { kind: event.target.value })}
                                  className={`${FIELD_BASE} w-[76px] shrink-0`}
                                >
                                  <option value="text">文本</option>
                                  <option value="link">链接</option>
                                  <option value="file">文件</option>
                                </select>
                              </div>
                              <label className="mt-[4px] flex items-center gap-[4px] text-[10px] text-[#757f9c]">
                                <input
                                  type="checkbox"
                                  checked={artifact.required !== false}
                                  onChange={(event) => updateNodeList('artifacts', index, { required: event.target.checked })}
                                />
                                必填
                              </label>
                            </div>
                          ))}
                          <button
                            type="button"
                            onClick={() => addNodeListItem('artifacts')}
                            className="h-[26px] rounded-[8px] border-[0.5px] border-[#e3e7f1] bg-white px-[8px] text-[11px] text-[#464c5e]"
                          >
                            + 添加产出物
                          </button>

                          <div className="mt-[6px] text-[11px] font-semibold text-[#18181a]">准入检查项</div>
                          {(selectedNode.checks || []).length === 0 && (
                            <div className="text-[11px] text-[#9aa0ab]">暂无检查项</div>
                          )}
                          {(selectedNode.checks || []).map((check, index) => (
                            <div key={index} className="flex gap-[4px]">
                              <input
                                value={check.key || ''}
                                placeholder="key"
                                onChange={(event) => updateNodeList('checks', index, { key: event.target.value })}
                                className={`${FIELD_BASE} w-[96px] min-w-0 font-mono`}
                              />
                              <input
                                value={check.label || ''}
                                placeholder="检查项名称"
                                onChange={(event) => updateNodeList('checks', index, { label: event.target.value })}
                                className={`${FIELD_BASE} min-w-0 flex-1`}
                              />
                              <button
                                type="button"
                                onClick={() => removeNodeListItem('checks', index)}
                                className="px-[4px] text-[11px] text-[#9aa0ab] hover:text-[#d20b0b]"
                              >
                                删
                              </button>
                            </div>
                          ))}
                          <button
                            type="button"
                            onClick={() => addNodeListItem('checks')}
                            className="h-[26px] rounded-[8px] border-[0.5px] border-[#e3e7f1] bg-white px-[8px] text-[11px] text-[#464c5e]"
                          >
                            + 添加检查项
                          </button>
                        </DrawerSection>

                        <DrawerSection title="准入与 SLA">
                          <label className="flex items-center gap-[6px] text-[11px] text-[#464c5e]">
                            <input
                              type="checkbox"
                              checked={selectedNode.admission?.require_artifacts ?? true}
                              onChange={(event) => updateNodeAdmission({ require_artifacts: event.target.checked })}
                            />
                            提交前校验必填产出物
                          </label>
                          <label className="flex items-center gap-[6px] text-[11px] text-[#464c5e]">
                            <input
                              type="checkbox"
                              checked={selectedNode.admission?.require_checks ?? true}
                              onChange={(event) => updateNodeAdmission({ require_checks: event.target.checked })}
                            />
                            提交前校验准入检查项
                          </label>
                          <label className="flex items-center gap-[6px] text-[11px] text-[#464c5e]">
                            <input
                              type="checkbox"
                              checked={selectedNode.admission?.require_approval ?? false}
                              onChange={(event) => updateNodeAdmission({ require_approval: event.target.checked })}
                            />
                            需要审批通过
                          </label>
                          <div className="mt-[4px] flex items-center justify-between">
                            <span className="text-[11px] font-semibold text-[#18181a]">SLA 超时</span>
                            <label className="flex items-center gap-[4px] text-[10px] text-[#757f9c]">
                              <input
                                type="checkbox"
                                checked={Boolean(selectedNode.sla && Number(selectedNode.sla.duration_seconds || 0) > 0)}
                                onChange={(event) => updateNodeSla({}, event.target.checked)}
                              />
                              启用
                            </label>
                          </div>
                          {selectedNode.sla && Number(selectedNode.sla.duration_seconds || 0) > 0 && (
                            <div className="grid grid-cols-2 gap-[6px]">
                              <label className={LABEL_CLS}>
                                时长（秒）
                                <input
                                  type="number"
                                  min={1}
                                  value={Number(selectedNode.sla.duration_seconds || 0)}
                                  onChange={(event) => updateNodeSla({ duration_seconds: Number(event.target.value) || 0 })}
                                  className={FIELD_CLS}
                                />
                              </label>
                              <label className={LABEL_CLS}>
                                升级对象
                                <select
                                  value={selectedNode.sla.escalate_to || 'admin'}
                                  onChange={(event) => updateNodeSla({ escalate_to: event.target.value })}
                                  className={FIELD_CLS}
                                >
                                  <option value="admin">管理员</option>
                                  <option value="role">角色</option>
                                  <option value="dept">部门</option>
                                </select>
                              </label>
                              {selectedNode.sla.escalate_to !== 'admin' && (
                                <label className={`${LABEL_CLS} col-span-2`}>
                                  升级角色 / 部门
                                  <input
                                    value={selectedNode.sla.escalate_ref || ''}
                                    onChange={(event) => updateNodeSla({ escalate_ref: event.target.value })}
                                    className={FIELD_CLS}
                                  />
                                </label>
                              )}
                              <div className="col-span-2 text-[10px] text-[#9aa0ab]">
                                {`约 ${Math.round((Number(selectedNode.sla.duration_seconds || 0) / 3600) * 10) / 10} 小时`}
                              </div>
                            </div>
                          )}
                        </DrawerSection>

                        <DrawerSection title="高级">
                          <label className={LABEL_CLS}>
                            节点 ID
                            <input
                              value={selectedNode.node_id}
                              onChange={(event) => renameSelectedNode(event.target.value)}
                              className={`${FIELD_CLS} font-mono`}
                            />
                          </label>
                          {selectedNode.type === 'join' && (
                            <label className={LABEL_CLS}>
                              汇聚策略
                              <select
                                value={selectedNode.join_policy || 'all'}
                                onChange={(event) => patchSelectedNode({ join_policy: event.target.value })}
                                className={FIELD_CLS}
                              >
                                <option value="all">等待全部并行分支</option>
                                <option value="any">任一分支到达即可</option>
                              </select>
                            </label>
                          )}
                          <label className={LABEL_CLS}>
                            阶段 JSON（高级用户直接编辑）
                            <textarea
                              value={nodeJsonText}
                              onChange={(event) => setNodeJsonText(event.target.value)}
                              rows={8}
                              className={`${FIELD_CLS} font-mono`}
                            />
                          </label>
                          {nodeJsonError && <div className="text-[11px] text-[#d20b0b]">{nodeJsonError}</div>}
                          <button
                            type="button"
                            onClick={applyNodeJson}
                            className="h-[26px] rounded-[8px] bg-[#18181a] px-[8px] text-[11px] text-white"
                          >
                            应用阶段 JSON
                          </button>
                        </DrawerSection>
                      </div>
                    )}
                  </aside>
                </div>
              </div>
            )}
          </section>
        </div>
      )}

      {activeTab === 'templates' && (
        <div className="mt-[16px] grid grid-cols-1 gap-[12px] md:grid-cols-2 xl:grid-cols-3">
          {templates.length === 0 && (
            <div className="rounded-[14px] border-[0.5px] border-[#e3e7f1] bg-white px-[16px] py-[16px] text-[13px] text-[#757f9c]">
              暂无模板
            </div>
          )}
          {templates.map((template) => (
            <div key={template.key} className="flex flex-col gap-[8px] rounded-[14px] border-[0.5px] border-[#e3e7f1] bg-white p-[14px]">
              <div className="flex items-center gap-[8px]">
                <span className="text-[14px] font-semibold text-[#18181a]">{template.name}</span>
                {template.category && (
                  <span className="rounded-[6px] bg-[#f2f3f7] px-[6px] py-[1px] text-[11px] text-[#464c5e]">{template.category}</span>
                )}
              </div>
              <p className="text-[12px] leading-[18px] text-[#757f9c]">{template.description || '—'}</p>
              <div className="text-[11px] text-[#9aa0ab]">
                {template.definition?.nodes?.length || 0} 个阶段 · {template.definition?.edges?.length || 0} 条连线
              </div>
              <button
                type="button"
                disabled={!isAdmin || actionBusy}
                onClick={() => void useTemplate(template.key)}
                className="mt-auto h-[30px] rounded-[10px] bg-[#18181a] px-[12px] text-[12px] text-white disabled:opacity-40"
              >
                使用模板创建流程
              </button>
            </div>
          ))}
        </div>
      )}

      {activeTab === 'center' && (
        <div className="mt-[16px] grid grid-cols-1 items-start gap-[16px] xl:grid-cols-[minmax(0,1fr)_420px]">
          <div className="flex flex-col gap-[14px]">
            <section className="rounded-[16px] border-[0.5px] border-[#e3e7f1] bg-white p-[14px]">
              <div className="mb-[10px] text-[14px] font-semibold text-[#18181a]">发起流程</div>
              <div className="grid grid-cols-1 gap-[8px] md:grid-cols-2">
                <label className="flex flex-col gap-[4px] text-[12px] text-[#464c5e]">
                  已发布流程
                  <select
                    value={startDefinitionKey}
                    onChange={(event) => {
                      setStartDefinitionKey(event.target.value);
                      setStartFormValues({});
                    }}
                    className="h-[32px] rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[8px] text-[12px]"
                  >
                    <option value="">请选择流程</option>
                    {publishedDefinitions.map((row) => (
                      <option key={row.id} value={row.key}>{row.name}</option>
                    ))}
                  </select>
                </label>
                <label className="flex flex-col gap-[4px] text-[12px] text-[#464c5e]">
                  流程标题
                  <input
                    value={startTitle}
                    onChange={(event) => setStartTitle(event.target.value)}
                    placeholder="不填自动生成"
                    className="h-[32px] rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[8px] text-[12px]"
                  />
                </label>
              </div>
              {(currentDefinition?.start_form || []).length > 0 && (
                <div className="mt-[10px] grid grid-cols-1 gap-[8px] md:grid-cols-2">
                  {(currentDefinition?.start_form || []).map((field) => (
                    <label key={field.key} className="flex flex-col gap-[4px] text-[12px] text-[#464c5e]">
                      {`${field.label || field.key}${field.required ? ' *' : ''}`}
                      {field.type === 'select' || field.type === 'multiselect' ? (
                        <select
                          value={startFormValues[field.key] || ''}
                          onChange={(event) => setStartFormValues({ ...startFormValues, [field.key]: event.target.value })}
                          className="h-[32px] rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[8px] text-[12px]"
                        >
                          <option value="">请选择</option>
                          {(field.options || []).map((option) => <option key={option} value={option}>{option}</option>)}
                        </select>
                      ) : (
                        <input
                          type={field.type === 'number' ? 'number' : field.type === 'date' ? 'date' : 'text'}
                          value={startFormValues[field.key] || ''}
                          onChange={(event) => setStartFormValues({ ...startFormValues, [field.key]: event.target.value })}
                          className="h-[32px] rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[8px] text-[12px]"
                        />
                      )}
                    </label>
                  ))}
                </div>
              )}
              <button
                type="button"
                disabled={!currentDefinition || actionBusy}
                onClick={() => void startInstance()}
                className="mt-[10px] h-[32px] rounded-[10px] bg-[#18181a] px-[16px] text-[12px] text-white disabled:opacity-40"
              >
                发起
              </button>
            </section>

            <section className="rounded-[16px] border-[0.5px] border-[#e3e7f1] bg-white">
              <div className="border-b border-[#eef0f5] px-[14px] py-[10px] text-[14px] font-semibold text-[#18181a]">
                {`流程实例（${instances.length}）`}
              </div>
              <div className="overflow-auto">
                <table className="w-full text-left text-[12px]">
                  <thead className="text-[11px] text-[#757f9c]">
                    <tr>
                      <th className="px-[12px] py-[8px]">标题</th>
                      <th className="px-[12px] py-[8px]">流程</th>
                      <th className="px-[12px] py-[8px]">状态</th>
                      <th className="px-[12px] py-[8px]">当前阶段</th>
                      <th className="px-[12px] py-[8px]">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {instances.map((item) => (
                      <tr key={item.id} className="border-t border-[#eef0f5]">
                        <td className="px-[12px] py-[8px] font-medium text-[#18181a]">{item.title}</td>
                        <td className="px-[12px] py-[8px] text-[#757f9c]">{item.definition_name || item.definition_key || '—'}</td>
                        <td className="px-[12px] py-[8px]">{statusLabel(item.status)}</td>
                        <td className="px-[12px] py-[8px] font-mono text-[11px] text-[#757f9c]">{(item.current_node_ids || []).join(', ') || '—'}</td>
                        <td className="px-[12px] py-[8px]">
                          <div className="flex flex-wrap gap-[6px]">
                            <button type="button" onClick={() => void openInstance(item.id)} className="text-[#18181a] underline">详情</button>
                            {['running', 'suspended'].includes(item.status) && Boolean(item.variables?.form) && (
                              <>
                                {isAdmin && item.status === 'running' && (
                                  <button type="button" onClick={() => void instanceAction(item.id, 'suspend')} className="text-[#757f9c] hover:underline">挂起</button>
                                )}
                                {isAdmin && item.status === 'suspended' && (
                                  <button type="button" onClick={() => void instanceAction(item.id, 'resume')} className="text-[#757f9c] hover:underline">恢复</button>
                                )}
                                {isAdmin && (
                                  <button type="button" onClick={() => void instanceAction(item.id, 'terminate')} className="text-[#d20b0b] hover:underline">终止</button>
                                )}
                              </>
                            )}
                          </div>
                        </td>
                      </tr>
                    ))}
                    {instances.length === 0 && (
                      <tr><td colSpan={5} className="px-[12px] py-[16px] text-center text-[#9aa0ab]">暂无流程实例</td></tr>
                    )}
                  </tbody>
                </table>
              </div>
            </section>
          </div>

          <section className="rounded-[16px] border-[0.5px] border-[#e3e7f1] bg-white p-[14px]">
            {!detail ? (
              <div className="text-[12px] text-[#757f9c]">点击实例「详情」查看时间线与阶段记录</div>
            ) : (
              <div className="flex flex-col gap-[10px]">
                <div className="flex items-center justify-between">
                  <span className="text-[14px] font-semibold text-[#18181a]">{detail.instance.title}</span>
                  <button type="button" onClick={() => { setDetail(null); setActiveTask(null); }} className="text-[11px] text-[#757f9c]">关闭</button>
                </div>
                <div className="grid grid-cols-2 gap-[6px] text-[12px] text-[#757f9c]">
                  <div>状态：{statusLabel(detail.instance.status)}</div>
                  <div>流程：{detail.instance.definition_name || detail.instance.definition_key}</div>
                  <div>当前阶段：{detail.instance.current_node_ids.join(', ') || '—'}</div>
                  <div>开始：{detail.instance.started_at?.slice(0, 19).replace('T', ' ') || '—'}</div>
                </div>
                {Boolean(detail.instance.variables?.form) && Object.keys(detail.instance.variables?.form as Dict).length > 0 && (
                  <div className="rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] p-[8px] text-[11px] text-[#464c5e]">
                    <div className="mb-[4px] font-semibold text-[#18181a]">发起表单</div>
                    {Object.entries(detail.instance.variables?.form as Dict).map(([key, value]) => (
                      <div key={key}>{`${key}: ${Array.isArray(value) ? value.join(', ') : text(value)}`}</div>
                    ))}
                  </div>
                )}

                {(detail.tasks || []).length > 0 && (
                  <div>
                    <div className="mb-[6px] text-[12px] font-semibold text-[#18181a]">阶段任务</div>
                    <div className="flex flex-col gap-[6px]">
                      {detail.tasks.map((task) => (
                        <button
                          key={task.id}
                          type="button"
                          onClick={() => { setActiveTask(task); prepareTask(task); setActiveTab('todos'); }}
                          className="rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[10px] py-[8px] text-left text-[12px] hover:bg-white"
                        >
                          <div className="flex items-center gap-[6px]">
                            <span className="font-semibold text-[#18181a]">{task.node_name}</span>
                            <span className="rounded-[5px] bg-[#f2f3f7] px-[6px] py-[1px] text-[10px] text-[#464c5e]">{task.node_type}</span>
                            <span className="ml-auto text-[11px] text-[#757f9c]">{statusLabel(task.status)}</span>
                          </div>
                          {(task.escalation_level || 0) > 0 && (
                            <div className="mt-[3px] text-[11px] text-[#d97706]">{`已催办/升级 ${task.escalation_level} 次`}</div>
                          )}
                        </button>
                      ))}
                    </div>
                  </div>
                )}

                {(detail.events || []).length > 0 && (
                  <div>
                    <div className="mb-[6px] text-[12px] font-semibold text-[#18181a]">事件时间线</div>
                    <div className="flex max-h-[240px] flex-col gap-[4px] overflow-y-auto">
                      {detail.events.slice().reverse().map((event) => (
                        <div key={event.id} className="text-[11px] text-[#757f9c]">
                          <span className="font-mono text-[#9aa0ab]">{text(event.created_at).slice(11, 19)}</span>
                          {' '}
                          <span className="text-[#464c5e]">{event.event_type}</span>
                          {event.payload?.node_name ? ` · ${text(event.payload.node_name)}` : ''}
                        </div>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            )}
          </section>
        </div>
      )}

      {activeTab === 'todos' && (
        <div className="mt-[16px] grid grid-cols-1 items-start gap-[16px] xl:grid-cols-2">
          <section className="rounded-[16px] border-[0.5px] border-[#e3e7f1] bg-white">
            <div className="border-b border-[#eef0f5] px-[14px] py-[10px] text-[14px] font-semibold text-[#18181a]">
              {`我的待办（${todos.length}）`}
            </div>
            <div className="flex max-h-[70vh] flex-col gap-[8px] overflow-y-auto p-[12px]">
              {todos.length === 0 && (
                <div className="text-[12px] text-[#9aa0ab]">暂无待办任务</div>
              )}
              {todos.map((task) => (
                <button
                  key={task.id}
                  type="button"
                  onClick={() => void openTask(task.id)}
                  className={`rounded-[12px] border-[0.5px] p-[10px] text-left ${
                    activeTask?.id === task.id ? 'border-[#18181a] bg-[#f6f6f6]' : 'border-[#e3e7f1] bg-white hover:bg-[#fafbfc]'
                  }`}
                >
                  <div className="flex items-center gap-[6px]">
                    <span className="text-[13px] font-semibold text-[#18181a]">{task.node_name}</span>
                    <span className="rounded-[5px] bg-[#f2f3f7] px-[6px] py-[1px] text-[10px] text-[#464c5e]">{task.instance_title}</span>
                    <span className="ml-auto text-[11px] text-[#757f9c]">{statusLabel(task.status)}</span>
                  </div>
                  <div className="mt-[4px] text-[11px] text-[#757f9c]">
                    {task.assignee_type}:{task.assignee_ref} · {task.assign_mode === 'all' ? '会签' : '任一'} · {task.execution_mode}
                  </div>
                </button>
              ))}
            </div>
          </section>

          <section className="rounded-[16px] border-[0.5px] border-[#e3e7f1] bg-white p-[14px]">
            {!activeTask ? (
              <div className="text-[12px] text-[#757f9c]">选择左侧待办任务进行处理</div>
            ) : (
              <div className="flex flex-col gap-[10px]">
                <div>
                  <div className="text-[14px] font-semibold text-[#18181a]">{activeTask.node_name}</div>
                  <div className="mt-[2px] text-[12px] text-[#757f9c]">
                    {activeTask.instance_title} · {activeTask.node_type} · {statusLabel(activeTask.status)}
                  </div>
                </div>
                {activeTask.instruction && (
                  <div className="rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[10px] py-[8px] text-[12px] text-[#464c5e]">
                    {activeTask.instruction}
                  </div>
                )}
                {(activeTask.form || []).map((field) => (
                  <label key={field.key} className="flex flex-col gap-[3px] text-[12px] text-[#464c5e]">
                    {`${field.label || field.key}${field.required ? ' *' : ''}`}
                    {field.type === 'textarea' ? (
                      <textarea
                        value={taskFormValues[field.key] || ''}
                        onChange={(event) => setTaskFormValues({ ...taskFormValues, [field.key]: event.target.value })}
                        rows={3}
                        className="rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[8px] py-[5px] text-[12px]"
                      />
                    ) : (
                      <input
                        type={field.type === 'number' ? 'number' : field.type === 'date' ? 'date' : 'text'}
                        value={taskFormValues[field.key] || ''}
                        onChange={(event) => setTaskFormValues({ ...taskFormValues, [field.key]: event.target.value })}
                        className="rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[8px] py-[5px] text-[12px]"
                      />
                    )}
                  </label>
                ))}
                {(activeTask.artifacts_spec || []).map((spec) => (
                  <label key={spec.key} className="flex flex-col gap-[3px] text-[12px] text-[#464c5e]">
                    {`产出物：${spec.name || spec.key}${spec.required !== false ? ' *' : ''}${spec.kind === 'link' ? '（链接）' : spec.kind === 'file' ? '（文件）' : ''}`}
                    {spec.kind === 'file' ? (
                      <>
                        <input
                          type="file"
                          disabled={actionBusy || taskUploadingKey === spec.key}
                          onChange={(event) => {
                            const file = event.target.files?.[0];
                            if (file) void uploadTaskArtifact(spec.key, file);
                            event.target.value = '';
                          }}
                          className="text-[11px]"
                        />
                        {taskUploadingKey === spec.key && (
                          <span className="text-[11px] text-[#757f9c]">上传中…</span>
                        )}
                        {taskFileArtifacts[spec.key] && taskUploadingKey !== spec.key && (
                          <span className="text-[11px] text-[#3c8c3c]">
                            {`已上传：${taskFileArtifacts[spec.key].file_name}（${(taskFileArtifacts[spec.key].size / 1024).toFixed(1)} KB）`}
                          </span>
                        )}
                      </>
                    ) : (
                      <textarea
                        value={taskArtifacts[spec.key] || ''}
                        onChange={(event) => setTaskArtifacts({ ...taskArtifacts, [spec.key]: event.target.value })}
                        rows={2}
                        className="rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[8px] py-[5px] text-[12px]"
                      />
                    )}
                  </label>
                ))}
                {(activeTask.checks_spec || []).length > 0 && (
                  <div className="flex flex-col gap-[4px] text-[12px] text-[#464c5e]">
                    <span className="font-semibold text-[#18181a]">准入检查项</span>
                    {(activeTask.checks_spec || []).map((spec) => (
                      <label key={spec.key} className="flex items-center gap-[6px]">
                        <input
                          type="checkbox"
                          checked={Boolean(taskChecks[spec.key])}
                          onChange={(event) => setTaskChecks({ ...taskChecks, [spec.key]: event.target.checked })}
                        />
                        {spec.label || spec.key}
                      </label>
                    ))}
                  </div>
                )}
                <label className="flex flex-col gap-[3px] text-[12px] text-[#464c5e]">
                  处理意见 / 驳回理由
                  <textarea
                    value={taskComment}
                    onChange={(event) => setTaskComment(event.target.value)}
                    rows={2}
                    className="rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[8px] py-[5px] text-[12px]"
                  />
                </label>
                <div className="flex flex-wrap gap-[8px]">
                  {activeTask.node_type === 'approval' ? (
                    <>
                      <button
                        type="button"
                        disabled={actionBusy || Boolean(taskUploadingKey)}
                        onClick={() => void submitActiveTask('approve')}
                        className="h-[32px] rounded-[10px] bg-[#18181a] px-[14px] text-[12px] text-white disabled:opacity-40"
                      >
                        审批通过
                      </button>
                      <button
                        type="button"
                        disabled={actionBusy || Boolean(taskUploadingKey)}
                        onClick={() => void submitActiveTask('reject')}
                        className="h-[32px] rounded-[10px] border-[0.5px] border-[#f5d0d0] bg-white px-[14px] text-[12px] text-[#d20b0b] disabled:opacity-40"
                      >
                        驳回
                      </button>
                    </>
                  ) : (
                    <button
                      type="button"
                      disabled={actionBusy || Boolean(taskUploadingKey)}
                      onClick={() => void submitActiveTask('submit')}
                      className="h-[32px] rounded-[10px] bg-[#18181a] px-[14px] text-[12px] text-white disabled:opacity-40"
                    >
                      提交并流转
                    </button>
                  )}
                </div>
                {isAdmin && (
                  <div className="mt-[6px] rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] p-[10px]">
                    <div className="mb-[6px] text-[11px] font-semibold text-[#18181a]">管理员干预</div>
                    <div className="flex flex-wrap items-center gap-[6px]">
                      <input
                        value={transferUserId}
                        onChange={(event) => setTransferUserId(event.target.value)}
                        placeholder="转交目标用户 ID"
                        className="h-[28px] min-w-[160px] flex-1 rounded-[8px] border-[0.5px] border-[#e3e7f1] bg-white px-[8px] text-[11px]"
                      />
                      <button
                        type="button"
                        disabled={actionBusy}
                        onClick={() => void taskAdminAction(activeTask.id, 'transfer')}
                        className="h-[28px] rounded-[8px] border-[0.5px] border-[#e3e7f1] bg-white px-[10px] text-[11px] text-[#464c5e] disabled:opacity-40"
                      >
                        转交
                      </button>
                      <button
                        type="button"
                        disabled={actionBusy}
                        onClick={() => void taskAdminAction(activeTask.id, 'force', 'approve')}
                        className="h-[28px] rounded-[8px] border-[0.5px] border-[#e3e7f1] bg-white px-[10px] text-[11px] text-[#464c5e] disabled:opacity-40"
                      >
                        强制通过
                      </button>
                    </div>
                  </div>
                )}
              </div>
            )}
          </section>
        </div>
      )}

      {activeTab === 'notifications' && (
        <div className="mt-[16px] flex flex-col gap-[8px]">
          {notifications.length === 0 && (
            <div className="rounded-[14px] border-[0.5px] border-[#e3e7f1] bg-white px-[16px] py-[16px] text-[13px] text-[#757f9c]">
              暂无通知
            </div>
          )}
          {notifications.map((item) => (
            <div key={item.id} className={`rounded-[12px] border-[0.5px] bg-white px-[14px] py-[10px] ${item.read ? 'border-[#e3e7f1]' : 'border-[#f3d28b]'}`}>
              <div className="flex items-center gap-[8px]">
                <span className="text-[13px] font-semibold text-[#18181a]">{item.title}</span>
                <span className="rounded-[5px] bg-[#f2f3f7] px-[6px] py-[1px] text-[10px] text-[#464c5e]">{item.kind}</span>
                {!item.read && (
                  <button
                    type="button"
                    onClick={() => void markNotificationRead(item.id)}
                    className="ml-auto text-[11px] text-[#18181a] underline"
                  >
                    标记已读
                  </button>
                )}
              </div>
              <div className="mt-[4px] text-[12px] text-[#757f9c]">{item.body}</div>
              {item.created_at && <div className="mt-[2px] text-[10px] text-[#9aa0ab]">{item.created_at.slice(0, 19).replace('T', ' ')}</div>}
            </div>
          ))}
        </div>
      )}

      {activeTab === 'stats' && isAdmin && (
        <div className="mt-[16px] grid grid-cols-2 gap-[12px] lg:grid-cols-4">
          {!stats ? (
            <div className="col-span-full text-[12px] text-[#9aa0ab]">暂无统计数据</div>
          ) : (
            <>
              <div className="rounded-[14px] border-[0.5px] border-[#e3e7f1] bg-white p-[14px]">
                <div className="text-[11px] text-[#757f9c]">实例总数</div>
                <div className="mt-[4px] text-[22px] font-semibold text-[#18181a]">{stats.total_instances}</div>
              </div>
              <div className="rounded-[14px] border-[0.5px] border-[#e3e7f1] bg-white p-[14px]">
                <div className="text-[11px] text-[#757f9c]">完成率</div>
                <div className="mt-[4px] text-[22px] font-semibold text-[#18181a]">{`${Math.round((stats.completion_rate || 0) * 100)}%`}</div>
              </div>
              <div className="rounded-[14px] border-[0.5px] border-[#e3e7f1] bg-white p-[14px]">
                <div className="text-[11px] text-[#757f9c]">平均耗时（秒）</div>
                <div className="mt-[4px] text-[22px] font-semibold text-[#18181a]">{stats.avg_duration_seconds}</div>
              </div>
              <div className="rounded-[14px] border-[0.5px] border-[#e3e7f1] bg-white p-[14px]">
                <div className="text-[11px] text-[#757f9c]">SLA 达成率</div>
                <div className="mt-[4px] text-[22px] font-semibold text-[#18181a]">{`${Math.round((stats.sla_on_time_rate || 0) * 100)}%`}</div>
              </div>
              <div className="col-span-full rounded-[14px] border-[0.5px] border-[#e3e7f1] bg-white p-[14px]">
                <div className="mb-[8px] text-[12px] font-semibold text-[#18181a]">阶段平均停留时长</div>
                {Object.keys(stats.node_avg_stay_seconds || {}).length === 0 ? (
                  <div className="text-[12px] text-[#9aa0ab]">暂无阶段耗时数据</div>
                ) : (
                  <div className="grid grid-cols-1 gap-[6px] md:grid-cols-2">
                    {Object.entries(stats.node_avg_stay_seconds).map(([nodeName, value]) => (
                      <div key={nodeName} className="flex items-center justify-between rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[10px] py-[6px] text-[12px]">
                        <span className="text-[#18181a]">{nodeName}</span>
                        <span className="text-[#757f9c]">{`${value.avg_seconds} 秒 / ${value.count} 次`}</span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </>
          )}
        </div>
      )}
    </div>
  );
}
