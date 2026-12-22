import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ProjectAccess } from './ProjectAccess'
import { type Me } from './api'

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  })
}

const me: Me = {
  token_id: '44444444-4444-4444-8444-444444444444',
  subject: 'admin',
  scopes: ['admin'],
  expires_at: null,
  is_superadmin: true,
  projects: [
    { id: '1', slug: 'default', name: 'Default', description: null, role: 'owner' },
    { id: '2', slug: 'robotics', name: 'Robotics', description: null, role: 'owner' },
  ],
}

afterEach(() => vi.restoreAllMocks())

describe('ProjectAccess', () => {
  it('switches the active project and opens the access & API tokens drawer', async () => {
    const onSelect = vi.fn()
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input?: unknown, init?: RequestInit) => {
      const url = String(input)
      if (url === '/v1/projects' && !init?.method) {
        return json({
          projects: [
            { id: '1', slug: 'default', name: 'Default', description: null, role: 'owner', created_at: '2026-10-19T00:00:00Z' },
            { id: '2', slug: 'robotics', name: 'Robotics', description: null, role: 'owner', created_at: '2026-10-19T00:00:00Z' },
          ],
        })
      }
      if (url === '/v1/projects/default/members') {
        return json({
          members: [
            { user_id: 'u1', username: 'alice', display_name: 'Alice', role: 'operator', created_at: '2026-10-19T00:00:00Z' },
          ],
        })
      }
      if (url === '/v1/auth/tokens' && init?.method === 'POST') {
        return json(
          {
            id: 't1',
            token: 'ffa_test_token_secret',
            name: 'github-actions',
            subject: 'admin',
            scopes: ['read', 'write:artifacts', 'deploy'],
            project_id: '1',
            project_slug: 'default',
            created_at: '2026-10-19T00:00:00Z',
            expires_at: null,
          },
          201,
        )
      }
      if (url === '/v1/auth/tokens') {
        return json({ tokens: [] })
      }
      if (url === '/v1/users' && init?.method === 'POST') {
        return json(
          {
            id: 'u2',
            username: 'carol',
            email: 'carol@example.com',
            firebase_uid: null,
            has_local_password: false,
            display_name: 'Carol',
            is_superadmin: false,
            disabled_at: null,
            created_at: '2026-10-19T00:00:00Z',
          },
          201,
        )
      }
      if (url === '/v1/users') {
        return json({
          users: [
            {
              id: 'u1',
              username: 'alice',
              email: 'alice@example.com',
              firebase_uid: 'fb-uid-alice',
              has_local_password: false,
              display_name: 'Alice',
              is_superadmin: false,
              disabled_at: null,
              created_at: '2026-10-19T00:00:00Z',
            },
          ],
        })
      }
      return json({})
    })

    render(
      <ProjectAccess
        me={me}
        activeProject="default"
        onSelectProject={onSelect}
        onSessionExpired={vi.fn()}
      />,
    )

    const select = screen.getByLabelText('Project')
    await userEvent.selectOptions(select, 'robotics')
    expect(onSelect).toHaveBeenCalledWith('robotics')

    await userEvent.click(screen.getByRole('button', { name: /Project access & API tokens/i }))
    expect((await screen.findAllByText('alice')).length).toBeGreaterThanOrEqual(1)
    expect(await screen.findByText('alice@example.com')).toBeInTheDocument()

    await userEvent.type(screen.getByLabelText('Invite username'), 'carol')
    await userEvent.type(screen.getByLabelText('Invite email'), 'carol@example.com')
    await userEvent.click(screen.getByRole('button', { name: /Invite user/i }))

    await userEvent.type(screen.getByLabelText('Token label'), 'github-actions')
    await userEvent.click(screen.getByRole('button', { name: /Issue API token/i }))

    await waitFor(() =>
      expect(screen.getByTestId('issued-admin-token')).toHaveTextContent('ffa_test_token_secret'),
    )
  })

  it.each([
    ['failed', /setup email could not be sent/i],
    ['not_configured', /Firebase is not configured on the server; no email was sent/i],
  ])('reports an invite whose email_delivery is %s', async (delivery, message) => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input?: unknown, init?: RequestInit) => {
      const url = String(input)
      if (url === '/v1/projects') {
        return json({ projects: [] })
      }
      if (url === '/v1/projects/default/members') {
        return json({ members: [] })
      }
      if (url === '/v1/auth/tokens') {
        return json({ tokens: [] })
      }
      if (url === '/v1/users' && init?.method === 'POST') {
        return json(
          {
            id: 'u3',
            username: 'erin',
            email: 'erin@example.com',
            firebase_uid: null,
            has_local_password: false,
            display_name: null,
            is_superadmin: false,
            disabled_at: null,
            created_at: '2026-10-19T00:00:00Z',
            email_delivery: delivery,
          },
          201,
        )
      }
      if (url === '/v1/users') {
        return json({ users: [] })
      }
      return json({})
    })

    render(
      <ProjectAccess
        me={me}
        activeProject="default"
        onSelectProject={vi.fn()}
        onSessionExpired={vi.fn()}
      />,
    )

    await userEvent.click(screen.getByRole('button', { name: /Project access & API tokens/i }))
    await userEvent.type(await screen.findByLabelText('Invite username'), 'erin')
    await userEvent.type(screen.getByLabelText('Invite email'), 'erin@example.com')
    await userEvent.click(screen.getByRole('button', { name: /Invite user/i }))

    expect(await screen.findByText(message)).toBeInTheDocument()
  })

  const alice = {
    user_id: 'u1',
    username: 'alice',
    display_name: 'Alice',
    role: 'operator',
    created_at: '2026-10-19T00:00:00Z',
  }
  const userRow = (disabledAt: string | null) => ({
    id: 'u1',
    username: 'alice',
    email: null,
    firebase_uid: null,
    has_local_password: true,
    display_name: 'Alice',
    is_superadmin: false,
    disabled_at: disabledAt,
    created_at: '2026-10-19T00:00:00Z',
  })
  const tokenRow = {
    id: 'tok-1',
    name: 'github-actions',
    subject: 'admin',
    scopes: ['deploy'],
    project_id: '1',
    project_slug: 'default',
    created_at: '2026-10-19T00:00:00Z',
    expires_at: null,
    revoked_at: null,
  }

  // Stateful mock: PUT/DELETE on /members mutate the list the next GET returns.
  function mockApi(opts: { members?: unknown[]; tokens?: unknown[]; users?: unknown[] } = {}) {
    const members = [...(opts.members ?? [alice])] as Array<Record<string, unknown>>
    const fetchMock = vi
      .spyOn(globalThis, 'fetch')
      .mockImplementation(async (input?: unknown, init?: RequestInit) => {
        const url = String(input)
        const method = init?.method ?? 'GET'
        const memberMatch = url.match(/^\/v1\/projects\/default\/members\/([^/]+)$/)
        if (memberMatch && method === 'PUT') {
          const username = decodeURIComponent(memberMatch[1])
          const role = JSON.parse(String(init?.body)).role
          const row = { ...alice, user_id: `id-${username}`, username, display_name: null, role }
          const at = members.findIndex((m) => m.username === username)
          if (at >= 0) members[at] = row
          else members.push(row)
          return json(row)
        }
        if (memberMatch && method === 'DELETE') {
          const at = members.findIndex((m) => m.username === decodeURIComponent(memberMatch[1]))
          if (at >= 0) members.splice(at, 1)
          return new Response(null, { status: 204 })
        }
        if (url === '/v1/projects/default/members' && method === 'GET') {
          return json({ members })
        }
        if (url === '/v1/projects' && method === 'GET') return json({ projects: [] })
        if (url === '/v1/auth/tokens' && method === 'GET') return json({ tokens: opts.tokens ?? [] })
        if (url === '/v1/users' && method === 'GET') return json({ users: opts.users ?? [] })
        return json({})
      })
    return fetchMock
  }

  const sent = (fetchMock: ReturnType<typeof mockApi>, method: string) =>
    fetchMock.mock.calls.filter(([, init]) => (init as RequestInit | undefined)?.method === method)

  async function openDrawer() {
    render(
      <ProjectAccess
        me={me}
        activeProject="default"
        onSelectProject={vi.fn()}
        onSessionExpired={vi.fn()}
      />,
    )
    await userEvent.click(screen.getByRole('button', { name: /Project access & API tokens/i }))
  }

  it('adds a member with PUT /members/{username} and shows them in the list', async () => {
    const fetchMock = mockApi()
    await openDrawer()
    await screen.findByText('alice')

    await userEvent.type(screen.getByLabelText('Member username'), 'carol')
    await userEvent.selectOptions(screen.getByLabelText('Member role'), 'viewer')
    await userEvent.click(screen.getByRole('button', { name: 'Save member' }))

    const table = (await screen.findByText('carol')).closest('table') as HTMLElement
    expect(within(table).getByText('viewer')).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Members of default' })).toBeInTheDocument()

    const puts = sent(fetchMock, 'PUT')
    expect(puts).toHaveLength(1)
    expect(String(puts[0][0])).toBe('/v1/projects/default/members/carol')
    const init = puts[0][1] as RequestInit
    expect(JSON.parse(String(init.body))).toEqual({ role: 'viewer' })
    expect(
      sent(fetchMock, 'POST').filter(([url]) => String(url) === '/v1/projects/default/members'),
    ).toHaveLength(0)
  })

  it('asks before removing a member', async () => {
    const fetchMock = mockApi()
    await openDrawer()
    await userEvent.click(await screen.findByRole('button', { name: 'Remove alice' }))
    expect(screen.getByTestId('confirm-remove-member')).toHaveTextContent('Remove alice from default')
    expect(sent(fetchMock, 'DELETE')).toHaveLength(0)

    await userEvent.click(screen.getByRole('button', { name: 'Keep' }))
    expect(screen.queryByTestId('confirm-remove-member')).not.toBeInTheDocument()
    expect(sent(fetchMock, 'DELETE')).toHaveLength(0)

    await userEvent.click(screen.getByRole('button', { name: 'Remove alice' }))
    await userEvent.click(screen.getByRole('button', { name: 'Yes, remove alice' }))
    await waitFor(() => expect(sent(fetchMock, 'DELETE')).toHaveLength(1))
    expect(String(sent(fetchMock, 'DELETE')[0][0])).toBe('/v1/projects/default/members/alice')
    await waitFor(() =>
      expect(screen.queryByTestId('confirm-remove-member')).not.toBeInTheDocument(),
    )
  })

  it('asks before revoking a token', async () => {
    const fetchMock = mockApi({ tokens: [tokenRow] })
    await openDrawer()
    await userEvent.click(await screen.findByRole('button', { name: 'Revoke github-actions' }))
    expect(screen.getByTestId('confirm-revoke-token')).toHaveTextContent('Revoke github-actions?')
    expect(sent(fetchMock, 'POST')).toHaveLength(0)

    await userEvent.click(screen.getByRole('button', { name: 'Keep' }))
    expect(screen.queryByTestId('confirm-revoke-token')).not.toBeInTheDocument()
    expect(sent(fetchMock, 'POST')).toHaveLength(0)

    await userEvent.click(screen.getByRole('button', { name: 'Revoke github-actions' }))
    await userEvent.click(screen.getByRole('button', { name: 'Revoke token' }))
    await waitFor(() => expect(sent(fetchMock, 'POST')).toHaveLength(1))
    expect(String(sent(fetchMock, 'POST')[0][0])).toBe('/v1/auth/tokens/tok-1/revoke')
  })

  it('asks before disabling a user, but enables in one click', async () => {
    const fetchMock = mockApi({ users: [userRow(null)] })
    await openDrawer()
    await userEvent.click(await screen.findByRole('button', { name: 'Disable alice' }))
    expect(screen.getByTestId('confirm-disable-user')).toHaveTextContent('Disable alice?')
    expect(sent(fetchMock, 'PATCH')).toHaveLength(0)

    await userEvent.click(screen.getByRole('button', { name: 'Keep' }))
    expect(screen.queryByTestId('confirm-disable-user')).not.toBeInTheDocument()
    expect(sent(fetchMock, 'PATCH')).toHaveLength(0)

    await userEvent.click(screen.getByRole('button', { name: 'Disable alice' }))
    await userEvent.click(screen.getByRole('button', { name: 'Yes, disable alice' }))
    await waitFor(() => expect(sent(fetchMock, 'PATCH')).toHaveLength(1))
    const [url, init] = sent(fetchMock, 'PATCH')[0]
    expect(String(url)).toBe('/v1/users/alice')
    expect(JSON.parse(String((init as RequestInit).body))).toEqual({ disabled: true })
  })

  it('enables a disabled user without asking', async () => {
    const fetchMock = mockApi({ users: [userRow('2026-10-19T01:00:00Z')] })
    await openDrawer()
    await userEvent.click(await screen.findByRole('button', { name: 'Enable alice' }))
    await waitFor(() => expect(sent(fetchMock, 'PATCH')).toHaveLength(1))
    expect(screen.queryByTestId('confirm-disable-user')).not.toBeInTheDocument()
    const init = sent(fetchMock, 'PATCH')[0][1] as RequestInit
    expect(JSON.parse(String(init.body))).toEqual({ disabled: false })
  })

  it('displays active role badge, supports TTL & enroll scope on tokens, OTel clear headers, and secrets convergence', async () => {
    let tokenPostBody: Record<string, unknown> | null = null
    let otelPatchBody: Record<string, unknown> | null = null

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input?: unknown, init?: RequestInit) => {
      const url = String(input)
      const method = init?.method ?? 'GET'
      if (url === '/v1/projects' && method === 'GET') {
        return json({
          projects: [
            {
              id: '1',
              slug: 'default',
              name: 'Default',
              description: null,
              role: 'owner',
              otel_endpoint: 'https://otlp.example.com',
              has_otel_headers: true,
              created_at: '2026-10-19T00:00:00Z',
            },
          ],
        })
      }
      if (url === '/v1/projects/default' && method === 'PATCH') {
        otelPatchBody = JSON.parse(String(init?.body)) as Record<string, unknown>
        return json({
          id: '1',
          slug: 'default',
          name: 'Default',
          description: null,
          role: 'owner',
          otel_endpoint: otelPatchBody.otel_endpoint ?? null,
          has_otel_headers: false,
          created_at: '2026-10-19T00:00:00Z',
        })
      }
      if (url === '/v1/projects/default/secrets' && method === 'GET') {
        return json({
          secrets_rev: 3,
          secrets: [{ key: 'API_KEY', updated_at: '2026-10-20T00:00:00Z' }],
        })
      }
      if (url === '/v1/projects/default/members' && method === 'GET') {
        return json({ members: [] })
      }
      if (url === '/v1/auth/tokens' && method === 'POST') {
        tokenPostBody = JSON.parse(String(init?.body)) as Record<string, unknown>
        return json(
          {
            id: 't-new',
            token: 'ffa_scoped_ttl_token',
            name: String(tokenPostBody.name),
            subject: 'admin',
            scopes: tokenPostBody.scopes ?? [],
            project_id: '1',
            project_slug: 'default',
            created_at: '2026-10-25T00:00:00Z',
            expires_at: '2026-11-24T00:00:00Z',
          },
          201,
        )
      }
      if (url === '/v1/auth/tokens' && method === 'GET') {
        return json({
          tokens: [
            {
              id: 'tok-existing',
              name: 'ci-runner',
              subject: 'admin',
              scopes: ['read', 'deploy'],
              project_id: '1',
              project_slug: 'default',
              created_at: '2026-10-19T00:00:00Z',
              last_used_at: '2026-10-24T12:00:00Z',
              expires_at: '2026-11-19T00:00:00Z',
              revoked_at: null,
            },
          ],
        })
      }
      if (url === '/v1/users' && method === 'GET') {
        return json({ users: [] })
      }
      return json({})
    })

    render(
      <ProjectAccess
        me={me}
        activeProject="default"
        onSelectProject={vi.fn()}
        onSessionExpired={vi.fn()}
        devices={
          [
            { device_id: 'dev-synced', name: 'Node-A', secrets_rev: 3 },
            { device_id: 'dev-lagging', name: 'Node-B', secrets_rev: 1 },
          ] as never
        }
      />,
    )

    expect(screen.getByTestId('active-project-role')).toHaveTextContent('role: owner')

    await userEvent.click(screen.getByRole('button', { name: /Project access & API tokens/i }))

    // Token lifecycle columns
    expect(await screen.findByTestId('token-last-used')).toBeInTheDocument()
    expect(screen.getByTestId('token-expires-at')).toBeInTheDocument()

    // Issue token with TTL and enroll scope
    await userEvent.type(screen.getByLabelText('Token label'), 'factory-jig')
    await userEvent.selectOptions(screen.getByTestId('token-ttl-select'), '30')
    await userEvent.click(screen.getByTestId('token-enroll-scope'))
    await userEvent.click(screen.getByRole('button', { name: /Issue API token/i }))

    await waitFor(() => expect(tokenPostBody).not.toBeNull())
    expect(tokenPostBody).toEqual({
      name: 'factory-jig',
      project: 'default',
      scopes: ['read', 'write:artifacts', 'deploy', 'enroll'],
      expires_in_days: 30,
    })
    expect(await screen.findByTestId('copy-issued-token')).toBeInTheDocument()

    // Secrets convergence
    expect(screen.getByTestId('secrets-convergence')).toHaveTextContent('1/2 synced to rev 3')
    expect(screen.getByTestId('secrets-lagging-boards')).toHaveTextContent('Node-B (rev 1)')

    // Clear saved OTLP headers
    await userEvent.click(screen.getByTestId('clear-otel-headers'))
    await userEvent.click(screen.getByRole('button', { name: /Save OTel settings/i }))
    await waitFor(() => expect(otelPatchBody).not.toBeNull())
    expect(otelPatchBody).toMatchObject({
      otel_endpoint: 'https://otlp.example.com',
      otel_headers: '',
    })

    // Confirm before deleting a project secret (UX-5)
    await userEvent.click(screen.getByRole('button', { name: /Delete secret API_KEY/i }))
    expect(screen.getByTestId('confirm-delete-secret')).toHaveTextContent('Delete secret API_KEY?')
    await userEvent.click(screen.getByRole('button', { name: 'Keep' }))
    expect(screen.queryByTestId('confirm-delete-secret')).not.toBeInTheDocument()
  })

  it('supports editing a user (name, email, password, superadmin), deleting a user, and self-service My account updates', async () => {
    let userPatchBody: Record<string, unknown> | null = null
    let mePatchBody: Record<string, unknown> | null = null
    let userDeleted = false

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input?: unknown, init?: RequestInit) => {
      const url = String(input)
      const method = init?.method ?? 'GET'
      if (url === '/v1/projects' && method === 'GET') return json({ projects: [] })
      if (url === '/v1/projects/default/members' && method === 'GET') return json({ members: [] })
      if (url === '/v1/projects/default/secrets' && method === 'GET')
        return json({ secrets_rev: 0, secrets: [] })
      if (url === '/v1/auth/tokens' && method === 'GET') return json({ tokens: [] })
      if (url === '/v1/users' && method === 'GET') {
        return json({
          users: userDeleted
            ? []
            : [
                {
                  id: 'u-boris',
                  username: 'boris',
                  email: 'boris@tvaroska.com',
                  firebase_uid: 'fb-boris',
                  has_local_password: false,
                  display_name: 'Boris',
                  is_superadmin: false,
                  disabled_at: null,
                  created_at: '2026-10-19T00:00:00Z',
                  projects: [{ project_slug: 'default', role: 'owner' }],
                },
              ],
        })
      }
      if (url === '/v1/users/boris' && method === 'PATCH') {
        userPatchBody = JSON.parse(String(init?.body)) as Record<string, unknown>
        return json({
          id: 'u-boris',
          username: 'boris',
          email: userPatchBody.email ?? 'boris@tvaroska.com',
          firebase_uid: 'fb-boris',
          has_local_password: true,
          display_name: userPatchBody.display_name ?? 'Boris Tvaroska',
          is_superadmin: Boolean(userPatchBody.is_superadmin),
          disabled_at: null,
          created_at: '2026-10-19T00:00:00Z',
          projects: [{ project_slug: 'default', role: 'owner' }],
        })
      }
      if (url === '/v1/users/boris' && method === 'DELETE') {
        userDeleted = true
        return new Response(null, { status: 204 })
      }
      if (url === '/v1/auth/me' && method === 'PATCH') {
        mePatchBody = JSON.parse(String(init?.body)) as Record<string, unknown>
        return json({
          ...me,
          display_name: mePatchBody.display_name ?? null,
          email: mePatchBody.email ?? null,
          has_local_password: true,
        })
      }
      return json({})
    })

    await openDrawer()
    expect(await screen.findByTestId('my-account-card')).toBeInTheDocument()

    // Edit user inline
    await userEvent.click(await screen.findByRole('button', { name: 'Edit boris' }))
    const editForm = screen.getByTestId('edit-user-boris')
    const nameInput = within(editForm).getByLabelText('Edit user display name')
    await userEvent.clear(nameInput)
    await userEvent.type(nameInput, 'Boris Tvaroska')
    await userEvent.type(within(editForm).getByLabelText('Edit user password'), 'new-secret-pw-123')
    await userEvent.click(within(editForm).getByLabelText('Edit user superadmin'))
    await userEvent.click(within(editForm).getByRole('button', { name: 'Save user' }))

    await waitFor(() => expect(userPatchBody).not.toBeNull())
    expect(userPatchBody).toEqual({
      display_name: 'Boris Tvaroska',
      email: 'boris@tvaroska.com',
      is_superadmin: true,
      password: 'new-secret-pw-123',
    })

    // Self-service profile & password update
    await userEvent.type(screen.getByLabelText('My display name'), 'Admin Operator')
    await userEvent.type(screen.getByLabelText('My email'), 'admin@example.com')
    await userEvent.type(screen.getByLabelText('New password'), 'updated-admin-pw-99')
    await userEvent.click(screen.getByRole('button', { name: 'Save my account' }))

    await waitFor(() => expect(mePatchBody).not.toBeNull())
    expect(mePatchBody).toEqual({
      display_name: 'Admin Operator',
      email: 'admin@example.com',
      password: 'updated-admin-pw-99',
    })
    expect(await screen.findByTestId('self-status')).toHaveTextContent(
      'Account profile and password updated.',
    )

    // Delete user with confirmation
    await userEvent.click(screen.getByRole('button', { name: 'Delete boris' }))
    expect(screen.getByTestId('confirm-delete-user')).toHaveTextContent(
      'Delete user boris permanently?',
    )
    await userEvent.click(screen.getByRole('button', { name: 'Yes, delete boris' }))
    await waitFor(() => expect(userDeleted).toBe(true))
  })

  it('disables self-service email edits for non-superadmin accounts (FC-3)', async () => {
    let mePatchBody: Record<string, unknown> | null = null
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input?: unknown, init?: RequestInit) => {
      const url = String(input)
      const method = init?.method ?? 'GET'
      if (url === '/v1/projects' && method === 'GET') {
        return json({ projects: [{ id: '1', slug: 'default', name: 'Default', role: 'operator' }] })
      }
      if (url === '/v1/projects/default/members' && method === 'GET') return json({ members: [] })
      if (url === '/v1/auth/tokens' && method === 'GET') return json({ tokens: [] })
      if (url === '/v1/projects/default/secrets' && method === 'GET') {
        return json({ secrets_rev: 0, secrets: [] })
      }
      if (url.startsWith('/v1/groups') && method === 'GET') return json({ groups: [] })
      if (url === '/v1/auth/me' && method === 'PATCH') {
        mePatchBody = JSON.parse(String(init?.body)) as Record<string, unknown>
        return json({
          subject: 'alice',
          display_name: mePatchBody.display_name ?? null,
          email: 'alice@example.com',
          is_superadmin: false,
          has_local_password: true,
        })
      }
      return json({})
    })

    const nonAdminMe = {
      ...me,
      subject: 'alice',
      email: 'alice@example.com',
      display_name: 'Alice',
      is_superadmin: false,
      projects: [{ id: '1', slug: 'default', name: 'Default', role: 'operator' as const }],
    }
    render(
      <ProjectAccess
        me={nonAdminMe}
        activeProject="default"
        onSelectProject={vi.fn()}
        onSessionExpired={vi.fn()}
      />,
    )
    await userEvent.click(screen.getByRole('button', { name: /Project access & API tokens/i }))
    expect(await screen.findByTestId('my-account-card')).toBeInTheDocument()
    expect(screen.getByLabelText('My email')).toBeDisabled()

    await userEvent.clear(screen.getByLabelText('My display name'))
    await userEvent.type(screen.getByLabelText('My display name'), 'Alice Updated')
    await userEvent.click(screen.getByRole('button', { name: 'Save my account' }))
    await waitFor(() => expect(mePatchBody).not.toBeNull())
    expect(mePatchBody).toEqual({ display_name: 'Alice Updated' })
    expect('email' in mePatchBody!).toBe(false)
  })
})
