import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { defineConfig } from 'astro/config';
import react from '@astrojs/react';
import starlight from '@astrojs/starlight';
import starlightSidebarTopics from 'starlight-sidebar-topics';
import mermaid from 'astro-mermaid';
import { GLOSSARY } from './src/data/glossary.mjs';

const repoRoot = fileURLToPath(new URL('..', import.meta.url));
const trunklineSrc = fileURLToPath(new URL('../app/src', import.meta.url));
const trunklineStylePaths = [
  fileURLToPath(new URL('../app/src/styles/lonetrail.css', import.meta.url)),
  fileURLToPath(new URL('../app/src/styles/decorators.css', import.meta.url)),
  fileURLToPath(new URL('../app/src/styles/motion.css', import.meta.url)),
];

/**
 * Inline Trunkline's real `lonetrail.css`, `decorators.css`, and `motion.css`
 * directly into `docs/src/styles/lonetrail.css` during Vite's pre-transform step,
 * rewriting `/fonts/...` to `../../../app/public/fonts/...`.
 *
 * This guarantees a single bundled stylesheet in both `astro dev` and `astro build`
 * (zero fragile `/@fs/` CSS module links), automatic HMR when Trunkline styles change,
 * and properly hashed font assets under any `base` path.
 */
function trunklineStylesPlugin() {
  return {
    name: 'trunkline-styles-inline',
    enforce: 'pre',
    transform(code, id) {
      const cleanId = id.split('?')[0].replaceAll('\\', '/');
      if (!cleanId.endsWith('/docs/src/styles/lonetrail.css')) return;
      const inlined = trunklineStylePaths.map((filePath) => {
        this.addWatchFile(filePath);
        let css = readFileSync(filePath, 'utf8');
        if (filePath.endsWith('lonetrail.css')) {
          css = css.replaceAll('url("/fonts/', 'url("../../../app/public/fonts/');
        }
        return css;
      });
      return `${inlined.join('\n\n')}\n\n${code}`;
    },
  };
}

const siteBase = process.env.GITHUB_ACTIONS ? '/octomate' : '';

/**
 * Prefix internal `/en/...` and `/zh/...` links in Markdown/MDX with `base`
 * when deploying under a sub-path (e.g. GitHub Pages `/octomate`).
 */
function prefixBaseLinksIntegration() {
  return {
    name: 'octomate-prefix-base-links',
    hooks: {
      'astro:config:setup': ({ config }) => {
        if (!siteBase) return;
        const processor = config.markdown?.processor;
        if (processor?.name !== 'satteri' || !Array.isArray(processor.options?.mdastPlugins)) {
          return;
        }
        processor.options.mdastPlugins.push({
          name: 'octomate-prefix-base-links',
          link(node) {
            if (
              typeof node.url === 'string' &&
              (node.url.startsWith('/en/') || node.url.startsWith('/zh/')) &&
              !node.url.startsWith(`${siteBase}/`)
            ) {
              return { ...node, url: `${siteBase}${node.url}` };
            }
          },
        });
      },
    },
  };
}

/**
 * Auto-annotate first occurrence per `##` section of core Octomate glossary
 * terms in guide Markdown/MDX files so readers can hover or focus any term for
 * an archival Lonetrail tooltip definition. Skips API reference, vocabulary,
 * headings, links, and fenced code blocks.
 */
function glossaryTooltipsIntegration() {
  const exactMap = new Map();
  const aliasEntries = [];
  for (const item of GLOSSARY) {
    for (const alias of item.aliases) {
      exactMap.set(item.caseSensitive ? alias : alias.toLowerCase(), {
        id: item.id,
        caseSensitive: Boolean(item.caseSensitive),
      });
      aliasEntries.push({ alias, id: item.id, caseSensitive: Boolean(item.caseSensitive) });
    }
  }
  // Match longest multi-word phrases first (e.g. "Agent Tentacle" before "Tentacle")
  aliasEntries.sort((a, b) => b.alias.length - a.alias.length);
  const escapeRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const pattern = new RegExp(
    `(?<![A-Za-z0-9_/-])(${aliasEntries.map((e) => escapeRe(e.alias)).join('|')})(?![A-Za-z0-9_/-])`,
    'gi',
  );

  const SKIP_ANCESTORS = new Set([
    'a',
    'pre',
    'code',
    'h1',
    'h2',
    'h3',
    'h4',
    'h5',
    'h6',
    'script',
    'style',
    'kbd',
    'summary',
  ]);

  const shouldSkipFile = (fileURL) => {
    const p = fileURL?.pathname ?? '';
    return !p || p.includes('/api/') || p.includes('/concepts/architecture/vocabulary');
  };

  const hasSkippedAncestor = (node, ctx, allowCodeSelf = false) => {
    let cur = ctx.parent(node);
    while (cur) {
      if (cur.type === 'element') {
        const tag = cur.tagName;
        if (SKIP_ANCESTORS.has(tag) && !(allowCodeSelf && tag === 'code')) return true;
        const cls = cur.properties?.className;
        if (Array.isArray(cls) && cls.includes('lt-term')) return true;
      }
      cur = ctx.parent(cur);
    }
    return false;
  };

  const resolveExact = (raw) => {
    const trimmed = raw.trim();
    const cs = exactMap.get(trimmed);
    if (cs && cs.caseSensitive) return cs.id;
    const ci = exactMap.get(trimmed.toLowerCase());
    if (ci && !ci.caseSensitive) return ci.id;
    return null;
  };

  const glossaryDigest = GLOSSARY.map(
    (item) => `${item.id}:${item.aliases.join(',')}:${item.caseSensitive ? '1' : '0'}`,
  ).join('|');

  return {
    name: 'octomate-glossary-tooltips',
    hooks: {
      'astro:config:setup': ({ config, addWatchFile }) => {
        addWatchFile(new URL('./src/data/glossary.mjs', import.meta.url));
        const processor = config.markdown?.processor;
        if (processor?.name !== 'satteri' || !Array.isArray(processor.options?.hastPlugins)) {
          return;
        }
        // Plain plugin entry carries the glossary fingerprint into Astro's config digest
        // so adding or editing glossary aliases automatically invalidates the content cache.
        processor.options.hastPlugins.push({
          name: `octomate-glossary-digest:${glossaryDigest}`,
        });
        processor.options.hastPlugins.push(() => {
          const seenInSection = new Set();
          return {
            name: 'octomate-glossary-tooltips',
            element: {
              filter: ['h2', 'code'],
              visit(node, ctx) {
                if (shouldSkipFile(ctx.fileURL)) return;
                if (node.tagName === 'h2') {
                  seenInSection.clear();
                  return;
                }
                if (hasSkippedAncestor(node, ctx)) return;
                const text = ctx.textContent(node);
                const id = resolveExact(text);
                if (!id || seenInSection.has(id)) return;
                seenInSection.add(id);
                const existing = Array.isArray(node.properties?.className)
                  ? node.properties.className
                  : [];
                ctx.setProperty(node, 'className', [...existing, 'lt-term', 'lt-term--code']);
                ctx.setProperty(node, 'tabIndex', 0);
                ctx.setProperty(node, 'dataTerm', id);
              },
            },
            text(node, ctx) {
              if (shouldSkipFile(ctx.fileURL)) return;
              const value = node.value;
              if (!value || value.trim().length < 2) return;
              if (hasSkippedAncestor(node, ctx)) return;

              pattern.lastIndex = 0;
              const pieces = [];
              let lastIdx = 0;
              let matchedAny = false;
              let match;
              while ((match = pattern.exec(value)) !== null) {
                const raw = match[0];
                const id = resolveExact(raw);
                if (!id || seenInSection.has(id)) continue;
                seenInSection.add(id);
                matchedAny = true;
                if (match.index > lastIdx) {
                  pieces.push({ type: 'text', value: value.slice(lastIdx, match.index) });
                }
                pieces.push({
                  type: 'element',
                  tagName: 'span',
                  properties: {
                    className: ['lt-term'],
                    tabIndex: 0,
                    dataTerm: id,
                  },
                  children: [{ type: 'text', value: raw }],
                });
                lastIdx = match.index + raw.length;
              }
              if (!matchedAny) return;
              if (lastIdx < value.length) {
                pieces.push({ type: 'text', value: value.slice(lastIdx) });
              }
              ctx.replaceNode(node, pieces);
            },
          };
        });
      },
    },
  };
}

export default defineConfig({
  site: 'https://kalynnka.github.io',
  base: siteBase || '/',
  redirects: {
    '/': `${siteBase}/en/`,
  },
  vite: {
    plugins: [trunklineStylesPlugin()],
    resolve: {
      alias: {
        '@trunkline': trunklineSrc,
      },
    },
    server: {
      fs: {
        // Allow importing Trunkline design tokens, components, and vendored fonts directly.
        allow: [repoRoot],
      },
    },
  },
  integrations: [
    react(),
    prefixBaseLinksIntegration(),
    glossaryTooltipsIntegration(),
    mermaid({
      theme: 'neutral',
      autoTheme: true,
      enableLog: false,
      mermaidConfig: {
        flowchart: { curve: 'linear', padding: 14 },
        themeVariables: {
          fontFamily: '"Fira Code", "Plus Jakarta Sans", monospace',
          fontSize: '13px',
        },
      },
    }),
    starlight({
      title: 'Octomate',
      description:
        'Self-hosted agent hub connecting your agents, channels, habitats, workspaces, and MCP tools.',
      favicon: '/favicon.svg',
      social: [
        {
          icon: 'github',
          label: 'GitHub',
          href: 'https://github.com/kalynnka/octomate',
        },
      ],
      defaultLocale: 'en',
      locales: {
        en: {
          label: 'English',
          lang: 'en',
        },
        zh: {
          label: '简体中文',
          lang: 'zh-CN',
        },
      },
      customCss: ['./src/styles/lonetrail.css'],
      expressiveCode: {
        themes: ['everforest-dark', 'everforest-light'],
        styleOverrides: {
          borderRadius: '0px',
          borderWidth: '1px',
          borderColor: 'var(--line-divider)',
          codeBackground: 'var(--surface-raised)',
          codeFontFamily: 'var(--font-mono)',
          codeFontSize: '0.82rem',
          codeLineHeight: '1.65',
          uiFontFamily: 'var(--font-mono)',
          uiFontSize: '0.75rem',
          frames: {
            frameBoxShadowCssValue: 'none',
            editorTabBarBackground: 'var(--trk-wash)',
            editorTabBarBorderBottomColor: 'var(--line-divider)',
            editorActiveTabBackground: 'var(--surface-raised)',
            editorActiveTabIndicatorTopColor: 'var(--color-accent)',
            editorActiveTabIndicatorBottomColor: 'transparent',
            editorBackground: 'var(--surface-raised)',
            terminalBackground: 'var(--surface-raised)',
            terminalTitlebarBackground: 'var(--trk-wash)',
            terminalTitlebarBorderBottomColor: 'var(--line-divider)',
            terminalTitlebarDotsForeground: 'var(--fg-3)',
            inlineButtonBackground: 'transparent',
            inlineButtonBorder: 'transparent',
            inlineButtonForeground: 'var(--fg-2)',
          },
        },
      },
      components: {
        Head: './src/components/Head.astro',
        SiteTitle: './src/components/SiteTitle.astro',
        Header: './src/components/Header.astro',
        Search: './src/components/Search.astro',
        ThemeSelect: './src/components/ThemeSelect.astro',
        LanguageSelect: './src/components/LanguageSelect.astro',
        PageFrame: './src/components/PageFrame.astro',
        PageTitle: './src/components/PageTitle.astro',
        Pagination: './src/components/Pagination.astro',
      },
      plugins: [
        starlightSidebarTopics([
          {
            id: 'get-started',
            label: { en: 'Get Started', zh: '快速开始', 'zh-CN': '快速开始' },
            link: '/',
            icon: 'rocket',
            items: [
              {
                label: 'Welcome',
                translations: { 'zh-CN': '欢迎' },
                slug: 'index',
              },
              {
                label: 'Core Concepts',
                translations: { 'zh-CN': '速览' },
                slug: 'get-started/core-concepts',
              },
              {
                label: 'Quickstart',
                slug: 'get-started/quickstart',
              },
              {
                label: 'Deployment Tiers',
                translations: { 'zh-CN': '部署分层' },
                slug: 'get-started/deployment-tiers',
              },
              {
                label: 'Deploy',
                translations: { 'zh-CN': '部署指南' },
                items: [
                  {
                    label: 'Desktop App (macOS)',
                    translations: { 'zh-CN': '桌面应用（macOS）' },
                    slug: 'get-started/deploy/desktop',
                  },
                  {
                    label: 'Requirements',
                    translations: { 'zh-CN': '环境要求' },
                    slug: 'get-started/deploy/requirements',
                  },
                  {
                    label: 'macOS Server',
                    translations: { 'zh-CN': 'macOS 服务端' },
                    slug: 'get-started/deploy/macos',
                  },
                  { label: 'Linux', slug: 'get-started/deploy/linux' },
                  { label: 'Docker', slug: 'get-started/deploy/docker' },
                  {
                    label: 'Manual Setup',
                    translations: { 'zh-CN': '手动部署' },
                    slug: 'get-started/deploy/manual',
                  },
                ],
              },
              {
                label: 'Configuration',
                translations: { 'zh-CN': '配置说明' },
                items: [
                  {
                    label: 'Server & Paths',
                    translations: { 'zh-CN': 'Server 与路径' },
                    slug: 'get-started/config/server',
                  },
                  {
                    label: 'Tentacles Registry',
                    translations: { 'zh-CN': 'Tentacles 配置' },
                    slug: 'get-started/config/tentacles',
                  },
                ],
              },
              {
                label: 'Native Clients',
                translations: { 'zh-CN': '本地 Client 接入' },
                items: [
                  {
                    label: 'Connect Local Agents',
                    translations: { 'zh-CN': '接入本地 Agent' },
                    slug: 'get-started/clients',
                  },
                ],
              },
              {
                label: 'Operations',
                translations: { 'zh-CN': '运维管理' },
                items: [
                  {
                    label: 'Accounts & Tokens',
                    translations: { 'zh-CN': '账号与 Token' },
                    slug: 'get-started/operations/accounts',
                  },
                  {
                    label: 'Networking',
                    translations: { 'zh-CN': '网络配置' },
                    slug: 'get-started/operations/networking',
                  },
                  {
                    label: 'Observability',
                    translations: { 'zh-CN': '可观测性' },
                    slug: 'get-started/operations/observability',
                  },
                  {
                    label: 'Upgrades & Backups',
                    translations: { 'zh-CN': '升级与备份' },
                    slug: 'get-started/operations/upgrading',
                  },
                ],
              },
            ],
          },
          {
            id: 'usage',
            label: { en: 'Usage', zh: '使用指南', 'zh-CN': '使用指南' },
            link: '/usage/',
            icon: 'open-book',
            items: [
              {
                label: 'Overview',
                translations: { 'zh-CN': '总览' },
                slug: 'usage',
              },
              {
                label: 'Agents',
                items: [
                  {
                    label: 'Overview',
                    translations: { 'zh-CN': '总览' },
                    slug: 'usage/agents',
                  },
                  { label: 'Claude Code', slug: 'usage/agents/claude-code' },
                  { label: 'Codex', slug: 'usage/agents/codex' },
                  { label: 'DeepSeek Harness', slug: 'usage/agents/deepseek' },
                  { label: 'ACP', slug: 'usage/agents/acp' },
                  { label: 'Inkling', slug: 'usage/agents/inkling' },
                ],
              },
              {
                label: 'Channels',
                items: [
                  {
                    label: 'Overview',
                    translations: { 'zh-CN': '总览' },
                    slug: 'usage/channels',
                  },
                  { label: 'Trunkline', slug: 'usage/channels/trunkline' },
                  { label: 'Slack', slug: 'usage/channels/slack' },
                  { label: 'Lark / Feishu', slug: 'usage/channels/lark' },
                  { label: 'Discord', slug: 'usage/channels/discord' },
                  { label: 'NapCat', slug: 'usage/channels/napcat' },
                ],
              },
              {
                label: 'MCP Connectors',
                items: [
                  {
                    label: 'Overview',
                    translations: { 'zh-CN': '总览' },
                    slug: 'usage/mcp',
                  },
                  {
                    label: 'Presets & YAML',
                    translations: { 'zh-CN': 'Presets 与 YAML 配置' },
                    slug: 'usage/mcp/presets',
                  },
                  {
                    label: 'Trunkline & Chat',
                    translations: { 'zh-CN': '通过 Trunkline 或聊天管理' },
                    slug: 'usage/mcp/manage',
                  },
                ],
              },
              {
                label: 'Workflows',
                translations: { 'zh-CN': '日常使用' },
                items: [
                  { label: 'Sessions', slug: 'usage/workflows/sessions' },
                  { label: 'Permission Modes', slug: 'usage/workflows/permissions' },
                  { label: 'Threads & Chat Rooms', slug: 'usage/workflows/threads' },
                  { label: 'Gateway', slug: 'usage/workflows/gateway' },
                  { label: 'Approvals & Questions', slug: 'usage/workflows/approvals' },
                  { label: 'Projects & Workspaces', slug: 'usage/workflows/workspaces' },
                  { label: 'Artifacts', slug: 'usage/workflows/artifacts' },
                  { label: 'Skill Packs', slug: 'usage/workflows/skills' },
                  { label: 'History', slug: 'usage/workflows/history' },
                  { label: 'Octomate MCP', slug: 'usage/workflows/octomate-mcp' },
                  { label: 'MCP Proxy', slug: 'usage/workflows/mcp-proxy' },
                ],
              },
            ],
          },
          {
            id: 'concepts',
            label: { en: 'Concepts', zh: '核心概念', 'zh-CN': '核心概念' },
            link: '/concepts/',
            icon: 'puzzle',
            items: [
              {
                label: 'Overview',
                translations: { 'zh-CN': '总览' },
                slug: 'concepts',
              },
              {
                label: 'Architecture',
                translations: { 'zh-CN': '系统架构' },
                items: [
                  {
                    label: 'System Overview',
                    translations: { 'zh-CN': '系统总览' },
                    slug: 'concepts/architecture/overview',
                  },
                  {
                    label: 'Module Boundaries',
                    translations: { 'zh-CN': '模块边界' },
                    slug: 'concepts/architecture/boundaries',
                  },
                  { label: 'Nerve & Reflex', slug: 'concepts/architecture/nerve-and-reflex' },
                  { label: 'Siphon & Feelers', slug: 'concepts/architecture/siphon-and-feelers' },
                  { label: 'Habitats & Volumes', slug: 'concepts/architecture/habitats-and-volumes' },
                  { label: 'MCP & OAuth', slug: 'concepts/architecture/mcp' },
                  { label: 'Persistence', slug: 'concepts/architecture/persistence' },
                  {
                    label: 'Vocabulary',
                    translations: { 'zh-CN': '术语表' },
                    slug: 'concepts/architecture/vocabulary',
                  },
                ],
              },
              {
                label: 'Principles & Protocols',
                translations: { 'zh-CN': '原则与协议' },
                items: [
                  { label: 'Tentacle Principles', slug: 'concepts/protocols/principles' },
                  { label: 'Agent Tentacle Protocol', slug: 'concepts/protocols/agent' },
                  { label: 'Channel Tentacle Protocol', slug: 'concepts/protocols/channel' },
                  { label: 'UI & Client Protocol', slug: 'concepts/protocols/ui-client' },
                ],
              },
            ],
          },
          {
            id: 'extend',
            label: { en: 'Extend', zh: '扩展开发', 'zh-CN': '扩展开发' },
            link: '/extend/',
            icon: 'setting',
            items: [
              {
                label: 'Overview',
                translations: { 'zh-CN': '总览' },
                slug: 'extend',
              },
              {
                label: 'Quick Guides',
                translations: { 'zh-CN': '快速指南' },
                items: [
                  {
                    label: 'Build an Agent Tentacle',
                    translations: { 'zh-CN': '开发 Agent Tentacle' },
                    slug: 'extend/guides/agent-tentacle',
                  },
                  {
                    label: 'Build a Channel Tentacle',
                    translations: { 'zh-CN': '开发 Channel Tentacle' },
                    slug: 'extend/guides/channel-tentacle',
                  },
                  {
                    label: 'Build a UI / Client',
                    translations: { 'zh-CN': '开发 UI / Client' },
                    slug: 'extend/guides/ui-client',
                  },
                  {
                    label: 'Build an MCP Connector',
                    translations: { 'zh-CN': '开发 MCP Connector' },
                    slug: 'extend/guides/mcp-tentacle',
                  },
                  {
                    label: 'Build a Habitat Provider',
                    translations: { 'zh-CN': '开发 Habitat Provider' },
                    slug: 'extend/guides/habitat',
                  },
                ],
              },
              {
                label: 'Protocol Deep-Dives',
                translations: { 'zh-CN': '协议深入说明' },
                items: [
                  { label: 'Agent Commands & Skills', slug: 'extend/deep-dives/agent-commands' },
                  { label: 'Native Hooks & Tailers', slug: 'extend/deep-dives/native-ingest' },
                  { label: 'Sessions, Compaction & Subagents', slug: 'extend/deep-dives/agent-sessions' },
                  { label: 'Channel Feelers & Gateway', slug: 'extend/deep-dives/channel-feelers-gateway' },
                ],
              },
              {
                label: 'Contributing',
                translations: { 'zh-CN': '参与贡献' },
                items: [
                  {
                    label: 'Development Setup',
                    translations: { 'zh-CN': '开发环境搭建' },
                    slug: 'extend/contributing/setup',
                  },
                  {
                    label: 'Testing & Checks',
                    translations: { 'zh-CN': '测试与检查' },
                    slug: 'extend/contributing/testing',
                  },
                  {
                    label: 'Repository Layout',
                    translations: { 'zh-CN': '仓库结构' },
                    slug: 'extend/contributing/layout',
                  },
                  {
                    label: 'Documentation Guide',
                    translations: { 'zh-CN': '文档规范' },
                    slug: 'extend/contributing/documentation',
                  },
                  {
                    label: 'Workflow & Releases',
                    translations: { 'zh-CN': '协作与发布' },
                    slug: 'extend/contributing/workflow',
                  },
                ],
              },
            ],
          },
          {
            id: 'api',
            label: { en: 'API Reference', zh: 'API 参考', 'zh-CN': 'API 参考' },
            link: '/api/',
            icon: 'document',
            items: [
              {
                label: 'Overview',
                translations: { 'zh-CN': '总览' },
                slug: 'api',
              },
              { label: 'Core', slug: 'api/core' },
              { label: 'Nerve & Events', slug: 'api/nerve' },
              {
                label: 'Tentacle Contracts',
                collapsed: true,
                items: [
                  { label: 'Overview', slug: 'api/tentacles' },
                  { label: 'Base Contracts', slug: 'api/tentacles/base' },
                  { label: 'Feelers', slug: 'api/tentacles/feelers' },
                  { label: 'Hooks & Tailer', slug: 'api/tentacles/hooks' },
                  { label: 'ACP', slug: 'api/tentacles/acp' },
                ],
              },
              {
                label: 'Reflex Graph',
                collapsed: true,
                items: [
                  { label: 'Overview', slug: 'api/reflex' },
                  { label: 'Graph, State & Suspender', slug: 'api/reflex/graph' },
                  { label: 'Nodes', slug: 'api/reflex/nodes' },
                ],
              },
              {
                label: 'Habitats & Volumes',
                collapsed: true,
                items: [
                  { label: 'Overview', slug: 'api/habitats' },
                  { label: 'Providers', slug: 'api/habitats/providers' },
                  { label: 'Managers', slug: 'api/habitats/managers' },
                ],
              },
              {
                label: 'Managers',
                collapsed: true,
                items: [
                  { label: 'Overview', slug: 'api/managers' },
                  { label: 'Base Manager', slug: 'api/managers/base' },
                  { label: 'Conversations', slug: 'api/managers/conversations' },
                  { label: 'Commands', slug: 'api/managers/commands' },
                  { label: 'Users & Auth', slug: 'api/managers/users' },
                  { label: 'Resources', slug: 'api/managers/resources' },
                  { label: 'MCP & OAuth', slug: 'api/managers/mcp' },
                ],
              },
              {
                label: 'Schemas & Types',
                collapsed: true,
                items: [
                  { label: 'Overview', slug: 'api/schemas' },
                  { label: 'Conversations', slug: 'api/schemas/conversations' },
                  { label: 'Commands', slug: 'api/schemas/commands' },
                  { label: 'Graph & Routing', slug: 'api/schemas/graph' },
                  { label: 'Users & Auth', slug: 'api/schemas/users' },
                  { label: 'Resources', slug: 'api/schemas/resources' },
                  { label: 'Types', slug: 'api/schemas/types' },
                ],
              },
              {
                label: 'Configuration',
                collapsed: true,
                items: [
                  { label: 'Overview', slug: 'api/config' },
                  { label: 'Deployment', slug: 'api/config/deployment' },
                  { label: 'Habitat', slug: 'api/config/habitat' },
                  { label: 'Agents', slug: 'api/config/agents' },
                  { label: 'Channels', slug: 'api/config/channels' },
                  { label: 'MCP Connectors', slug: 'api/config/mcp' },
                  { label: 'Accounts & OAuth', slug: 'api/config/auth' },
                  { label: 'Providers & Models', slug: 'api/config/providers' },
                  { label: 'Artifacts', slug: 'api/config/artifacts' },
                  { label: 'Observability', slug: 'api/config/observability' },
                ],
              },
              {
                label: 'MCP & OAuth',
                collapsed: true,
                items: [
                  { label: 'Overview', slug: 'api/mcp' },
                  { label: 'Server & Proxy', slug: 'api/mcp/server' },
                  { label: 'OAuth', slug: 'api/mcp/oauth' },
                ],
              },
              {
                label: 'Capabilities',
                collapsed: true,
                items: [
                  { label: 'Overview', slug: 'api/capabilities' },
                  { label: 'Tools', slug: 'api/capabilities/tools' },
                  { label: 'Harness', slug: 'api/capabilities/harness' },
                ],
              },
              {
                label: 'Protocol',
                collapsed: true,
                items: [
                  { label: 'Overview', slug: 'api/protocol' },
                  { label: 'Configuration', slug: 'api/protocol/config' },
                  { label: 'Deployment', slug: 'api/protocol/deployment' },
                  { label: 'Transcript Streaming', slug: 'api/protocol/stream' },
                  { label: 'Extensions', slug: 'api/protocol/extensions' },
                ],
              },
              {
                label: 'CLI',
                collapsed: true,
                items: [
                  { label: 'Overview', slug: 'api/cli' },
                  { label: 'Commands', slug: 'api/cli/commands' },
                  { label: 'Native Integrations', slug: 'api/cli/integrations' },
                  { label: 'Streaming', slug: 'api/cli/streaming' },
                  { label: 'Maintenance', slug: 'api/cli/maintenance' },
                ],
              },
            ],
          },
        ]),
      ],
    }),
  ],
});
