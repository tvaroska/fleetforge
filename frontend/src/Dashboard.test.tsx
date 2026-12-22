// The signed-in page: one fleet hook shared by the table and the strip, and the rule for
// which board the strip shows (picked, deployed to, or the only one).

import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { Dashboard } from './Dashboard'
import { api, type DeviceSummary } from './api'
import { type EventSourceLike } from './fleet'
import { type BoardFlasher, type FlasherFactory } from './flasher'

const ui = { version: '0.4.2', commit: 'unknown', builtAt: 'unknown' }
const health = {
  phase: 'ok',
  health: { status: 'ok', version: '0.4.2', commit: 'unknown', built_at: 'unknown' },
} as const

function device(over: Partial<DeviceSummary> = {}): DeviceSummary {
  return {
    device_id: 'a4cf12b3de90',
    name: null,
    group_id: null,
    platform_type: 'esp32c6',
    fw_version: '1.4.2',
    agent_version: '0.1.0',
    link_type: 'wifi',
    ssid: null,
    known_networks: null,
    power_class: 'always_on',
    expected_wake_interval_s: null,
    parent_device_id: null,
    partition_layout: 'ab-4m-v1',
    ota_slot_size: 1966080,
    capabilities: ['ota'],
    last_seen: '2026-09-10T11:59:30Z',
    enrolled_at: '2026-09-10T11:00:00Z',
    broker_provisioned_at: '2026-09-10T11:00:00Z',
    online: true,
    deploy: null,
    ...over,
  }
}

const artifact = {
  target: 'esp32c6',
  version: '1.5.0',
  sha256: 'a'.repeat(64),
  size_bytes: 230_000,
  partition_layout: 'ab-4m-v1',
  kind: 'user_firmware',
  created_at: '2026-09-10T11:00:00Z',
}

const builtinProfile = {
  partition_table_sha256: '1'.repeat(64),
  layout_id: 'ab-4m-v1',
  origin: 'builtin',
  deployable: true,
  ota_slot_size: 1966080,
  flash_chip_size: 4194304,
  detected_device_id: null,
  device_ids: [],
  created_at: '2026-10-09T10:00:00Z',
  adopted_at: '2026-10-09T10:00:00Z',
}

// Every fetch mock must serve this: FlashBoard maps `builds` and the `{}` fallback crashes it.
const agentManifest = {
  agent_version: '0.4.5',
  builds: [{ chip_family: 'ESP32', agent_version: '0.4.5', partition_layout: 'ab-4m-v1', parts: [] }],
}

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  })
}

// The log tail the mocked `GET /v1/devices/{id}/logs` answers with, per device id.
type LogLines = Record<string, unknown[]>

function mockApi(devices: DeviceSummary[] | (() => DeviceSummary[]), logs: () => LogLines = () => ({})) {
  // Once an upload has been POSTed the list read returns the newer version first, the
  // way the server's `created_at DESC` does.
  let uploaded = false
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async (input?: unknown, init?: RequestInit) => {
    const url = String(input)
    if (init?.method === 'POST' && url.startsWith('/v1/artifact?')) {
      uploaded = true
      return json({ ...artifact, version: '1.6.0', created: true }, 201)
    }
    if (url === '/v1/artifact') {
      return json({
        artifacts: uploaded ? [{ ...artifact, version: '1.6.0', sha256: 'b'.repeat(64) }, artifact] : [artifact],
      })
    }
    // Before the generic POST below, or the card would get a DeployAccepted body.
    if (url.endsWith('/deploy/precheck') && init?.method === 'POST') {
      return json({
        device_id: 'x',
        target: 'esp32c6',
        version: '1.5.0',
        from_version: '1.4.2',
        sha256: 'a'.repeat(64),
        size_bytes: 230_000,
        artifact_partition_layout: 'ab-4m-v1',
        device_partition_layout: 'ab-4m-v1',
        ota_slot_size: 1_966_080,
        power_class: 'always_on',
        expected_wake_interval_s: null,
        device_online: true,
        confirm_timeout_s: 300,
        deployable: true,
        refusals: [],
        warnings: [],
      })
    }
    if (url.startsWith('/v1/devices/') && init?.method === 'POST') {
      return json({ cmd_id: 'c', device_id: 'x', version: '1.5.0', apply: 'auto', reused: false })
    }
    if (url === '/v1/partition-profiles') return json({ profiles: [builtinProfile] })
    if (url.startsWith('/v1/devices/') && url.includes('/logs')) {
      const id = url.split('/')[3]!
      return json({ device_id: id, lines: logs()[id] ?? [] })
    }
    if (url === '/v1/devices') {
      return json({ devices: typeof devices === 'function' ? devices() : devices, arrivals: [] })
    }
    if (url === '/v1/agent/manifest') return json(agentManifest)
    if (url === '/v1/enrollment-tokens') return json({ tokens: [] })
    if (url === '/v1/groups' || url.startsWith('/v1/groups')) {
      return json({
        groups: [
          {
            id: 'grp-canary',
            project_id: '00000000-0000-4000-8000-000000000001',
            name: 'canary',
            description: 'Canary ring',
            created_at: '2026-10-24T00:00:00Z',
            updated_at: '2026-10-24T00:00:00Z',
          },
        ],
      })
    }
    return json({})
  })
}

function renderDashboard(createFlasher?: FlasherFactory) {
  const sources = vi.fn(
    (): EventSourceLike => ({
      readyState: 0,
      close: () => {},
      onopen: null,
      onmessage: null,
      onerror: null,
    }),
  )
  render(
    <Dashboard
      me={{ token_id: 't', subject: 'admin' } as never}
      expire={vi.fn()}
      signOut={vi.fn()}
      health={health}
      ui={ui}
      createEventSource={sources}
      createFlasher={createFlasher}
    />,
  )
  return { sources }
}

afterEach(() => vi.restoreAllMocks())

describe('Dashboard', () => {
  it('asks for a pick when two boards exist, then follows the click', async () => {
    mockApi([device(), device({ device_id: 'b26a938324ab', fw_version: '1.4.3' })])
    renderDashboard()

    expect(await screen.findByText(/none selected/)).toBeInTheDocument()
    const row = (await screen.findAllByTestId('device-row'))[1]
    await userEvent.click(within(row).getByRole('button', { name: 'b26a938324ab' }))

    const strip = screen.getByTestId('strip-board')
    expect(strip).toHaveTextContent('b26a938324ab · esp32c6 · fw 1.4.3 · online')
    expect(row).toHaveAttribute('data-selected', 'true')
  })

  it('implies the only board without a click', async () => {
    mockApi([device()])
    renderDashboard()
    await waitFor(() =>
      expect(screen.getByTestId('strip-board')).toHaveTextContent('a4cf12b3de90 · esp32c6'),
    )
  })

  it('makes the deployed row the strip board', async () => {
    mockApi([device(), device({ device_id: 'b26a938324ab' })])
    renderDashboard()
    const row = (await screen.findAllByTestId('device-row'))[1]
    await waitFor(() => expect(within(row).getByRole('button', { name: 'Deploy' })).toBeEnabled())
    await userEvent.click(within(row).getByRole('button', { name: 'Deploy' }))
    // The pre-check card; selection happens on a real send (R2b-fe-8).
    await userEvent.click(await within(row).findByRole('button', { name: 'Send' }))
    await waitFor(() =>
      expect(screen.getByTestId('strip-board')).toHaveTextContent('b26a938324ab'),
    )
  })

  it('offers an uploaded build in the Deploy select with no remount (R2b-fe-7)', async () => {
    mockApi([device()])
    renderDashboard()
    const select = (await screen.findByLabelText('Version for a4cf12b3de90')) as HTMLSelectElement
    expect(select).toHaveValue('1.5.0')

    const bytes = new Uint8Array(512)
    bytes[0] = 0xe9
    new DataView(bytes.buffer).setUint16(12, 13, true)
    await userEvent.upload(
      screen.getByLabelText(/Build \(\.bin\)/),
      new File([bytes], 'app.bin'),
    )
    await waitFor(() => expect(screen.getByLabelText('Chip target')).toHaveValue('esp32c6'))
    await userEvent.type(screen.getByLabelText('Version'), '1.6.0')
    await userEvent.click(screen.getByRole('button', { name: 'Upload' }))

    expect(await screen.findByTestId('upload-result')).toHaveTextContent('Uploaded esp32c6 1.6.0')
    await waitFor(() => expect(select).toHaveValue('1.6.0'))
    expect(Array.from(select.options).map((o) => o.value)).toEqual(['1.6.0', '1.5.0'])
    // The very same element: the row was updated in place, not remounted.
    expect(screen.getByLabelText('Version for a4cf12b3de90')).toBe(select)
  })

  it('gives each finished update the status strip’s UI and API versions (R2b-fe-10)', async () => {
    mockApi([
      device({
        fw_version: '1.5.0',
        deploy: {
          cmd_id: 'cmd-a',
          state: 'confirmed',
          at: '2026-09-10T11:59:50Z',
          is_terminal: true,
          artifact_version: '1.5.0',
          from_version: '1.4.2',
          pct: null,
          detail: null,
          steps: [],
          confirm_timeout_s: 300,
        },
      }),
    ])
    renderDashboard()
    const card = await screen.findByTestId('deploy-result')
    expect(card).toHaveAttribute('data-outcome', 'good')
    expect(within(card).getByTestId('deploy-result-rows')).toHaveTextContent(
      'UI / APIUI 0.4.2 · API 0.4.2',
    )
  })

  it('opens exactly one event stream', async () => {
    mockApi([device()])
    const { sources } = renderDashboard()
    await screen.findByTestId('strip-board')
    expect(sources).toHaveBeenCalledTimes(1)
  })

  it('renders the partition profiles and re-reads them on a device.announce frame (R3-fe-1)', async () => {
    const fetchSpy = mockApi([device()])
    const { sources } = renderDashboard()
    const section = await screen.findByTestId('profiles')
    await waitFor(() => expect(within(section).getAllByTestId('profile-row')).toHaveLength(1))
    const reads = () =>
      fetchSpy.mock.calls.filter(([input]) => String(input) === '/v1/partition-profiles').length
    expect(reads()).toBe(1)

    const source = sources.mock.results[0]!.value as EventSourceLike
    source.onmessage?.(
      new MessageEvent('message', {
        data: JSON.stringify({ v: 1, type: 'device.announce', device_id: 'a4cf12b3de90' }),
      }),
    )
    await waitFor(() => expect(reads()).toBe(2), { timeout: 2000 })
  })

  describe('device log (R4-fe-2)', () => {
    const logLine = (over: Record<string, unknown>) => ({
      id: 1,
      logged_at: '2026-09-10T11:59:00Z',
      received_at: '2026-09-10T11:59:00Z',
      level: 'I',
      text: 'hello',
      dropped: 0,
      ...over,
    })
    const logReads = (spy: ReturnType<typeof mockApi>, id?: string) =>
      spy.mock.calls
        .map(([input]) => String(input))
        .filter((u) => u.includes('/logs') && (id === undefined || u.includes(id)))

    it('follows the implied board of a one-board fleet', async () => {
      const spy = mockApi([device()])
      renderDashboard()
      const section = await screen.findByTestId('device-log')
      expect(within(section).getByRole('heading', { name: 'Device log' })).toBeInTheDocument()
      await waitFor(() => expect(logReads(spy)).toEqual(['/v1/devices/a4cf12b3de90/logs?limit=200']))
    })

    it('asks for a pick with two boards, then reads the picked one', async () => {
      const B = 'b26a938324ab'
      const spy = mockApi([device(), device({ device_id: B })], () => ({
        [B]: [logLine({ text: 'from the second board' })],
      }))
      renderDashboard()
      expect(await screen.findByTestId('device-log-none')).toBeInTheDocument()
      expect(logReads(spy)).toEqual([])

      const row = (await screen.findAllByTestId('device-row'))[1]!
      await userEvent.click(within(row).getByRole('button', { name: B }))
      expect(await screen.findByText('from the second board')).toBeInTheDocument()
      expect(logReads(spy)).toEqual([`/v1/devices/${B}/logs?limit=200`])
    })

    it('re-reads on the board’s last_seen, not on a frame alone', async () => {
      let seen = '2026-09-10T11:59:30Z'
      let lines: unknown[] = [logLine({ id: 1, text: 'first' })]
      const spy = mockApi(
        () => [device({ last_seen: seen })],
        () => ({ a4cf12b3de90: lines }),
      )
      const { sources } = renderDashboard()
      await screen.findByText('first')
      expect(logReads(spy)).toHaveLength(1)

      const source = sources.mock.results[0]!.value as EventSourceLike
      const frame = () =>
        source.onmessage?.(
          new MessageEvent('message', {
            data: JSON.stringify({ v: 1, type: 'device.seen', device_id: 'a4cf12b3de90' }),
          }),
        )

      // A frame with an unchanged last_seen re-reads the fleet but not the log.
      frame()
      await waitFor(
        () => expect(spy.mock.calls.filter(([i]) => String(i) === '/v1/devices').length).toBeGreaterThan(1),
        { timeout: 2000 },
      )
      expect(logReads(spy)).toHaveLength(1)

      seen = '2026-09-10T11:59:55Z'
      lines = [logLine({ id: 2, text: 'second' }), ...lines]
      frame()
      expect(await screen.findByText('second', {}, { timeout: 2000 })).toBeInTheDocument()
      expect(logReads(spy)).toHaveLength(2)
    })
  })

  describe('pre-flight card', () => {
    const fakeFlasher: FlasherFactory = async () =>
      ({
        detect: async () => ({
          chipName: 'ESP32',
          description: 'ESP32-D0WD-V3',
          macAddress: 'A4:CF:12:B3:DE:90',
          flashSizeBytes: 4 * 1024 * 1024,
          features: [],
        }),
        write: async () => {},
        finish: async () => {},
        close: async () => {},
      }) as BoardFlasher

    async function detectOnDashboard(devices: DeviceSummary[]) {
      Object.defineProperty(navigator, 'serial', { value: {}, configurable: true })
      Object.defineProperty(window, 'isSecureContext', { value: true, configurable: true })
      mockApi(devices)
      const { sources } = renderDashboard(fakeFlasher)
      await screen.findByTestId('strip-board')
      await userEvent.click(screen.getByRole('button', { name: /select port and detect/i }))
      return { sources, card: await screen.findByTestId('preflight-card') }
    }

    it('is known, with the listed firmware, from the page fleet', async () => {
      const { sources, card } = await detectOnDashboard([device()])
      await waitFor(() => expect(card).toHaveAttribute('data-kind', 'known'))
      expect(card).toHaveTextContent('fw 1.4.2')
      expect(sources).toHaveBeenCalledTimes(1)
    })

    it('is new for an empty fleet', async () => {
      const { sources, card } = await detectOnDashboard([])
      await waitFor(() => expect(card).toHaveAttribute('data-kind', 'new'))
      expect(sources).toHaveBeenCalledTimes(1)
    })
  })

  describe('4-tab console navigation & uploaded builds catalog', () => {
    it('lists uploaded artifacts in the Uploaded builds catalog and switches tabs via CTAs', async () => {
      mockApi([])
      renderDashboard()

      expect(screen.getByTestId('tab-fleet')).toHaveAttribute('aria-pressed', 'true')
      expect(await screen.findByTestId('empty-onboarding')).toBeInTheDocument()

      await userEvent.click(screen.getByRole('button', { name: /upload firmware \.bin >/i }))
      expect(screen.getByTestId('tab-builds')).toHaveAttribute('aria-pressed', 'true')
      expect(screen.getByTestId('panel-builds')).toHaveClass('active')

      const catalog = screen.getByTestId('uploaded-builds')
      const rows = await within(catalog).findAllByTestId('uploaded-build-row')
      expect(rows).toHaveLength(1)
      expect(rows[0]).toHaveTextContent('esp32c6')
      expect(rows[0]).toHaveTextContent('1.5.0')

      await userEvent.click(within(catalog).getByRole('button', { name: /deploy in fleet >/i }))
      expect(screen.getByTestId('tab-fleet')).toHaveAttribute('aria-pressed', 'true')

      await userEvent.click(screen.getByRole('button', { name: /flash or enroll a board >/i }))
      expect(screen.getByTestId('tab-onboard')).toHaveAttribute('aria-pressed', 'true')
      expect(screen.getByTestId('flash-stepper')).toBeInTheDocument()
    })

    it('hydrates ContinuousDeploymentCard from /v1/projects and saves ci_webhook_header', async () => {
      let patchedBody: Record<string, unknown> | null = null
      vi.spyOn(globalThis, 'fetch').mockImplementation(async (input?: unknown, init?: RequestInit) => {
        const url = String(input)
        if (url === '/v1/projects' && (!init?.method || init.method === 'GET')) {
          return json({
            projects: [
              {
                id: '00000000-0000-4000-8000-000000000001',
                slug: 'default',
                name: 'Default',
                description: null,
                role: 'owner',
                repo_url: 'https://github.com/org/eink-fw',
                track_mode: 'branch',
                track_ref: 'main',
                auto_deploy_target: 'dev',
                ci_webhook_url: 'https://api.github.com/repos/org/eink-fw/dispatches',
                has_ci_webhook_header: true,
                secrets_rev: 0,
                otel_endpoint: null,
                has_otel_headers: false,
                created_at: '2026-10-09T10:00:00Z',
                updated_at: '2026-10-09T10:00:00Z',
              },
            ],
          })
        }
        if (url === '/v1/projects/default' && init?.method === 'PATCH') {
          patchedBody = JSON.parse(String(init.body)) as Record<string, unknown>
          return json({
            id: '00000000-0000-4000-8000-000000000001',
            slug: 'default',
            name: 'Default',
            description: null,
            role: 'owner',
            repo_url: patchedBody.repo_url ?? null,
            track_mode: patchedBody.track_mode ?? 'off',
            track_ref: patchedBody.track_ref ?? null,
            auto_deploy_target: patchedBody.auto_deploy_target ?? 'off',
            ci_webhook_url: patchedBody.ci_webhook_url ?? null,
            has_ci_webhook_header: true,
            secrets_rev: 0,
            otel_endpoint: null,
            has_otel_headers: false,
            ci_webhook_triggered: true,
            created_at: '2026-10-09T10:00:00Z',
            updated_at: '2026-10-09T10:00:00Z',
          })
        }
        if (url === '/v1/artifact') return json({ artifacts: [artifact] })
        if (url === '/v1/partition-profiles') return json({ profiles: [builtinProfile] })
        if (url.startsWith('/v1/devices')) return json({ devices: [] })
        if (url === '/v1/enrollment-tokens') return json({ tokens: [] })
        if (url === '/v1/agent/manifest') return json(agentManifest)
        return json({})
      })

      renderDashboard()
      const cdCard = screen.getByTestId('continuous-deployment')
      await waitFor(() =>
        expect(within(cdCard).getByLabelText('Git repository URL')).toHaveValue(
          'https://github.com/org/eink-fw',
        ),
      )
      expect(within(cdCard).getByLabelText('Track mode')).toHaveValue('branch')
      expect(within(cdCard).getByLabelText('Tracked ref')).toHaveValue('main')
      expect(within(cdCard).getByLabelText('CI build webhook URL')).toHaveValue(
        'https://api.github.com/repos/org/eink-fw/dispatches',
      )
      const headerInput = within(cdCard).getByLabelText('CI webhook Authorization header')
      expect(headerInput).toHaveAttribute('placeholder', '(configured — leave blank to keep)')

      await userEvent.type(headerInput, 'Bearer ghp_secret123')
      await userEvent.click(within(cdCard).getByRole('button', { name: /save & sync tracking/i }))

      await waitFor(() => expect(patchedBody).not.toBeNull())
      expect(patchedBody).toMatchObject({
        repo_url: 'https://github.com/org/eink-fw',
        track_mode: 'branch',
        track_ref: 'main',
        auto_deploy_target: 'dev',
        ci_webhook_url: 'https://api.github.com/repos/org/eink-fw/dispatches',
        ci_webhook_header: 'Bearer ghp_secret123',
      })
      expect(await screen.findByTestId('cd-status')).toHaveTextContent(
        /dispatched CI build webhook/i,
      )
    })

    it('supports cohort group selection for staged rollouts and device group assignment', async () => {
      let deployedPayload: Record<string, unknown> | null = null
      let updatedDevicePayload: Record<string, unknown> | null = null

      vi.spyOn(globalThis, 'fetch').mockImplementation(async (input?: unknown, init?: RequestInit) => {
        const url = String(input)
        if (url === '/v1/projects' && (!init?.method || init.method === 'GET')) {
          return json({
            projects: [
              {
                id: '00000000-0000-4000-8000-000000000001',
                slug: 'default',
                name: 'Default',
                description: null,
                role: 'owner',
                repo_url: null,
                track_mode: 'off',
                track_ref: null,
                auto_deploy_target: 'off',
                ci_webhook_url: null,
                has_ci_webhook_header: false,
                secrets_rev: 0,
                otel_endpoint: null,
                has_otel_headers: false,
                created_at: '2026-10-09T10:00:00Z',
                updated_at: '2026-10-09T10:00:00Z',
              },
            ],
          })
        }
        if (url.startsWith('/v1/groups')) {
          return json({
            groups: [
              {
                id: 'grp-canary',
                project_id: '00000000-0000-4000-8000-000000000001',
                name: 'canary',
                description: 'Canary ring',
                created_at: '2026-10-24T00:00:00Z',
                updated_at: '2026-10-24T00:00:00Z',
              },
            ],
          })
        }
        if (url === '/v1/devices') {
          return json({
            devices: [
              {
                device_id: 'a4cf12b3de90',
                name: 'Test Board',
                group_id: null,
                platform_type: 'esp32c6',
                fw_version: '1.4.2',
                agent_version: '0.4.5',
                link_type: 'wifi',
                ssid: 'lab',
                known_networks: 1,
                power_class: 'always_on',
                expected_wake_interval_s: null,
                parent_device_id: null,
                partition_layout: 'ab-4m-v1',
                ota_slot_size: 1966080,
                capabilities: ['ota', 'apply'],
                last_seen: '2026-10-24T02:00:00Z',
                enrolled_at: '2026-10-09T10:00:00Z',
                broker_provisioned_at: '2026-10-09T10:00:00Z',
                online: true,
                is_dev: true,
                stay_awake: false,
                deploy: null,
              },
            ],
            arrivals: [],
          })
        }
        if (url === '/v1/artifact') {
          return json({
            artifacts: [
              {
                target: 'esp32c6',
                version: '1.5.0',
                sha256: 'a'.repeat(64),
                size_bytes: 230_000,
                partition_layout: 'ab-4m-v1',
                created_at: '2026-10-09T10:00:00Z',
              },
            ],
          })
        }
        if (url.includes('/deploy') && init?.method === 'POST') {
          deployedPayload = JSON.parse(String(init.body))
          return json({
            project: 'default',
            version: '1.5.0',
            target_filter: 'dev',
            group_id: deployedPayload?.group_id ?? null,
            deployed: [],
            skipped: {},
          })
        }
        if (url.startsWith('/v1/devices/a4cf12b3de90') && init?.method === 'PATCH') {
          updatedDevicePayload = JSON.parse(String(init.body))
          return json({ device_id: 'a4cf12b3de90', ...updatedDevicePayload })
        }
        if (url === '/v1/partition-profiles') return json({ profiles: [] })
        if (url === '/v1/enrollment-tokens') return json({ tokens: [] })
        if (url === '/v1/agent/manifest') return json(agentManifest)
        return json({})
      })

      renderDashboard()

      // Device group selector in Fleet table row
      const groupSelect = await screen.findByTestId('device-group-select')
      expect(groupSelect).toBeInTheDocument()
      expect(groupSelect).toHaveValue('')
      await userEvent.selectOptions(groupSelect, 'grp-canary')
      await waitFor(() => expect(updatedDevicePayload).not.toBeNull())
      expect(updatedDevicePayload).toEqual({ group_id: 'grp-canary' })

      // Target group selector in Uploaded builds
      await userEvent.click(screen.getByTestId('tab-builds'))
      const targetGroupSelect = await screen.findByLabelText('Target group')
      expect(targetGroupSelect).toBeInTheDocument()
      await userEvent.selectOptions(targetGroupSelect, 'grp-canary')

      const deployDevBtn = screen.getByRole('button', { name: /deploy dev/i })
      await userEvent.click(deployDevBtn)

      await waitFor(() => expect(deployedPayload).not.toBeNull())
      expect(deployedPayload).toMatchObject({
        version: '1.5.0',
        target_filter: 'dev',
        apply: 'auto',
        group_id: 'grp-canary',
      })
    })

    it('renders provenance links, unsigned badge, per-row target group, skipped breakdown, webhook warning, topbar toggles, and inspector/dock panels', async () => {
      const deployPayloads: Array<Record<string, unknown>> = []

      vi.spyOn(globalThis, 'fetch').mockImplementation(async (input?: unknown, init?: RequestInit) => {
        const url = String(input)
        if (url === '/v1/projects' && (!init?.method || init.method === 'GET')) {
          return json({
            projects: [
              {
                id: '00000000-0000-4000-8000-000000000001',
                slug: 'default',
                name: 'Default',
                description: null,
                role: 'owner',
                repo_url: 'https://github.com/org/eink-fw',
                track_mode: 'branch',
                track_ref: 'main',
                auto_deploy_target: 'dev',
                ci_webhook_url: 'https://api.github.com/repos/org/eink-fw/dispatches',
                has_ci_webhook_header: true,
                secrets_rev: 0,
                otel_endpoint: null,
                has_otel_headers: false,
                created_at: '2026-10-09T10:00:00Z',
                updated_at: '2026-10-09T10:00:00Z',
              },
            ],
          })
        }
        if (url === '/v1/projects/default' && init?.method === 'PATCH') {
          const body = JSON.parse(String(init.body)) as Record<string, unknown>
          return json({
            id: '00000000-0000-4000-8000-000000000001',
            slug: 'default',
            name: 'Default',
            description: null,
            role: 'owner',
            repo_url: body.repo_url ?? null,
            track_mode: body.track_mode ?? 'off',
            track_ref: body.track_ref ?? null,
            auto_deploy_target: body.auto_deploy_target ?? 'off',
            ci_webhook_url: body.ci_webhook_url ?? null,
            has_ci_webhook_header: true,
            ci_webhook_triggered: false,
            created_at: '2026-10-09T10:00:00Z',
          })
        }
        if (url.startsWith('/v1/groups')) {
          return json({
            groups: [
              {
                id: 'grp-canary',
                project_id: '00000000-0000-4000-8000-000000000001',
                name: 'canary',
                description: 'Canary ring',
                created_at: '2026-10-24T00:00:00Z',
                updated_at: '2026-10-24T00:00:00Z',
              },
            ],
          })
        }
        if (url === '/v1/artifact') {
          return json({
            artifacts: [
              {
                target: 'esp32c6',
                version: '1.5.0',
                sha256: 'a'.repeat(64),
                size_bytes: 230_000,
                partition_layout: 'ab-4m-v1',
                created_at: '2026-10-09T10:00:00Z',
                sig: null,
                build_url: 'https://github.com/org/eink-fw/actions/runs/418',
                repo_url: 'https://github.com/org/eink-fw',
              },
              {
                target: 'esp32s3',
                version: '1.4.9',
                sha256: 'b'.repeat(64),
                size_bytes: 210_000,
                partition_layout: 'ab-4m-v1',
                created_at: '2026-10-08T10:00:00Z',
                sig: 'ecdsa-sig',
              },
            ],
          })
        }
        if (url.includes('/deploy') && init?.method === 'POST') {
          const payload = JSON.parse(String(init.body)) as Record<string, unknown>
          deployPayloads.push(payload)
          return json({
            project: 'default',
            version: payload.version,
            target_filter: payload.target_filter,
            group_id: payload.group_id ?? null,
            deployed: [],
            skipped: {
              'dev-1': 'no_matching_target',
              'dev-2': 'no_matching_target',
              'dev-3': 'offline',
            },
          })
        }
        if (url === '/v1/devices') return json({ devices: [device()], arrivals: [] })
        if (url === '/v1/partition-profiles') return json({ profiles: [] })
        if (url === '/v1/enrollment-tokens') return json({ tokens: [] })
        if (url === '/v1/agent/manifest') return json(agentManifest)
        return json({})
      })

      renderDashboard()

      // Topbar density & pit contrast toggles
      const rackBtn = screen.getByTestId('toggle-rack-density')
      const contrastBtn = screen.getByTestId('toggle-pit-contrast')
      await userEvent.click(rackBtn)
      expect(document.documentElement.getAttribute('data-density')).toBe('compact')
      await userEvent.click(contrastBtn)
      expect(document.documentElement.getAttribute('data-theme')).toBe('pit-contrast')

      // DeviceInspector on panel-fleet & PitDockCockpit on panel-onboard
      expect(screen.getByTestId('device-inspector')).toBeInTheDocument()
      expect(screen.getByTestId('pit-dock-cockpit')).toBeInTheDocument()

      // UploadedBuilds provenance links, unsigned badge, CLI snippet drawer & per-row group state
      await userEvent.click(screen.getByTestId('tab-builds'))
      expect(screen.getByTestId('cli-snippet-drawer')).toBeInTheDocument()
      expect(await screen.findByTestId('build-ci-link')).toHaveAttribute(
        'href',
        'https://github.com/org/eink-fw/actions/runs/418',
      )
      expect(screen.getByTestId('build-repo-link')).toHaveAttribute(
        'href',
        'https://github.com/org/eink-fw',
      )
      expect(screen.getByTestId('build-unsigned-badge')).toHaveTextContent('[! unsigned]')

      const buildRows = await screen.findAllByTestId('uploaded-build-row')
      expect(buildRows).toHaveLength(2)
      const row0Select = within(buildRows[0]!).getByLabelText('Target group')
      const row1Select = within(buildRows[1]!).getByLabelText('Target group')
      await userEvent.selectOptions(row0Select, 'grp-canary')
      expect(row0Select).toHaveValue('grp-canary')
      expect(row1Select).toHaveValue('')

      await userEvent.click(within(buildRows[1]!).getByRole('button', { name: /deploy dev/i }))
      await waitFor(() => expect(deployPayloads).toHaveLength(1))
      expect(deployPayloads[0]).not.toHaveProperty('group_id')
      expect(await screen.findByTestId('bulk-deploy-status')).toHaveTextContent(
        '2 no_matching_target, 1 offline',
      )

      // CD webhook warning when ci_webhook_triggered === false
      const cdCard = screen.getByTestId('continuous-deployment')
      await userEvent.click(within(cdCard).getByRole('button', { name: /save & sync tracking/i }))
      expect(await screen.findByTestId('cd-webhook-warning')).toHaveTextContent(
        /CI webhook dispatch.*did not succeed/i,
      )
    })

    it('requires confirmation before Deploy all or Cancel rollout and separates queued wave boards from skipped (UX-5, UX-6)', async () => {
      const deployCalls: Array<{ url: string; body: Record<string, unknown> }> = []

      vi.spyOn(globalThis, 'fetch').mockImplementation(async (input?: unknown, init?: RequestInit) => {
        const url = String(input)
        if (url === '/v1/artifact') {
          return json({
            artifacts: [
              {
                target: 'esp32c6',
                version: '1.5.0',
                sha256: 'a'.repeat(64),
                size_bytes: 230_000,
                partition_layout: 'ab-4m-v1',
                created_at: '2026-10-09T10:00:00Z',
                sig: 'ecdsa-sig',
              },
            ],
          })
        }
        if (url.endsWith('/deploy/cancel') && init?.method === 'POST') {
          const body = JSON.parse(String(init.body)) as Record<string, unknown>
          deployCalls.push({ url, body })
          return json({
            project: 'default',
            version: body.version,
            target_filter: 'all',
            group_id: null,
            cancelled: ['a4cf12b3de90'],
            skipped: {},
          })
        }
        if (url.includes('/deploy') && init?.method === 'POST') {
          const body = JSON.parse(String(init.body)) as Record<string, unknown>
          deployCalls.push({ url, body })
          return json({
            project: 'default',
            version: body.version,
            target_filter: body.target_filter,
            group_id: null,
            deployed: [{ cmd_id: 'c1', device_id: 'a4cf12b3de90', version: '1.5.0', apply: 'auto', reused: false }],
            skipped: {
              'dev-2': 'awaiting_canary_confirm',
              'dev-3': 'queued_next_wave',
              'dev-4': 'already_at_version',
            },
          })
        }
        if (url === '/v1/devices') return json({ devices: [device()], arrivals: [] })
        if (url === '/v1/partition-profiles') return json({ profiles: [] })
        if (url === '/v1/enrollment-tokens') return json({ tokens: [] })
        if (url === '/v1/agent/manifest') return json(agentManifest)
        return json({})
      })

      renderDashboard()
      await userEvent.click(screen.getByTestId('tab-builds'))

      expect(screen.getByTestId('copy-cli-snippet')).toBeInTheDocument()

      const row = (await screen.findAllByTestId('uploaded-build-row'))[0]!
      await userEvent.click(within(row).getByRole('button', { name: /^deploy all$/i }))
      expect(deployCalls).toHaveLength(0)
      expect(within(row).getByTestId('confirm-bulk-action')).toBeInTheDocument()

      // Dismiss confirmation
      await userEvent.click(within(row).getByTestId('cancel-bulk-action-btn'))
      expect(within(row).queryByTestId('confirm-bulk-action')).not.toBeInTheDocument()
      expect(deployCalls).toHaveLength(0)

      // Confirm Deploy all and verify queued vs skipped breakdown
      await userEvent.click(within(row).getByRole('button', { name: /^deploy all$/i }))
      await userEvent.click(within(row).getByTestId('confirm-deploy-all-btn'))
      await waitFor(() => expect(deployCalls).toHaveLength(1))
      expect(deployCalls[0]!.body).toMatchObject({ version: '1.5.0', target_filter: 'all' })
      expect(await screen.findByTestId('bulk-deploy-status')).toHaveTextContent(
        'Staged 1.5.0 to 1 all board(s) (2 queued for next wave: 1 awaiting_canary_confirm, 1 queued_next_wave; 1 skipped: 1 already_at_version).',
      )

      // Confirm Cancel rollout
      await userEvent.click(within(row).getByRole('button', { name: /cancel rollout/i }))
      expect(deployCalls).toHaveLength(1)
      await userEvent.click(within(row).getByTestId('confirm-cancel-rollout-btn'))
      await waitFor(() => expect(deployCalls).toHaveLength(2))
      expect(await screen.findByTestId('bulk-deploy-status')).toHaveTextContent(
        'Cancelled in-flight 1.5.0 deploy on 1 board(s).',
      )
    })

    it('rejects javascript: and other non-HTTP build_url and repo_url links (D-28)', async () => {
      vi.spyOn(globalThis, 'fetch').mockImplementation(async (input?: unknown) => {
        const url = String(input)
        if (url === '/v1/artifact') {
          return json({
            artifacts: [
              {
                target: 'esp32c6',
                version: '1.5.1',
                sha256: 'c'.repeat(64),
                size_bytes: 230_000,
                partition_layout: 'ab-4m-v1',
                created_at: '2026-10-09T10:00:00Z',
                build_url: 'javascript:alert(document.domain)',
                repo_url: 'javascript:alert(1)',
              },
              {
                target: 'esp32s3',
                version: '1.5.2',
                sha256: 'd'.repeat(64),
                size_bytes: 230_000,
                partition_layout: 'ab-4m-v1',
                created_at: '2026-10-09T11:00:00Z',
                build_url: 'data:text/html,<script>alert(1)</script>',
                repo_url: '/relative/repo',
              },
            ],
          })
        }
        if (url === '/v1/devices') return json({ devices: [device()], arrivals: [] })
        if (url === '/v1/partition-profiles') return json({ profiles: [] })
        if (url === '/v1/enrollment-tokens') return json({ tokens: [] })
        if (url === '/v1/agent/manifest') return json(agentManifest)
        if (url.startsWith('/v1/groups')) return json({ groups: [] })
        return json({})
      })

      renderDashboard()
      await userEvent.click(screen.getByTestId('tab-builds'))

      const catalog = screen.getByTestId('uploaded-builds')
      const rows = await within(catalog).findAllByTestId('uploaded-build-row')
      expect(rows).toHaveLength(2)
      expect(within(catalog).queryByTestId('build-ci-link')).not.toBeInTheDocument()
      expect(within(catalog).queryByTestId('build-repo-link')).not.toBeInTheDocument()

      const anchors = Array.from(catalog.querySelectorAll('a'))
      for (const anchor of anchors) {
        const href = anchor.getAttribute('href') ?? ''
        expect(href.toLowerCase()).not.toMatch(/^\s*(javascript|data|vbscript):/)
      }
    })

    it('auto-opens the Pit Dock drawer once when a dock board exists and allows closing it (D-16)', async () => {
      mockApi([device({ link_type: 'dock' })])
      renderDashboard()
      await userEvent.click(screen.getByTestId('tab-onboard'))

      const drawer = screen.getByTestId('pit-dock-drawer') as HTMLDetailsElement
      await waitFor(() => expect(drawer.open).toBe(true))

      await userEvent.click(within(drawer).getByText(/Offline Radio Lockout/i))
      await waitFor(() => expect(drawer.open).toBe(false))
    })

    it('resets armed UploadedBuilds confirmation on group change and propagates 401 on listGroups (FE-6)', async () => {
      const deployCalls: Array<Record<string, unknown>> = []
      vi.spyOn(globalThis, 'fetch').mockImplementation(async (input?: unknown, init?: RequestInit) => {
        const url = String(input)
        if (url === '/v1/artifact') {
          return json({
            artifacts: [
              {
                target: 'esp32c6',
                version: '1.5.0',
                sha256: 'a'.repeat(64),
                size_bytes: 200_000,
                partition_layout: 'ab-4m-v1',
                created_at: '2026-10-09T10:00:00Z',
              },
            ],
          })
        }
        if (url === '/v1/devices') return json({ devices: [device()], arrivals: [] })
        if (url === '/v1/partition-profiles') return json({ profiles: [] })
        if (url === '/v1/enrollment-tokens') return json({ tokens: [] })
        if (url === '/v1/agent/manifest') return json(agentManifest)
        if (url.startsWith('/v1/groups')) {
          return json({
            groups: [
              { id: 'g-canary', project_id: 'p1', name: 'canary', description: null, created_at: '', updated_at: '' },
              { id: 'g-prod', project_id: 'p1', name: 'prod', description: null, created_at: '', updated_at: '' },
            ],
          })
        }
        if (url === '/v1/projects/default/deploy' && init?.method === 'POST') {
          deployCalls.push(JSON.parse(String(init.body)) as Record<string, unknown>)
          return json({ deployed: [], skipped: {} }, 202)
        }
        return json({})
      })

      renderDashboard()
      await userEvent.click(screen.getByTestId('tab-builds'))
      const row = await within(screen.getByTestId('uploaded-builds')).findByTestId('uploaded-build-row')
      await userEvent.selectOptions(within(row).getByLabelText('Target group'), 'g-canary')
      await userEvent.click(within(row).getByRole('button', { name: /^deploy all$/i }))
      expect(within(row).getByTestId('confirm-deploy-all-btn')).toBeInTheDocument()

      // Changing target group invalidates the armed confirmation so stale g-canary cannot submit.
      await userEvent.selectOptions(within(row).getByLabelText('Target group'), 'g-prod')
      expect(within(row).queryByTestId('confirm-deploy-all-btn')).not.toBeInTheDocument()
      expect(deployCalls).toHaveLength(0)

      // 401 from listGroups expires session instead of being swallowed.
      vi.spyOn(globalThis, 'fetch').mockImplementation(async (input?: unknown) => {
        const url = String(input)
        if (url.startsWith('/v1/groups')) {
          return new Response(JSON.stringify({ detail: 'expired' }), {
            status: 401,
            headers: { 'content-type': 'application/json' },
          })
        }
        if (url === '/v1/devices') return json({ devices: [], arrivals: [] })
        if (url === '/v1/artifact') return json({ artifacts: [] })
        if (url === '/v1/partition-profiles') return json({ profiles: [] })
        if (url === '/v1/enrollment-tokens') return json({ tokens: [] })
        if (url === '/v1/agent/manifest') return json(agentManifest)
        return json({})
      })
      const expire401 = vi.fn()
      render(
        <Dashboard
          me={{ token_id: 't', subject: 'admin' } as never}
          expire={expire401}
          signOut={vi.fn()}
          health={health}
          ui={ui}
          createEventSource={vi.fn(
            (): EventSourceLike => ({
              readyState: 0,
              close: () => {},
              onopen: null,
              onmessage: null,
              onerror: null,
            }),
          )}
        />,
      )
      await waitFor(() => expect(expire401).toHaveBeenCalled())
    })

    it('resets PitDockCockpit selected board when switching projects or device lists (FE-6)', async () => {
      const dockSyncSpy = vi.spyOn(api, 'dockSync').mockResolvedValue({
        device_id: 'bbbb00000002',
        link_type: 'dock',
        fw_version: '2.0.0',
        statuses_recorded: 0,
        telemetry_batches_recorded: 0,
        log_batches_recorded: 0,
        device: device({ device_id: 'bbbb00000002' }),
      })
      const boardA1 = device({ device_id: 'aaaa00000001', name: 'alpha-1', link_type: 'dock' })
      const boardA2 = device({ device_id: 'aaaa00000002', name: 'alpha-2', link_type: 'dock' })
      const boardB1 = device({ device_id: 'bbbb00000002', name: 'beta-1', link_type: 'dock' })

      const { PitDockCockpit } = await import('./PitDockCockpit')
      const { rerender } = render(
        <PitDockCockpit devices={[boardA1, boardA2]} project="alpha" />,
      )
      await userEvent.selectOptions(screen.getByTestId('dock-device-select'), 'aaaa00000002')
      expect(screen.getByTestId('dock-device-select')).toHaveValue('aaaa00000002')

      rerender(<PitDockCockpit devices={[boardB1]} project="beta" />)
      expect(screen.getByTestId('dock-device-select')).toHaveValue('bbbb00000002')

      await userEvent.click(screen.getByTestId('dock-generate-sample'))
      await userEvent.click(screen.getByTestId('dock-sync-submit'))
      await waitFor(() => expect(dockSyncSpy).toHaveBeenCalledWith('bbbb00000002', expect.any(Object)))
    })

    it('refreshes Dashboard groups list when a group is created in Access (FE-6)', async () => {
      let groupListCalls = 0
      const groupsData: Array<Record<string, unknown>> = []
      vi.spyOn(globalThis, 'fetch').mockImplementation(async (input?: unknown, init?: RequestInit) => {
        const url = String(input)
        const method = init?.method ?? 'GET'
        if (url === '/v1/devices') return json({ devices: [device()], arrivals: [] })
        if (url === '/v1/artifact') return json({ artifacts: [] })
        if (url === '/v1/partition-profiles') return json({ profiles: [] })
        if (url === '/v1/enrollment-tokens') return json({ tokens: [] })
        if (url === '/v1/agent/manifest') return json(agentManifest)
        if (url === '/v1/projects' && method === 'GET') {
          return json({ projects: [{ id: '1', slug: 'default', name: 'Default', role: 'owner' }] })
        }
        if (url === '/v1/projects/default/members' && method === 'GET') return json({ members: [] })
        if (url === '/v1/auth/tokens' && method === 'GET') return json({ tokens: [] })
        if (url === '/v1/projects/default/secrets' && method === 'GET') {
          return json({ secrets_rev: 0, secrets: [] })
        }
        if (url === '/v1/users' && method === 'GET') return json({ users: [] })
        if (url.startsWith('/v1/groups') && method === 'GET') {
          groupListCalls += 1
          return json({ groups: [...groupsData] })
        }
        if (url.startsWith('/v1/groups') && method === 'POST') {
          groupsData.push({
            id: 'g-new',
            project_id: '1',
            name: 'staging',
            description: null,
            created_at: '',
            updated_at: '',
          })
          return json(groupsData[0], 201)
        }
        return json({})
      })

      render(
        <Dashboard
          me={
            {
              token_id: 't',
              subject: 'admin',
              is_superadmin: true,
              projects: [{ id: '1', slug: 'default', name: 'Default', role: 'owner' }],
            } as never
          }
          expire={vi.fn()}
          signOut={vi.fn()}
          health={health}
          ui={ui}
          createEventSource={vi.fn(
            (): EventSourceLike => ({
              readyState: 0,
              close: () => {},
              onopen: null,
              onmessage: null,
              onerror: null,
            }),
          )}
        />,
      )
      await waitFor(() => expect(groupListCalls).toBeGreaterThanOrEqual(1))
      const callsBefore = groupListCalls

      await userEvent.click(screen.getByTestId('tab-access'))
      const nameInput = await screen.findByLabelText('Group name')
      await userEvent.type(nameInput, 'staging')
      await userEvent.click(screen.getByRole('button', { name: 'Create group' }))

      await waitFor(() => expect(groupListCalls).toBeGreaterThan(callsBefore + 1))
    })
  })
})
