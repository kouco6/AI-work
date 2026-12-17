// @vitest-environment jsdom

import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { I18nProvider } from '../i18n';
import AgentConfigPage from './AgentConfigPage';

const { streamPostMock } = vi.hoisted(() => ({ streamPostMock: vi.fn() }));

vi.mock('../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api/client')>();
  return { ...actual, streamPost: streamPostMock };
});

const AGENTS = [
  {
    id: 'agent_sales',
    tenant_id: 'tenant_demo',
    name: '销售助理',
    is_overall: false,
    status: 'active',
    metadata: {},
    resources: [],
    created_at: '2026-12-16T00:00:00Z',
    updated_at: '2026-12-16T00:00:00Z',
  },
];

const SKILL_DRAFT = {
  id: 'general_skill:order-lookup',
  kind: 'general_skill',
  title: '查订单技能',
  summary: '按订单号查状态',
  status: 'ready',
  payload: {
    name: '查订单技能',
    slug: 'order-lookup',
    description: '按订单号查状态',
    markdown: '# 查订单\n\n1. 核对订单号',
    files: [{ path: 'SKILL.md', content: '# 查订单\n\n1. 核对订单号' }],
    directories: [],
  },
  warnings: [],
  missing_info: [],
};

const TOOL_DRAFT = {
  id: 'tool:query_order_status',
  kind: 'tool',
  title: '查询订单工具',
  summary: '按订单号查询',
  status: 'ready',
  payload: {
    name: 'query_order_status',
    display_name: '查询订单',
    description: '按订单号查询',
    bucket: '未分桶',
    tool_type: 'http',
    method: 'GET',
    url: 'https://api.example.com/orders',
    headers: { Authorization: '<占位：保存后在工具页填写>' },
    auth: {},
    mcp_config: {},
    input_schema: { type: 'object', properties: {} },
    output_schema: { type: 'object' },
    allowed_skills: [],
    capability_scope: 'general',
    enabled: true,
  },
  warnings: [],
  missing_info: [],
};

const SOP_DRAFT = {
  id: 'sop:refund-process',
  kind: 'sop',
  title: '售后退款处理',
  summary: '核对订单号后给出退款处理建议',
  status: 'ready',
  payload: {
    skill_id: 'refund_process',
    name: '售后退款处理',
    version: '1.0.0',
    business_domain: '售后',
    description: '核对订单号后给出退款处理建议',
    capability_scope: 'general',
    nodes: [
      {
        node_id: 'collect_order',
        type: 'collect_info',
        name: '收集订单号',
        instruction: '向用户确认订单号',
      },
      {
        node_id: 'reply_result',
        type: 'final_response',
        name: '回复结果',
        instruction: '告知用户退款处理结果',
      },
    ],
    edges: [{ source_node_id: 'collect_order', next_node_id: 'reply_result' }],
    start_node_id: 'collect_order',
    terminal_node_ids: ['reply_result'],
  },
  warnings: [],
  missing_info: [],
};

function jsonResponse(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? 'OK' : 'Error',
    text: async () => JSON.stringify(body),
  } as Response;
}

function stubFetch() {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = (init?.method || 'GET').toUpperCase();
    if (url.includes('/api/enterprise/agents') && method === 'GET') {
      return jsonResponse(AGENTS);
    }
    if (url.includes('/api/enterprise/general-skills/import') && method === 'POST') {
      return jsonResponse({ id: 'genskill_1', slug: 'order-lookup', name: '查订单技能' });
    }
    if (url.includes('/api/enterprise/tools') && method === 'POST') {
      return jsonResponse({ id: 'tool_1', name: 'query_order_status' });
    }
    if (url.includes('/api/enterprise/skills?') && method === 'POST') {
      return jsonResponse({ id: 'skill_row_1', skill_id: 'refund_process' });
    }
    return jsonResponse({ detail: 'not found' }, 404);
  });
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

function renderPage() {
  render(
    <I18nProvider>
      <AgentConfigPage
        currentUser={{ display_name: '龙斌', username: 'longbin' }}
        isAdmin
        onLogout={() => undefined}
      />
    </I18nProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  streamPostMock.mockReset();
  window.localStorage.clear();
});

describe('AgentConfigPage', () => {
  it('renders AI配置 with the target employee selector and empty states', async () => {
    stubFetch();
    renderPage();

    expect(screen.getByText('AI配置')).toBeTruthy();
    await waitFor(() => {
      expect((screen.getByLabelText('目标数字员工') as HTMLSelectElement).value).toBe('agent_sales');
    });
    expect(screen.getByText('还没有草稿。在左侧描述你想让数字员工学会的技能、要调用的接口或要执行的 SOP 流程，草稿会显示在这里；确认无误后点击「确认保存」。')).toBeTruthy();
    expect((screen.getByRole('button', { name: '确认保存（0 项，保存即生效）' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('streams a turn, shows drafts and saves them through existing endpoints', async () => {
    const fetchMock = stubFetch();
    streamPostMock.mockImplementation(async (
      path: string,
      body: Record<string, unknown>,
      onEvent: (item: { event: string; data: Record<string, unknown> }) => void,
    ) => {
      expect(path).toBe('/api/enterprise/itc/agent-config/turns/stream');
      expect(body.agent_id).toBe('agent_sales');
      expect(body.message).toBe('帮我做一个查订单技能和查询订单工具');
      expect(body.drafts).toEqual([]);
      onEvent({ event: 'status', data: { text: '正在生成并校验配置草稿' } });
      onEvent({
        event: 'turn_result',
        data: {
          reply: '已生成技能和工具草稿。',
          questions: [],
          warnings: [],
          drafts: [SKILL_DRAFT, TOOL_DRAFT],
        },
      });
    });
    const user = userEvent.setup();
    renderPage();
    await waitFor(() => {
      expect((screen.getByLabelText('目标数字员工') as HTMLSelectElement).value).toBe('agent_sales');
    });

    const composer = screen.getByPlaceholderText('继续描述修改或新需求，Enter 发送，Shift+Enter 换行');
    await user.type(composer, '帮我做一个查订单技能和查询订单工具');
    await user.click(screen.getByRole('button', { name: '发送' }));

    expect(await screen.findByText('已生成技能和工具草稿。')).toBeTruthy();
    expect(await screen.findByText('查订单技能')).toBeTruthy();
    expect(screen.getByText('查询订单工具')).toBeTruthy();
    expect(screen.getByText('配置草稿（2）')).toBeTruthy();
    expect(streamPostMock).toHaveBeenCalledTimes(1);

    const saveButton = screen.getByRole('button', { name: '确认保存（2 项，保存即生效）' });
    await user.click(saveButton);

    await waitFor(() => {
      expect(screen.getAllByText('已保存 2 项到「销售助理」的私有范围，已立即生效。').length).toBeGreaterThan(0);
    });

    const calls = fetchMock.mock.calls.map(([input, init]) => ({
      url: String(input),
      method: (init?.method || 'GET').toUpperCase(),
      body: init?.body ? JSON.parse(String(init.body)) : null,
    }));
    const skillImport = calls.find((call) => call.url.includes('/api/enterprise/general-skills/import'));
    expect(skillImport).toBeTruthy();
    expect(skillImport?.body.agent_id).toBe('agent_sales');
    expect(skillImport?.body.slug).toBe('order-lookup');
    expect(skillImport?.body.status).toBe('published');
    expect(skillImport?.body.capability_scope).toBe('general');
    const toolCreate = calls.find((call) => call.url.includes('/api/enterprise/tools?'));
    expect(toolCreate).toBeTruthy();
    expect(toolCreate?.url).toContain('agent_id=agent_sales');
    expect(toolCreate?.body.name).toBe('query_order_status');
    expect(toolCreate?.body.tenant_id).toBe('tenant_demo');
    expect(window.localStorage.getItem('ultrarag_enterprise_agent_scope')).toBeNull();
    expect(screen.queryByText('查订单技能')).toBeNull();
  });

  it('renders an SOP draft with steps and saves it as a private published skill', async () => {
    const fetchMock = stubFetch();
    streamPostMock.mockImplementation(async (
      _path: string,
      body: Record<string, unknown>,
      onEvent: (item: { event: string; data: Record<string, unknown> }) => void,
    ) => {
      expect(body.message).toBe('帮我做一个售后退款 SOP');
      onEvent({
        event: 'turn_result',
        data: {
          reply: '已生成 SOP 草稿。',
          questions: [],
          warnings: [],
          drafts: [SOP_DRAFT],
        },
      });
    });
    const user = userEvent.setup();
    renderPage();
    await waitFor(() => {
      expect((screen.getByLabelText('目标数字员工') as HTMLSelectElement).value).toBe('agent_sales');
    });

    await user.type(
      screen.getByPlaceholderText('继续描述修改或新需求，Enter 发送，Shift+Enter 换行'),
      '帮我做一个售后退款 SOP',
    );
    await user.click(screen.getByRole('button', { name: '发送' }));

    expect(await screen.findByText('售后退款处理')).toBeTruthy();
    expect(screen.getByText('SOP（1）')).toBeTruthy();
    expect(screen.getByText('1. 收集订单号')).toBeTruthy();
    expect(screen.getByText('2. 回复结果')).toBeTruthy();
    expect(screen.getByText('向用户确认订单号')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '编辑' })).toBeNull();

    await user.click(screen.getByRole('button', { name: '确认保存（1 项，保存即生效）' }));

    await waitFor(() => {
      expect(screen.getAllByText('已保存 1 项到「销售助理」的私有范围，已立即生效。').length).toBeGreaterThan(0);
    });
    const calls = fetchMock.mock.calls.map(([input, init]) => ({
      url: String(input),
      method: (init?.method || 'GET').toUpperCase(),
      body: init?.body ? JSON.parse(String(init.body)) : null,
    }));
    const skillSave = calls.find(
      (call) => call.url.includes('/api/enterprise/skills?') && call.method === 'POST',
    );
    expect(skillSave).toBeTruthy();
    expect(skillSave?.url).toContain('agent_id=agent_sales');
    expect(skillSave?.body.tenant_id).toBe('tenant_demo');
    expect(skillSave?.body.status).toBe('published');
    expect(skillSave?.body.content.skill_id).toBe('refund_process');
  });
});
