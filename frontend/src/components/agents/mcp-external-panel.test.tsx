import { screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { renderWithProviders } from '@/test/utils'
import { agents } from '@/lib/api'
import { McpExternalPanel } from './mcp-external-panel'

vi.mock('@/lib/api', () => ({
  agents: { info: vi.fn(), mcpTokens: { create: vi.fn() } },
}))

async function openPanel(url: string) {
  vi.mocked(agents.info).mockResolvedValue({
    external_mcp_url: url,
    mcp_external_ttl_days: 90,
  } as Awaited<ReturnType<typeof agents.info>>)
  const user = userEvent.setup()
  const { container } = renderWithProviders(<McpExternalPanel />)
  await user.click(await screen.findByRole('button', { name: 'Generate token' }))
  await screen.findByRole('tab', { name: 'Claude Code' })
  const snippet = () =>
    container.querySelector('[role="tabpanel"][data-state="active"] code')?.textContent ?? ''
  return { user, snippet }
}

describe('McpExternalPanel', () => {
  beforeEach(() => {
    vi.mocked(agents.mcpTokens.create).mockResolvedValue({
      token: 'tok',
      expires_in_days: 90,
    } as Awaited<ReturnType<typeof agents.mcpTokens.create>>)
  })

  it('gives Claude Code a command to run', async () => {
    const { snippet } = await openPanel('http://securo.lan:8765/mcp')
    expect(snippet()).toBe(
      'claude mcp add --transport http securo http://securo.lan:8765/mcp --header "Authorization: Bearer tok"',
    )
  })

  it.each([
    ['http://securo.lan:8765/mcp', true],
    ['https://securo.example.com/mcp', false],
  ])('bridges Claude Desktop to %s', async (url, allowHttp) => {
    const { user, snippet } = await openPanel(url)
    await user.click(screen.getByRole('tab', { name: 'Claude Desktop' }))
    const server = JSON.parse(snippet()).mcpServers.securo
    expect(server.command).toBe('npx')
    expect(server.args).toContain(url)
    expect(server.args.includes('--allow-http')).toBe(allowHttp)
    // A space in an argument breaks on Windows, so the token stays in env.
    expect(server.args.join('')).not.toMatch(/\s|tok/)
    expect(server.env.AUTH_HEADER).toBe('Bearer tok')
  })
})
