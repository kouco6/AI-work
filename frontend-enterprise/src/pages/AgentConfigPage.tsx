import { useEffect, useMemo, useRef, useState } from 'react';

import AppHeader from '../components/AppHeader';
import { api, ApiError, streamPost, TENANT_ID } from '../api/client';
import { useApi } from '../hooks/useApi';
import { employeeDisplayNameWithCreator } from '../employee';
import { readEmployeeScope } from '../lib/agent-scope-storage';
import type { AgentProfileRead, ToolProbeResponse } from '../types';

export type AgentConfigPageProps = {
  currentUser: { display_name?: string; username: string };
  isAdmin: boolean;
  onLogout: () => void;
};

type DraftKind = 'general_skill' | 'tool' | 'sop' | 'business_process';
type DraftStatus = 'ready' | 'needs_info';

type Draft = {
  id: string;
  kind: DraftKind;
  title: string;
  summary: string;
  status: DraftStatus;
  payload: Record<string, unknown>;
  warnings: string[];
  missing_info: string[];
};

type TurnResult = {
  reply: string;
  questions: string[];
  drafts: Draft[];
  warnings: string[];
};

type ChatItem = { role: 'user' | 'assistant'; content: string };
type AttachmentItem = { name: string; content: string };
type DraftTab = 'all' | 'general_skill' | 'tool' | 'sop' | 'business_process';

type SopStep = {
  node_id: string;
  type: string;
  name: string;
  instruction: string;
  condition: string;
};

type EditState = {
  markdown: string;
  displayName: string;
  description: string;
  method: string;
  url: string;
  inputSchema: string;
  outputSchema: string;
};

type ProbeState = {
  loading?: boolean;
  result?: ToolProbeResponse;
  error?: string;
};

const ACCEPTED_FILE_TYPES = '.md,.markdown,.txt,.json,.csv,.yaml,.yml';
const MAX_ATTACHMENTS = 5;
const MAX_ATTACHMENT_CHARS = 20000;
const TOOL_METHODS = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE'];
const DRAFT_TABS: { value: DraftTab; label: string }[] = [
  { value: 'all', label: '全部' },
  { value: 'general_skill', label: '技能' },
  { value: 'tool', label: '工具' },
  { value: 'sop', label: 'SOP' },
  { value: 'business_process', label: '业务流程' },
];

const SOP_NODE_LABELS: Record<string, string> = {
  collect_info: '收集信息',
  tool_call: '调用工具',
  decision: '条件判断',
  final_response: '最终回复',
  handoff: '转人工',
  handoff_human: '转人工',
  subflow: '子流程',
};

function asText(value: unknown): string {
  return typeof value === 'string' ? value : value == null ? '' : String(value);
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {};
}

function asStringRecord(value: unknown): Record<string, string> {
  const record = asRecord(value);
  const result: Record<string, string> = {};
  Object.entries(record).forEach(([key, item]) => {
    result[key] = asText(item);
  });
  return result;
}

function asFiles(value: unknown): { path: string; content?: string; mime_type?: string }[] {
  if (!Array.isArray(value)) return [];
  return value
    .filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object')
    .map((item) => ({
      path: asText(item.path),
      content: asText(item.content),
      mime_type: asText(item.mime_type),
    }))
    .filter((item) => item.path);
}

function kindLabel(kind: DraftKind): string {
  if (kind === 'general_skill') return '技能';
  if (kind === 'tool') return '工具';
  if (kind === 'business_process') return '业务流程';
  return 'SOP';
}

function asSopSteps(value: unknown): SopStep[] {
  if (!Array.isArray(value)) return [];
  return value
    .filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object')
    .map((item) => ({
      node_id: asText(item.node_id),
      type: asText(item.type) || 'collect_info',
      name: asText(item.name),
      instruction: asText(item.instruction),
      condition: asText(item.condition),
    }));
}

function sopNodeLabel(type: string): string {
  return SOP_NODE_LABELS[type] || type || '步骤';
}

function prettyJson(value: unknown): string {
  try {
    return JSON.stringify(value ?? {}, null, 2);
  } catch {
    return '{}';
  }
}

function errorText(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

export default function AgentConfigPage({ currentUser, isAdmin, onLogout }: AgentConfigPageProps) {
  const agentsQuery = useApi<AgentProfileRead[]>(
    `/api/enterprise/agents?tenant_id=${TENANT_ID}&scope=managed&view=summary`,
  );
  const agentList = useMemo(
    () => (agentsQuery.data ?? []).filter((agent) => !agent.is_overall && agent.status !== 'archived'),
    [agentsQuery.data],
  );
  const [targetAgentId, setTargetAgentId] = useState('');
  const [messages, setMessages] = useState<ChatItem[]>([]);
  const [drafts, setDrafts] = useState<Draft[]>([]);
  const [turnWarnings, setTurnWarnings] = useState<string[]>([]);
  const [input, setInput] = useState('');
  const [attachments, setAttachments] = useState<AttachmentItem[]>([]);
  const [sending, setSending] = useState(false);
  const [statusText, setStatusText] = useState('');
  const [sendError, setSendError] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<DraftTab>('all');
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editState, setEditState] = useState<EditState | null>(null);
  const [editError, setEditError] = useState<string | null>(null);
  const [probeStates, setProbeStates] = useState<Record<string, ProbeState>>({});
  const [saving, setSaving] = useState(false);
  const [saveMessage, setSaveMessage] = useState<string | null>(null);
  const [saveErrors, setSaveErrors] = useState<string[]>([]);
  const abortRef = useRef<AbortController | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const composerRef = useRef<HTMLTextAreaElement | null>(null);

  useEffect(() => {
    if (agentList.length === 0) return;
    if (targetAgentId && agentList.some((agent) => agent.id === targetAgentId)) return;
    const stored = readEmployeeScope();
    const preferred = agentList.find((agent) => agent.id === stored) || agentList[0];
    setTargetAgentId(preferred.id);
  }, [agentList, targetAgentId]);

  useEffect(() => () => {
    abortRef.current?.abort();
  }, []);

  const targetAgent = agentList.find((agent) => agent.id === targetAgentId) || null;
  const targetAgentName = targetAgent ? employeeDisplayNameWithCreator(targetAgent) : '';
  const visibleDrafts = drafts.filter((draft) => activeTab === 'all' || draft.kind === activeTab);
  const readyCount = drafts.filter((draft) => draft.status === 'ready').length;
  const name = currentUser.display_name || currentUser.username;

  function resetConversation() {
    if (sending) return;
    setMessages([]);
    setDrafts([]);
    setTurnWarnings([]);
    setAttachments([]);
    setSendError(null);
    setSaveMessage(null);
    setSaveErrors([]);
    setEditingId(null);
    setEditState(null);
    setEditError(null);
    setProbeStates({});
  }

  function handleSelectAgent(nextAgentId: string) {
    if (nextAgentId === targetAgentId) return;
    resetConversation();
    setTargetAgentId(nextAgentId);
  }

  async function handleFiles(fileList: FileList | null) {
    if (!fileList || fileList.length === 0) return;
    const next: AttachmentItem[] = [];
    for (const file of Array.from(fileList)) {
      if (attachments.length + next.length >= MAX_ATTACHMENTS) break;
      try {
        const content = (await file.text()).slice(0, MAX_ATTACHMENT_CHARS);
        if (content.trim()) next.push({ name: file.name, content });
      } catch {
        // Unreadable files are skipped; the user can retry with a text file.
      }
    }
    if (next.length > 0) setAttachments((prev) => [...prev, ...next]);
    if (fileInputRef.current) fileInputRef.current.value = '';
  }

  async function send() {
    const text = input.trim();
    if (!text || sending || !targetAgent) return;
    const history = messages.map((item) => ({ role: item.role, content: item.content }));
    const outgoingAttachments = attachments;
    const outgoingDrafts = drafts;
    setMessages((prev) => [...prev, { role: 'user', content: text }]);
    setInput('');
    setAttachments([]);
    setSendError(null);
    setTurnWarnings([]);
    setStatusText('正在连接…');
    setSending(true);
    const controller = new AbortController();
    abortRef.current = controller;
    let gotResult = false;
    try {
      await streamPost(
        '/api/enterprise/itc/agent-config/turns/stream',
        {
          tenant_id: TENANT_ID,
          agent_id: targetAgent.id,
          message: text,
          history,
          drafts: outgoingDrafts,
          attachments: outgoingAttachments,
        },
        (event) => {
          if (event.event === 'status') {
            setStatusText(asText(event.data.text) || '正在生成配置草稿…');
          } else if (event.event === 'turn_result') {
            gotResult = true;
            const data = event.data as unknown as TurnResult;
            setDrafts(Array.isArray(data.drafts) ? data.drafts : outgoingDrafts);
            setTurnWarnings(Array.isArray(data.warnings) ? data.warnings : []);
            const questions = Array.isArray(data.questions) ? data.questions : [];
            const reply = asText(data.reply) || '已更新配置草稿。';
            const content = questions.length > 0
              ? `${reply}\n\n还需要你确认：\n${questions.map((question) => `· ${question}`).join('\n')}`
              : reply;
            setMessages((prev) => [...prev, { role: 'assistant', content }]);
          } else if (event.event === 'error') {
            setSendError(asText(event.data.message) || '生成失败，请重试');
          }
        },
        controller.signal,
      );
      if (!gotResult) setSendError('生成结束但未收到草稿结果，请重试。');
    } catch (error) {
      if (!(error instanceof DOMException && error.name === 'AbortError')) {
        setSendError(errorText(error, '生成失败，请重试'));
      }
    } finally {
      setSending(false);
      setStatusText('');
      abortRef.current = null;
    }
  }

  function removeDraft(draftId: string) {
    setDrafts((prev) => prev.filter((draft) => draft.id !== draftId));
    setProbeStates((prev) => {
      const next = { ...prev };
      delete next[draftId];
      return next;
    });
    if (editingId === draftId) {
      setEditingId(null);
      setEditState(null);
      setEditError(null);
    }
  }

  function startEdit(draft: Draft) {
    const payload = draft.payload;
    setEditingId(draft.id);
    setEditError(null);
    setEditState({
      markdown: asText(payload.markdown),
      displayName: asText(payload.display_name),
      description: asText(payload.description),
      method: asText(payload.method) || 'POST',
      url: asText(payload.url),
      inputSchema: prettyJson(payload.input_schema),
      outputSchema: prettyJson(payload.output_schema),
    });
  }

  function cancelEdit() {
    setEditingId(null);
    setEditState(null);
    setEditError(null);
  }

  function saveEdit(draft: Draft) {
    if (!editState) return;
    if (draft.kind === 'general_skill') {
      const markdown = editState.markdown;
      setDrafts((prev) => prev.map((item) => {
        if (item.id !== draft.id) return item;
        const files = asFiles(item.payload.files).map((file) => (
          file.path.toLowerCase() === 'skill.md' ? { ...file, content: markdown } : file
        ));
        return {
          ...item,
          payload: { ...item.payload, markdown, files },
        };
      }));
      cancelEdit();
      return;
    }
    try {
      const inputSchema = editState.inputSchema.trim() ? JSON.parse(editState.inputSchema) : {};
      const outputSchema = editState.outputSchema.trim() ? JSON.parse(editState.outputSchema) : {};
      const validSchema = (value: unknown) => Boolean(value) && typeof value === 'object' && !Array.isArray(value);
      if (!validSchema(inputSchema) || !validSchema(outputSchema)) {
        throw new Error('invalid schema');
      }
      setDrafts((prev) => prev.map((item) => (
        item.id === draft.id
          ? {
            ...item,
            payload: {
              ...item.payload,
              display_name: editState.displayName.trim(),
              description: editState.description.trim(),
              method: editState.method,
              url: editState.url.trim(),
              input_schema: inputSchema as Record<string, unknown>,
              output_schema: outputSchema as Record<string, unknown>,
            },
          }
          : item
      )));
      cancelEdit();
    } catch {
      setEditError('JSON 格式不正确，请检查 Schema');
    }
  }

  async function probeDraft(draft: Draft) {
    const payload = draft.payload;
    const url = asText(payload.url);
    if (!url) return;
    setProbeStates((prev) => ({ ...prev, [draft.id]: { loading: true } }));
    try {
      const result = await api.post<ToolProbeResponse>('/api/enterprise/tools/probe', {
        tenant_id: TENANT_ID,
        name: asText(payload.name) || 'agent_config_probe',
        display_name: asText(payload.display_name),
        description: asText(payload.description),
        bucket: asText(payload.bucket) || '未分桶',
        tool_type: asText(payload.tool_type) || 'http',
        method: asText(payload.method) || 'POST',
        url,
        headers: asStringRecord(payload.headers),
        auth: asRecord(payload.auth),
        mcp_config: asRecord(payload.mcp_config),
        input_schema: asRecord(payload.input_schema),
        output_schema: asRecord(payload.output_schema),
        sample_arguments: {},
      });
      setProbeStates((prev) => ({ ...prev, [draft.id]: { loading: false, result } }));
    } catch (error) {
      setProbeStates((prev) => ({
        ...prev,
        [draft.id]: { loading: false, error: errorText(error, '探测失败') },
      }));
    }
  }

  function applyInferredSchema(draftId: string, schema: Record<string, unknown>) {
    setDrafts((prev) => prev.map((item) => (
      item.id === draftId
        ? { ...item, payload: { ...item.payload, output_schema: schema } }
        : item
    )));
  }

  async function saveDrafts() {
    if (!targetAgent || saving) return;
    const readyDrafts = drafts.filter((draft) => draft.status === 'ready');
    if (readyDrafts.length === 0) return;
    setSaving(true);
    setSaveMessage(null);
    setSaveErrors([]);
    const savedIds: string[] = [];
    const errors: string[] = [];
    for (const draft of readyDrafts) {
      try {
        const payload = draft.payload;
        if (draft.kind === 'general_skill') {
          const markdown = asText(payload.markdown);
          const files = asFiles(payload.files);
          await api.post('/api/enterprise/general-skills/import', {
            tenant_id: TENANT_ID,
            agent_id: targetAgent.id,
            name: asText(payload.name),
            slug: asText(payload.slug),
            description: asText(payload.description),
            homepage: asText(payload.homepage),
            markdown,
            files: files.length > 0 ? files : [{ path: 'SKILL.md', content: markdown }],
            directories: Array.isArray(payload.directories) ? payload.directories : [],
            status: 'published',
            capability_scope: 'general',
          });
        } else if (draft.kind === 'tool') {
          await api.post(
            `/api/enterprise/tools?tenant_id=${TENANT_ID}&agent_id=${encodeURIComponent(targetAgent.id)}`,
            { tenant_id: TENANT_ID, ...payload },
          );
        } else if (draft.kind === 'business_process') {
          const created = await api.post<{ id: string }>(
            `/api/enterprise/itc/business-processes/definitions?tenant_id=${TENANT_ID}`,
            { definition: payload, changelog: 'AI 配置生成' },
          );
          await api.post(
            `/api/enterprise/itc/business-processes/definitions/${created.id}/publish?tenant_id=${TENANT_ID}`,
            {},
          );
        } else {
          const skillId = asText(payload.skill_id);
          if (!skillId) {
            errors.push(`${draft.title || draft.id}：SOP 草稿缺少 skill_id，无法保存。`);
            continue;
          }
          const skillsUrl = `/api/enterprise/skills?tenant_id=${TENANT_ID}&agent_id=${encodeURIComponent(targetAgent.id)}`;
          try {
            await api.post(skillsUrl, { tenant_id: TENANT_ID, content: payload, status: 'published' });
          } catch (error) {
            if (!(error instanceof ApiError) || error.status !== 409) throw error;
            const retryContent = { ...payload, skill_id: `${skillId}_${Date.now().toString(36)}` };
            await api.post(skillsUrl, { tenant_id: TENANT_ID, content: retryContent, status: 'published' });
          }
        }
        savedIds.push(draft.id);
      } catch (error) {
        errors.push(`${draft.title || draft.id}：${errorText(error, '保存失败')}`);
      }
    }
    if (savedIds.length > 0) {
      setDrafts((prev) => prev.filter((draft) => !savedIds.includes(draft.id)));
      const hasProcess = readyDrafts.some((draft) => draft.kind === 'business_process');
      const text = hasProcess
        ? `已保存并发布 ${savedIds.length} 项配置（业务流程保存到租户流程库，其余保存到「${targetAgentName}」私有范围）。`
        : `已保存 ${savedIds.length} 项到「${targetAgentName}」的私有范围，已立即生效。`;
      setSaveMessage(text);
      setMessages((prev) => [...prev, { role: 'assistant', content: text }]);
    }
    if (errors.length > 0) setSaveErrors(errors);
    setSaving(false);
  }

  return (
    <div className="min-h-full box-border px-[48px] pt-[32px] pb-[43px] max-[900px]:px-[16px]">
      <AppHeader
        title="AI配置"
        description="用自然语言描述需求，生成技能、工具、SOP 流程配置草稿；确认后一键保存并立即生效"
        userName={name}
        onLogout={onLogout}
      />

      <div className="mt-[16px] flex flex-wrap items-center gap-[12px]">
        <label className="flex items-center gap-[8px] text-[13px] text-[#464c5e]">
          <span className="font-semibold text-[#18181a]">目标数字员工</span>
          <select
            aria-label="目标数字员工"
            value={targetAgentId}
            disabled={sending || saving || agentList.length === 0}
            onChange={(event) => handleSelectAgent(event.target.value)}
            className="h-[34px] min-w-[200px] rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-white px-[10px] text-[13px] text-[#18181a]"
          >
            {agentList.length === 0 && <option value="">暂无可用数字员工</option>}
            {agentList.map((agent) => (
              <option key={agent.id} value={agent.id}>
                {employeeDisplayNameWithCreator(agent)}
              </option>
            ))}
          </select>
        </label>
        <span className="text-[12px] text-[#757f9c]">
          草稿默认保存到该员工的私有范围；要共享请在技能页 / 工具页发布到广场
        </span>
        {isAdmin && (
          <span className="ml-auto text-[12px] text-[#9aa0ab]">
            已加载 {agentList.length} 位数字员工
          </span>
        )}
      </div>

      {agentsQuery.error && (
        <div className="mt-[12px] rounded-[14px] border-[0.5px] border-[#f5d0d0] bg-[#fce7e7] px-[16px] py-[12px] text-[13px] text-[#d20b0b]">
          加载数字员工失败，
          <button type="button" className="underline" onClick={() => void agentsQuery.refetch()}>
            点击重试
          </button>
        </div>
      )}

      {!agentsQuery.loading && !agentsQuery.error && agentList.length === 0 && (
        <div className="mt-[12px] rounded-[14px] border-[0.5px] border-[#f3d28b] bg-[#fff8e8] px-[16px] py-[12px] text-[13px] text-[#6f4500]">
          还没有可用的数字员工。请先到「我的数字员工」创建一位员工，再回来配置技能、工具或 SOP。
        </div>
      )}

      <div className="mt-[16px] grid grid-cols-1 items-start gap-[16px] lg:grid-cols-2">
        <section className="flex min-h-[600px] flex-col rounded-[16px] border-[0.5px] border-[#e3e7f1] bg-white">
          <div className="flex items-center justify-between border-b border-[#eef0f5] px-[16px] py-[12px]">
            <span className="text-[14px] font-semibold text-[#18181a]">对话</span>
            <button
              type="button"
              onClick={resetConversation}
              disabled={sending}
              className="text-[12px] text-[#757f9c] hover:text-[#18181a] disabled:opacity-50"
            >
              新建对话
            </button>
          </div>

          <div className="flex min-h-[360px] flex-1 flex-col gap-[10px] overflow-y-auto px-[16px] py-[14px] lg:max-h-[56vh]">
            {messages.length === 0 && (
              <div className="rounded-[12px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[14px] py-[12px] text-[12px] leading-[20px] text-[#757f9c]">
                直接把需求说出来即可，例如：
                <br />· 帮我做一个「查订单」技能：按订单号查询状态并回复客户
                <br />· 帮我配置一个查询订单的 GET 接口 https://api.example.com/orders，入参是 order_id
                <br />· 帮我做一个售后退款 SOP：先核对订单号，再按订单状态给出处理方案
                <br />· 把右侧工具草稿的入参再加一个 status 字段
                <br />也可以点「上传文档」贴入接口文档或流程说明，我会提炼成草稿。
              </div>
            )}
            {messages.map((item, index) => (
              <div
                key={`${item.role}-${index}`}
                className={`max-w-[92%] whitespace-pre-wrap rounded-[12px] px-[12px] py-[9px] text-[13px] leading-[20px] ${
                  item.role === 'user'
                    ? 'self-end bg-[#18181a] text-white'
                    : 'self-start border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] text-[#18181a]'
                }`}
              >
                {item.content}
              </div>
            ))}
            {sending && (
              <div className="self-start rounded-[12px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[12px] py-[9px] text-[12px] text-[#757f9c]">
                {statusText || '正在生成配置草稿…'}
              </div>
            )}
          </div>

          <div className="border-t border-[#eef0f5] p-[12px]">
            {attachments.length > 0 && (
              <div className="mb-[8px] flex flex-wrap gap-[6px]">
                {attachments.map((attachment, index) => (
                  <span
                    key={`${attachment.name}-${index}`}
                    className="flex items-center gap-[6px] rounded-full border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[10px] py-[3px] text-[11px] text-[#464c5e]"
                  >
                    {attachment.name}
                    <button
                      type="button"
                      aria-label="移除附件"
                      onClick={() => setAttachments((prev) => prev.filter((_, itemIndex) => itemIndex !== index))}
                      className="text-[#9aa0ab] hover:text-[#d20b0b]"
                    >
                      ×
                    </button>
                  </span>
                ))}
              </div>
            )}
            {sendError && (
              <div className="mb-[8px] rounded-[10px] border-[0.5px] border-[#f5d0d0] bg-[#fce7e7] px-[10px] py-[6px] text-[12px] text-[#d20b0b]">
                {sendError}
              </div>
            )}
            <textarea
              ref={composerRef}
              value={input}
              disabled={sending || !targetAgent}
              onChange={(event) => setInput(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter' && !event.shiftKey) {
                  event.preventDefault();
                  void send();
                }
              }}
              rows={3}
              placeholder="继续描述修改或新需求，Enter 发送，Shift+Enter 换行"
              className="w-full resize-none rounded-[12px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[12px] py-[10px] text-[13px] text-[#18181a] outline-none focus:border-[#18181a]"
            />
            <div className="mt-[8px] flex flex-wrap items-center gap-[8px]">
              <input
                ref={fileInputRef}
                type="file"
                multiple
                accept={ACCEPTED_FILE_TYPES}
                className="hidden"
                onChange={(event) => void handleFiles(event.target.files)}
              />
              <button
                type="button"
                onClick={() => fileInputRef.current?.click()}
                disabled={sending || !targetAgent}
                className="h-[32px] rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-white px-[12px] text-[12px] text-[#464c5e] hover:bg-[#f6f6f6] disabled:opacity-50"
              >
                上传文档
              </button>
              <span className="text-[11px] text-[#9aa0ab]">
                支持 md / txt / json / yaml / csv，最多 5 个，作为参考资料
              </span>
              <button
                type="button"
                onClick={() => void send()}
                disabled={sending || !input.trim() || !targetAgent}
                className="ml-auto h-[32px] rounded-[10px] bg-[#18181a] px-[16px] text-[12px] text-white disabled:opacity-40"
              >
                {sending ? '生成中…' : '发送'}
              </button>
            </div>
          </div>
        </section>

        <section className="flex min-h-[600px] flex-col rounded-[16px] border-[0.5px] border-[#e3e7f1] bg-white">
          <div className="flex items-center justify-between border-b border-[#eef0f5] px-[16px] py-[12px]">
            <span className="text-[14px] font-semibold text-[#18181a]">{`配置草稿（${drafts.length}）`}</span>
            <div className="flex gap-[4px]">
              {DRAFT_TABS.map((tab) => (
                <button
                  key={tab.value}
                  type="button"
                  onClick={() => setActiveTab(tab.value)}
                  className={`rounded-[8px] px-[10px] py-[4px] text-[12px] ${
                    activeTab === tab.value
                      ? 'bg-[#18181a] text-white'
                      : 'text-[#757f9c] hover:bg-[#f2f3f7]'
                  }`}
                >
                  {`${tab.label}（${tab.value === 'all' ? drafts.length : drafts.filter((draft) => draft.kind === tab.value).length}）`}
                </button>
              ))}
            </div>
          </div>

          <div className="flex min-h-[360px] flex-1 flex-col gap-[12px] overflow-y-auto px-[16px] py-[14px] lg:max-h-[56vh]">
            {turnWarnings.length > 0 && (
              <div className="rounded-[10px] border-[0.5px] border-[#f3d28b] bg-[#fff8e8] px-[10px] py-[8px] text-[12px] text-[#6f4500]">
                {turnWarnings.map((warning) => (
                  <div key={warning}>· {warning}</div>
                ))}
              </div>
            )}
            {visibleDrafts.length === 0 && (
              <div className="rounded-[12px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[14px] py-[16px] text-center text-[12px] leading-[20px] text-[#757f9c]">
                还没有草稿。在左侧描述你想让数字员工学会的技能、要调用的接口或要执行的 SOP 流程，草稿会显示在这里；确认无误后点击「确认保存」。
              </div>
            )}
            {visibleDrafts.map((draft) => {
              const payload = draft.payload;
              const isEditing = editingId === draft.id;
              const probe = probeStates[draft.id];
              const files = asFiles(payload.files);
              const isSkill = draft.kind === 'general_skill';
              const isSop = draft.kind === 'sop';
              const isProcess = draft.kind === 'business_process';
              const sopSteps = isSop ? asSopSteps(payload.nodes) : [];
              const processNodes = isProcess && Array.isArray(payload.nodes) ? payload.nodes as Record<string, unknown>[] : [];
              const inferred = probe?.result?.inferred_output_schema || {};
              const hasInferred = Object.keys(inferred).length > 0;
              return (
                <article
                  key={draft.id}
                  className="rounded-[14px] border-[0.5px] border-[#e3e7f1] bg-white p-[14px]"
                >
                  <div className="flex flex-wrap items-center gap-[8px]">
                    <span className="rounded-[6px] bg-[#f2f3f7] px-[8px] py-[2px] text-[11px] text-[#464c5e]">
                      {kindLabel(draft.kind)}
                    </span>
                    <span className="truncate text-[14px] font-semibold text-[#18181a]">
                      {draft.title || draft.id}
                    </span>
                    <span
                      className={`ml-auto rounded-full px-[8px] py-[2px] text-[11px] ${
                        draft.status === 'ready'
                          ? 'bg-[#e8f7ee] text-[#1f8a4c]'
                          : 'bg-[#fff3e0] text-[#a25a00]'
                      }`}
                    >
                      {draft.status === 'ready' ? '可保存' : '缺少信息'}
                    </span>
                  </div>
                  {draft.summary && (
                    <p className="mt-[6px] text-[12px] leading-[18px] text-[#757f9c]">{draft.summary}</p>
                  )}
                  {draft.missing_info.length > 0 && (
                    <div className="mt-[8px] rounded-[10px] border-[0.5px] border-[#f3d28b] bg-[#fff8e8] px-[10px] py-[7px] text-[12px] text-[#6f4500]">
                      还需要补充：
                      {draft.missing_info.map((item) => (
                        <div key={item}>· {item}</div>
                      ))}
                    </div>
                  )}
                  {draft.warnings.length > 0 && (
                    <div className="mt-[8px] rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[10px] py-[7px] text-[12px] text-[#464c5e]">
                      {draft.warnings.map((warning) => (
                        <div key={warning}>· {warning}</div>
                      ))}
                    </div>
                  )}

                  {isEditing && editState ? (
                    <div className="mt-[10px] flex flex-col gap-[8px]">
                      {isSkill ? (
                        <label className="flex flex-col gap-[4px] text-[12px] text-[#464c5e]">
                          SKILL.md 正文
                          <textarea
                            value={editState.markdown}
                            onChange={(event) => setEditState({ ...editState, markdown: event.target.value })}
                            rows={10}
                            className="w-full rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[10px] py-[8px] font-mono text-[12px] text-[#18181a]"
                          />
                        </label>
                      ) : (
                        <>
                          <div className="grid grid-cols-2 gap-[8px]">
                            <label className="flex flex-col gap-[4px] text-[12px] text-[#464c5e]">
                              显示名称
                              <input
                                value={editState.displayName}
                                onChange={(event) => setEditState({ ...editState, displayName: event.target.value })}
                                className="rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[10px] py-[6px] text-[12px] text-[#18181a]"
                              />
                            </label>
                            <label className="flex flex-col gap-[4px] text-[12px] text-[#464c5e]">
                              HTTP 方法
                              <select
                                value={editState.method}
                                onChange={(event) => setEditState({ ...editState, method: event.target.value })}
                                className="rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[10px] py-[6px] text-[12px] text-[#18181a]"
                              >
                                {TOOL_METHODS.map((method) => (
                                  <option key={method} value={method}>{method}</option>
                                ))}
                              </select>
                            </label>
                          </div>
                          <label className="flex flex-col gap-[4px] text-[12px] text-[#464c5e]">
                            接口地址（URL）
                            <input
                              value={editState.url}
                              onChange={(event) => setEditState({ ...editState, url: event.target.value })}
                              className="rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[10px] py-[6px] text-[12px] text-[#18181a]"
                            />
                          </label>
                          <label className="flex flex-col gap-[4px] text-[12px] text-[#464c5e]">
                            工具描述
                            <textarea
                              value={editState.description}
                              onChange={(event) => setEditState({ ...editState, description: event.target.value })}
                              rows={2}
                              className="w-full rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[10px] py-[6px] text-[12px] text-[#18181a]"
                            />
                          </label>
                          <div className="grid grid-cols-1 gap-[8px] md:grid-cols-2">
                            <label className="flex flex-col gap-[4px] text-[12px] text-[#464c5e]">
                              入参 Schema（JSON）
                              <textarea
                                value={editState.inputSchema}
                                onChange={(event) => setEditState({ ...editState, inputSchema: event.target.value })}
                                rows={6}
                                className="w-full rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[10px] py-[6px] font-mono text-[11px] text-[#18181a]"
                              />
                            </label>
                            <label className="flex flex-col gap-[4px] text-[12px] text-[#464c5e]">
                              出参 Schema（JSON）
                              <textarea
                                value={editState.outputSchema}
                                onChange={(event) => setEditState({ ...editState, outputSchema: event.target.value })}
                                rows={6}
                                className="w-full rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[10px] py-[6px] font-mono text-[11px] text-[#18181a]"
                              />
                            </label>
                          </div>
                        </>
                      )}
                      {editError && <div className="text-[12px] text-[#d20b0b]">{editError}</div>}
                      <div className="flex gap-[8px]">
                        <button
                          type="button"
                          onClick={() => saveEdit(draft)}
                          className="h-[30px] rounded-[10px] bg-[#18181a] px-[12px] text-[12px] text-white"
                        >
                          保存修改
                        </button>
                        <button
                          type="button"
                          onClick={cancelEdit}
                          className="h-[30px] rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-white px-[12px] text-[12px] text-[#464c5e]"
                        >
                          取消
                        </button>
                      </div>
                    </div>
                  ) : isSkill ? (
                    <div className="mt-[10px] flex flex-col gap-[8px]">
                      <div className="grid grid-cols-2 gap-[6px] text-[12px]">
                        <div className="text-[#757f9c]">名称：{asText(payload.name)}</div>
                        <div className="text-[#757f9c]">标识：{asText(payload.slug)}</div>
                        <div className="col-span-2 text-[#757f9c]">描述：{asText(payload.description) || '—'}</div>
                      </div>
                      <pre className="max-h-[220px] overflow-auto whitespace-pre-wrap rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] p-[10px] font-mono text-[11px] leading-[17px] text-[#18181a]">
                        {asText(payload.markdown)}
                      </pre>
                      {files.length > 0 && (
                        <div className="text-[11px] text-[#757f9c]">
                          辅助文件：{files.map((file) => file.path).join('、')}
                        </div>
                      )}
                    </div>
                  ) : isProcess ? (
                    <div className="mt-[10px] flex flex-col gap-[8px]">
                      <div className="grid grid-cols-2 gap-[6px] text-[12px]">
                        <div className="text-[#757f9c]">名称：{asText(payload.name) || '—'}</div>
                        <div className="truncate text-[#757f9c]">标识：{asText(payload.process_id) || '—'}</div>
                        <div className="col-span-2 text-[#757f9c]">
                          描述：{asText(payload.description) || '—'}
                        </div>
                        <div className="text-[#757f9c]">阶段数：{processNodes.length}</div>
                        <div className="text-[#757f9c]">
                          连线数：{Array.isArray(payload.edges) ? payload.edges.length : 0}
                        </div>
                      </div>
                      {processNodes.length > 0 ? (
                        <ol className="flex flex-col gap-[6px]">
                          {processNodes.map((node, index) => (
                            <li
                              key={`${asText(node.node_id)}-${index}`}
                              className="rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[10px] py-[8px] text-[12px]"
                            >
                              <div className="flex flex-wrap items-center gap-[6px]">
                                <span className="font-semibold text-[#18181a]">
                                  {`${index + 1}. ${asText(node.name) || asText(node.node_id) || '未命名阶段'}`}
                                </span>
                                <span className="rounded-[5px] bg-[#f2f3f7] px-[6px] py-[1px] text-[10px] text-[#464c5e]">
                                  {asText(node.type) || 'human'}
                                </span>
                                {asRecord(node.assignee).ref ? (
                                  <span className="text-[11px] text-[#757f9c]">
                                    {`${asText(asRecord(node.assignee).type) || 'role'}:${asText(asRecord(node.assignee).ref)}`}
                                  </span>
                                ) : null}
                              </div>
                              {asText(node.instruction) && (
                                <div className="mt-[4px] leading-[18px] text-[#757f9c]">{asText(node.instruction)}</div>
                              )}
                            </li>
                          ))}
                        </ol>
                      ) : (
                        <div className="rounded-[10px] border-[0.5px] border-[#f3d28b] bg-[#fff8e8] px-[10px] py-[8px] text-[12px] text-[#6f4500]">
                          业务流程草稿尚未包含可展示的阶段。
                        </div>
                      )}
                      <div className="text-[11px] text-[#9aa0ab]">
                        保存后发布到租户流程库，可到「业务流程」页用画布继续精调并查看实例
                      </div>
                    </div>
                  ) : isSop ? (
                    <div className="mt-[10px] flex flex-col gap-[8px]">
                      <div className="grid grid-cols-2 gap-[6px] text-[12px]">
                        <div className="text-[#757f9c]">名称：{asText(payload.name) || '—'}</div>
                        <div className="truncate text-[#757f9c]">标识：{asText(payload.skill_id) || '—'}</div>
                        <div className="col-span-2 text-[#757f9c]">
                          描述：{asText(payload.description) || '—'}
                        </div>
                      </div>
                      {sopSteps.length > 0 ? (
                        <ol className="flex flex-col gap-[6px]">
                          {sopSteps.map((step, index) => (
                            <li
                              key={`${step.node_id}-${index}`}
                              className="rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[10px] py-[8px] text-[12px]"
                            >
                              <div className="flex flex-wrap items-center gap-[6px]">
                                <span className="font-semibold text-[#18181a]">
                                  {`${index + 1}. ${step.name || step.node_id || '未命名步骤'}`}
                                </span>
                                <span className="rounded-[5px] bg-[#f2f3f7] px-[6px] py-[1px] text-[10px] text-[#464c5e]">
                                  {sopNodeLabel(step.type)}
                                </span>
                              </div>
                              {step.instruction && (
                                <div className="mt-[4px] leading-[18px] text-[#757f9c]">{step.instruction}</div>
                              )}
                              {step.condition && (
                                <div className="mt-[4px] text-[11px] text-[#a25a00]">{`条件：${step.condition}`}</div>
                              )}
                            </li>
                          ))}
                        </ol>
                      ) : (
                        <div className="rounded-[10px] border-[0.5px] border-[#f3d28b] bg-[#fff8e8] px-[10px] py-[8px] text-[12px] text-[#6f4500]">
                          SOP 草稿尚未包含可展示的步骤。
                        </div>
                      )}
                      <div className="text-[11px] text-[#9aa0ab]">
                        用左侧对话继续修改，例如：把第 2 步改成先核对订单号
                      </div>
                    </div>
                  ) : (
                    <div className="mt-[10px] flex flex-col gap-[8px]">
                      <div className="grid grid-cols-2 gap-[6px] text-[12px]">
                        <div className="text-[#757f9c]">名称：{asText(payload.name)}</div>
                        <div className="text-[#757f9c]">显示名：{asText(payload.display_name) || '—'}</div>
                        <div className="text-[#757f9c]">
                          请求：{asText(payload.tool_type) || 'http'} · {asText(payload.method) || 'POST'}
                        </div>
                        <div className="truncate text-[#757f9c]" title={asText(payload.url)}>
                          URL：{asText(payload.url) || '待补充'}
                        </div>
                        <div className="col-span-2 text-[#757f9c]">
                          描述：{asText(payload.description) || '—'}
                        </div>
                      </div>
                      {Object.keys(asRecord(payload.headers)).length > 0 && (
                        <div className="text-[11px] text-[#757f9c]">
                          Headers：{Object.entries(asRecord(payload.headers)).map(([key, value]) => `${key}: ${asText(value)}`).join('；')}
                        </div>
                      )}
                      {Object.keys(asRecord(payload.auth)).length > 0 && (
                        <div className="text-[11px] text-[#757f9c]">
                          Auth（占位，保存后到工具页填写真实密钥）：{prettyJson(payload.auth).replace(/\s+/g, ' ')}
                        </div>
                      )}
                      <div className="grid grid-cols-1 gap-[8px] md:grid-cols-2">
                        <div>
                          <div className="mb-[2px] text-[11px] font-semibold text-[#464c5e]">入参 Schema</div>
                          <pre className="max-h-[160px] overflow-auto rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] p-[8px] font-mono text-[11px] leading-[16px] text-[#18181a]">
                            {prettyJson(payload.input_schema)}
                          </pre>
                        </div>
                        <div>
                          <div className="mb-[2px] text-[11px] font-semibold text-[#464c5e]">出参 Schema</div>
                          <pre className="max-h-[160px] overflow-auto rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] p-[8px] font-mono text-[11px] leading-[16px] text-[#18181a]">
                            {prettyJson(payload.output_schema)}
                          </pre>
                        </div>
                      </div>
                      {asText(payload.url) && (
                        <div className="flex flex-wrap items-center gap-[8px]">
                          <button
                            type="button"
                            disabled={probe?.loading}
                            onClick={() => void probeDraft(draft)}
                            className="h-[30px] rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-white px-[12px] text-[12px] text-[#464c5e] hover:bg-[#f6f6f6] disabled:opacity-50"
                          >
                            {probe?.loading ? '正在探测接口…' : '探测接口（手动触发，会发起真实请求）'}
                          </button>
                          {hasInferred && (
                            <button
                              type="button"
                              onClick={() => applyInferredSchema(draft.id, inferred)}
                              className="h-[30px] rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-white px-[12px] text-[12px] text-[#464c5e] hover:bg-[#f6f6f6]"
                            >
                              回填为出参 Schema
                            </button>
                          )}
                        </div>
                      )}
                      {probe?.error && (
                        <div className="rounded-[10px] border-[0.5px] border-[#f5d0d0] bg-[#fce7e7] px-[10px] py-[6px] text-[12px] text-[#d20b0b]">
                          探测失败：{probe.error}
                        </div>
                      )}
                      {probe?.result && (
                        <div className="rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-[#fafbfc] px-[10px] py-[8px] text-[12px] text-[#464c5e]">
                          <div>
                            探测结果：{probe.result.success ? '成功' : '失败'}
                            {probe.result.status_code ? ` · HTTP ${probe.result.status_code}` : ''}
                          </div>
                          {probe.result.error && (
                            <div className="mt-[4px] text-[#d20b0b]">
                              {probe.result.error.code}：{probe.result.error.message}
                            </div>
                          )}
                          {probe.result.data_preview !== undefined && (
                            <pre className="mt-[6px] max-h-[150px] overflow-auto whitespace-pre-wrap rounded-[8px] border-[0.5px] border-[#e3e7f1] bg-white p-[8px] font-mono text-[11px] leading-[16px] text-[#18181a]">
                              {prettyJson(probe.result.data_preview)}
                            </pre>
                          )}
                        </div>
                      )}
                    </div>
                  )}

                  <div className="mt-[10px] flex flex-wrap items-center gap-[8px]">
                    {!isEditing && draft.kind !== 'sop' && draft.kind !== 'business_process' && (
                      <button
                        type="button"
                        onClick={() => startEdit(draft)}
                        className="h-[30px] rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-white px-[12px] text-[12px] text-[#464c5e] hover:bg-[#f6f6f6]"
                      >
                        编辑
                      </button>
                    )}
                    <button
                      type="button"
                      onClick={() => removeDraft(draft.id)}
                      className="h-[30px] rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-white px-[12px] text-[12px] text-[#757f9c] hover:bg-[#f6f6f6] hover:text-[#d20b0b]"
                    >
                      移除草稿
                    </button>
                    <span className="ml-auto font-mono text-[11px] text-[#9aa0ab]">{draft.id}</span>
                  </div>
                </article>
              );
            })}
          </div>

          <div className="border-t border-[#eef0f5] px-[16px] py-[12px]">
            {saveMessage && (
              <div className="mb-[8px] rounded-[10px] border-[0.5px] border-[#bfe6cf] bg-[#e8f7ee] px-[10px] py-[6px] text-[12px] text-[#1f8a4c]">
                {saveMessage}
              </div>
            )}
            {saveErrors.length > 0 && (
              <div className="mb-[8px] rounded-[10px] border-[0.5px] border-[#f5d0d0] bg-[#fce7e7] px-[10px] py-[6px] text-[12px] text-[#d20b0b]">
                {saveErrors.map((item) => (
                  <div key={item}>{item}</div>
                ))}
              </div>
            )}
            <div className="flex flex-wrap items-center justify-between gap-[10px]">
              <div className="text-[12px] text-[#757f9c]">
                {targetAgent ? `保存到：${targetAgentName} · 员工私有范围` : '未选择目标数字员工'}
              </div>
              <div className="flex gap-[8px]">
                <button
                  type="button"
                  onClick={() => composerRef.current?.focus()}
                  disabled={sending || !targetAgent}
                  className="h-[34px] rounded-[10px] border-[0.5px] border-[#e3e7f1] bg-white px-[14px] text-[12px] text-[#464c5e] hover:bg-[#f6f6f6] disabled:opacity-50"
                >
                  继续对话修改
                </button>
                <button
                  type="button"
                  onClick={() => void saveDrafts()}
                  disabled={saving || !targetAgent || readyCount === 0}
                  className="h-[34px] rounded-[10px] bg-[#18181a] px-[16px] text-[12px] text-white disabled:opacity-40"
                >
                  {saving ? '保存中…' : `确认保存（${readyCount} 项，保存即生效）`}
                </button>
              </div>
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
