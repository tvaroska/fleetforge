// The flashing engine: every rule about what may be written to a board, and in what order.
//
// No DOM API and no esptool-js — the port lives behind the `BoardFlasher` port
// (`flasher.ts`), so all of this runs in jsdom against a fake. Five rules shape it, and
// each one is a board that would otherwise be bricked, mis-flashed or silently inert:
//
// - **Every address comes from the manifest.** `builds[].parts[].offset` and
//   `config_partition.offset`, never a constant: the bootloader is at 0x1000 on ESP32
//   and 0x0 on the RISC-V parts, and a hardcoded offset flashes cleanly and never boots.
//   `planWrite` is the only place a `FlashPart` is constructed, and `flash.test.tsx`
//   asserts the addresses against the manifest fixture.
// - **Nothing is written that has not been checked.** Chip family, flash size, the
//   presence of a config partition, and the sha256 + length of every downloaded part —
//   all before a single byte goes to the chip.
// - **The enrollment token is minted LAST and revoked on failure.** It is single-use and
//   it is a fleet-join credential: minting it before the checks means every failed
//   attempt spends one, and leaving a live one baked into a half-flashed board means an
//   orphan credential nobody is tracking. The plaintext lives in a local variable for the
//   length of one call — never in React state, never in the log, never in the DOM.
// - **The port is always released.** `close()` in a `finally`, whatever happened.
// - **The flasher erases nothing.** `writeFlash` erases the sectors it writes and not one
//   byte more. NVS is off limits: the cached RF calibration lives there, in IDF's `phy`
//   namespace, and a board that loses it re-runs the cold full calibration — the largest
//   current draw in startup — on every boot. Clearing the stored broker credential is the
//   AGENT's job: `ff_store_sync_token` erases the `ff` namespace when the `ff_cfg` token
//   changes, which this flasher guarantees on every flash because it mints a fresh one.
//   `assertLeavesNvsAlone` below is the guard. S0-fw-4; `agent/main/ff_store.c`.

import { useCallback, useRef, useState } from 'react'
import {
  ApiError,
  api,
  type AgentBuildInfo,
  type AgentManifest,
  type AgentPartInfo,
} from './api'
import { buildFfCfgFields, encodeFfCfg, validateFfCfg, type FlashConfigInput } from './ffcfg'
import { describeWriteFailure, type FlashFailure } from './flashFailure'
import type {
  BoardFlasher,
  ChipInfo,
  FlashPart,
  FlasherFactory,
  SecureBootOptIn,
} from './flasher'
import { findPartition, parsePartitionTable } from './partitionTable'
import {
  assertSecureBootFlashAllowed,
  defaultFlasherFactory,
  explainFlashError,
  isSecureBootV2Bundle,
} from './flasher'

export type Phase = 'idle' | 'connecting' | 'detected' | 'flashing' | 'done' | 'error'

/** The esptool log panel is capped: a full flash emits a line per block. */
export const MAX_LOG_LINES = 200

export type FlashProgress = {
  /** 0-based index into the write plan. */
  partIndex: number
  partCount: number
  label: string
  /** COMPRESSED bytes — esptool-js reports the wire size, not `part.size`. */
  written: number
  total: number
}

export type FlashRequest = {
  config: FlashConfigInput
  baudRate: number
  groupId?: string | null
  secureBoot?: SecureBootOptIn
}

/**
 * The build whose `chip_family` is the chip on the desk.
 *
 * `chip_family` is exactly `ESPLoader.chip.CHIP_NAME` on both sides, so this is `===` and
 * not a translation table. Flashing an ESP32-S3 bundle to an ESP32-C3 produces a board
 * that erases cleanly and never boots.
 *
 * When more than one layout exists for a chip, refuses to guess: the flasher cannot
 * currently choose between them, and flashing the wrong partition table is not fixable by
 * OTA. A UI selector is needed (S0-infra-7).
 */
export function selectBuild(manifest: AgentManifest, chip: ChipInfo): AgentBuildInfo {
  const candidates = manifest.builds.filter((candidate) => candidate.chip_family === chip.chipName)
  if (candidates.length === 0) {
    const available = manifest.builds.map((b) => `${b.target} (${b.chip_family})`).join(', ')
    throw new Error(
      `no agent bundle for ${chip.chipName}. Available: ${available || 'none'} — ` +
        'build one with `just agent-build <target>`.',
    )
  }
  if (candidates.length > 1) {
    const layouts = candidates.map((b) => b.partition_layout).join(', ')
    throw new Error(
      `this server has ${candidates.length} agent bundles for ${chip.chipName} (layouts ${layouts}) ` +
        'and the console cannot tell which partition layout this board should get. Nothing was written.',
    )
  }
  return candidates[0]
}

/** The highest byte the write plan will touch: every part, plus the config partition. */
export function requiredFlashBytes(build: AgentBuildInfo): number {
  const ends = build.parts.map((part) => part.offset + part.size)
  if (build.config_partition != null) {
    ends.push(build.config_partition.offset + build.config_partition.size)
  }
  return Math.max(0, ...ends)
}

/**
 * Everything that must be true before a single byte is written.
 *
 * The flash-size check is ours to do: `flashSize: 'keep'` (see `esptoolFlasher.ts`) makes
 * esptool-js skip its own "doesn't fit in the available flash" guard, and a 2 MB board
 * given the 4 MB A/B layout becomes a mystery boot loop rather than a clean refusal.
 * The bound is DERIVED from the manifest — never `4 MB`, never `ab-4m-v1`.
 */
export function checkFlashable(build: AgentBuildInfo, chip: ChipInfo): void {
  if (build.config_partition == null) {
    throw new Error(
      `the ${build.target} bundle has no ff_cfg partition, so this board would have nowhere ` +
        'to read its server, network and enrollment token from — rebuild it with ' +
        '`just agent-build ' +
        build.target +
        '`.',
    )
  }
  const required = requiredFlashBytes(build)
  if (chip.flashSizeBytes < required) {
    throw new Error(
      `this board reports ${formatBytes(chip.flashSizeBytes)} of flash and the ` +
        `${build.partition_layout} layout needs ${formatBytes(required)}. Nothing was written.`,
    )
  }
}

/** MB with no decimals — flash sizes are always powers of two megabytes. */
export function formatBytes(bytes: number): string {
  return `${Math.round((bytes / (1024 * 1024)) * 10) / 10} MB`
}

/**
 * The manifest's parts plus the config blob, ascending by offset.
 *
 * Ascending because that is the order a flash write wants and the order a human reads a
 * memory map in; esptool-js does not require it, but a plan that is not sorted makes the
 * progress display jump around the address space.
 */
export function planWrite(
  build: AgentBuildInfo,
  downloaded: Map<string, Uint8Array>,
  config: Uint8Array,
): FlashPart[] {
  if (build.config_partition == null) {
    throw new Error('planWrite called for a bundle with no config partition')
  }
  const parts: FlashPart[] = build.parts.map((part) => {
    const data = downloaded.get(part.name)
    if (data === undefined) {
      throw new Error(`the ${part.name} image was not downloaded`)
    }
    return { label: part.name, address: part.offset, data }
  })
  parts.push({
    label: build.config_partition.label,
    address: build.config_partition.offset,
    data: config,
  })
  assertLeavesNvsAlone(parts, downloaded)
  return parts.sort((a, b) => a.address - b.address)
}

/** esptool erases in 4 KB sectors, so a write is only as precise as a sector boundary. */
const FLASH_SECTOR_SIZE = 0x1000

/**
 * Refuse any plan that would write into `nvs`. S0-fw-4, and it is a guard, not a
 * formality: the whole defect this replaces was a write aimed at this partition, and the
 * cost of it landing again is a fleet that can never cache an RF calibration — the
 * calibration is in NVS, in IDF's `phy` namespace, not in `phy_init` (which our build
 * leaves empty). Clearing the broker credential is `ff_store_sync_token`'s job now.
 *
 * Ranges are rounded out to 4 KB sectors because that is the granularity esptool erases
 * at: a part whose tail shares a sector with `nvs`'s first sector still erases it.
 * The offset is READ from the table being written, never a constant — `nvs` is at 0x9000
 * under `ab-4m-v1` and need not be under the next layout. A table with no `nvs` entry is
 * not this guard's business, so it passes.
 */
function assertLeavesNvsAlone(parts: FlashPart[], downloaded: Map<string, Uint8Array>): void {
  const table = downloaded.get('partition-table')
  if (table === undefined) {
    throw new Error('the partition-table image was not downloaded')
  }
  const nvs = findPartition(parsePartitionTable(table), 'nvs')
  if (nvs === null) return

  const floor = (value: number): number => Math.floor(value / FLASH_SECTOR_SIZE) * FLASH_SECTOR_SIZE
  const ceil = (value: number): number => Math.ceil(value / FLASH_SECTOR_SIZE) * FLASH_SECTOR_SIZE
  const nvsStart = floor(nvs.offset)
  const nvsEnd = ceil(nvs.offset + nvs.size)

  for (const part of parts) {
    const start = floor(part.address)
    const end = ceil(part.address + part.data.length)
    if (start < nvsEnd && nvsStart < end) {
      throw new Error(
        `the write plan puts '${part.label}' at 0x${part.address.toString(16)} inside the nvs ` +
          `partition (0x${nvs.offset.toString(16)}, ${nvs.size} bytes). Nothing was written: ` +
          'erasing nvs destroys the cached RF calibration, and clearing the broker credential ' +
          'is the agent’s job (S0-fw-4).',
      )
    }
  }
}

/** Lowercase hex sha256, to compare against the manifest's. */
export async function sha256Hex(bytes: Uint8Array): Promise<string> {
  // Re-wrapped rather than cast: `Uint8Array` is declared over `ArrayBufferLike`, which
  // includes `SharedArrayBuffer`, and `crypto.subtle.digest` accepts neither that nor a
  // view onto one. `fetch` never produces one, so this is a narrowing, not a conversion.
  const digest = await crypto.subtle.digest('SHA-256', new Uint8Array(bytes))
  return Array.from(new Uint8Array(digest))
    .map((byte) => byte.toString(16).padStart(2, '0'))
    .join('')
}

/**
 * What the board will call itself: the eFuse MAC, lowercased, colons stripped.
 *
 * A PREDICTION and labelled as one in the UI. The agent reads
 * `esp_read_mac(ESP_MAC_EFUSE_FACTORY)` (`agent/main/ff_identity.c`), which is the same
 * value on a stock board — but the dashboard cannot promise it, and on QEMU it is all
 * zeros for every emulated board.
 */
export function predictDeviceId(chip: ChipInfo): string | null {
  if (chip.macAddress === null) return null
  const id = chip.macAddress.replace(/[^0-9a-fA-F]/g, '').toLowerCase()
  return /^[0-9a-f]{12}$/.test(id) ? id : null
}

export type FlashBoardState = {
  phase: Phase
  /** A human-readable "what is happening right now", shown next to the phase. */
  step: string
  chip: ChipInfo | null
  build: AgentBuildInfo | null
  error: string | null
  /**
   * Set only when `flasher.write` itself threw (R2b-fe-3): the plain cause, what to try
   * first, and whether the baud should drop. Failures before the write keep `error` alone.
   */
  failure: FlashFailure | null
  log: string[]
  progress: FlashProgress | null
  /** Set once a flash succeeds, so the done panel can point at the fleet table. */
  flashedDeviceId: string | null
  busy: boolean
  /** Must be called straight from a click handler — it asks for the port. */
  connect: (baudRate: number) => Promise<void>
  flash: (request: FlashRequest) => Promise<void>
  /**
   * Re-acquire the port and flash again, in one click. S0-fe-6.
   *
   * A spent token, a refused credential and a parked agent are all only fixable by writing
   * a fresh `ff_cfg`, and the operator should not have to walk back up the page to "Select
   * port and detect" → "Flash this board". Must be called straight from a click handler,
   * for the same reason `connect` must.
   */
  reflash: (request: FlashRequest) => Promise<void>
  /** Back to "select a port", keeping the form as the operator filled it in. */
  reset: () => void
}

export type UseFlashBoardOptions = {
  onSessionExpired: () => void
  /** Injected by tests only: jsdom has no `navigator.serial` (see `flasher.ts`). */
  createFlasher?: FlasherFactory
  project?: string
}

export function useFlashBoard({
  onSessionExpired,
  createFlasher,
  project,
}: UseFlashBoardOptions): FlashBoardState {
  const [phase, setPhase] = useState<Phase>('idle')
  const [step, setStep] = useState('')
  const [chip, setChip] = useState<ChipInfo | null>(null)
  const [build, setBuild] = useState<AgentBuildInfo | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [failure, setFailure] = useState<FlashFailure | null>(null)
  const [log, setLog] = useState<string[]>([])
  const [progress, setProgress] = useState<FlashProgress | null>(null)
  const [flashedDeviceId, setFlashedDeviceId] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  // Refs, for the same reason as `fleet.ts`: the callbacks below must not be rebuilt on
  // every parent render, and the connected flasher outlives the call that created it.
  const factoryRef = useRef<FlasherFactory>(createFlasher ?? defaultFlasherFactory)
  factoryRef.current = createFlasher ?? defaultFlasherFactory
  const expiredRef = useRef(onSessionExpired)
  expiredRef.current = onSessionExpired
  const flasherRef = useRef<BoardFlasher | null>(null)
  /**
   * The detected chip, readable synchronously. S0-fe-6.
   *
   * `flash()` used to read the `chip` STATE, which is invisible to a callback that has
   * just called `connect()` in the same tick — so `reflash` would have selected the bundle
   * for whatever board was on the desk last time, and flashing an S3 bundle to a C3 is a
   * board that erases cleanly and never boots. `setChip` stays: the view renders from it.
   */
  const chipRef = useRef<ChipInfo | null>(null)
  /**
   * Write failures per board, this tab only (R2b-fe-3). In memory on purpose: no
   * `localStorage`/`sessionStorage` anywhere in this feature (`FlashBoard.tsx` header).
   * Keyed by predicted device id, or the chip name when no MAC was read.
   */
  const writeFailuresRef = useRef(new Map<string, number>())

  const appendLog = useCallback((line: string) => {
    setLog((lines) => {
      const next = [...lines, line]
      return next.length > MAX_LOG_LINES ? next.slice(next.length - MAX_LOG_LINES) : next
    })
  }, [])

  // A dead cookie bounces to the login screen rather than rendering as a page error —
  // the rule `EnrollBoard` and `fleet.ts` already follow. Returns the message to show,
  // or null when the session gate has taken over.
  //
  // `explainFlashError` runs HERE and not only inside the adapter: the commonest failure
  // of all is `requestPort()` rejecting because the operator dismissed the chooser, and
  // that one is thrown before an adapter object exists. Untranslated it reads "Failed to
  // execute 'requestPort' on 'Serial': No port selected by the user." — which sounds like
  // a fault. It is not: it is "No board selected."
  const handle = useCallback((err: unknown): string | null => {
    if (err instanceof ApiError && err.isUnauthorized) {
      expiredRef.current()
      return null
    }
    if (err instanceof ApiError) return err.message
    const explained = explainFlashError(err)
    return explained === '' ? 'flashing failed' : explained
  }, [])

  const reset = useCallback(() => {
    const flasher = flasherRef.current
    flasherRef.current = null
    void flasher?.close()
    setPhase('idle')
    setStep('')
    chipRef.current = null
    setChip(null)
    setBuild(null)
    setError(null)
    setFailure(null)
    setProgress(null)
    setLog([])
  }, [])

  const connect = useCallback(
    async (baudRate: number) => {
      setBusy(true)
      setError(null)
      setFailure(null)
      setProgress(null)
      setFlashedDeviceId(null)
      setPhase('connecting')
      setStep('Waiting for a port…')
      // Any previous port must go before a second one is opened.
      const previous = flasherRef.current
      flasherRef.current = null
      if (previous !== null) await previous.close()
      try {
        const flasher = await factoryRef.current({ baudRate, onLog: appendLog })
        flasherRef.current = flasher
        setStep('Detecting the chip…')
        const detected = await flasher.detect()
        chipRef.current = detected
        setChip(detected)
        setPhase('detected')
        setStep('')
      } catch (err) {
        const flasher = flasherRef.current
        flasherRef.current = null
        await flasher?.close()
        // A failed acquire leaves no board on the desk, so nothing may be flashed to one.
        chipRef.current = null
        setPhase('idle')
        setStep('')
        // Cancelling the chooser is not an error state — the page must stay usable and a
        // second click must open it again. `explainFlashError` turns Chromium's
        // NotFoundError into "No board selected."
        const message = handle(err)
        if (message !== null) setError(message)
      } finally {
        setBusy(false)
      }
    },
    [appendLog, handle],
  )

  const flash = useCallback(
    async (request: FlashRequest) => {
      const flasher = flasherRef.current
      // The ref, not the state: `reflash` calls `connect()` and then this in the same
      // tick, and the state has not re-rendered yet. See `chipRef`.
      const detected = chipRef.current
      if (flasher === null || detected === null) {
        setError('Select a port and detect the board first.')
        return
      }

      setBusy(true)
      setError(null)
      setFailure(null)
      setProgress(null)
      setPhase('flashing')

      // The plaintext token lives HERE and nowhere else: a local `const` for the length
      // of this call. Not React state (it would survive in a fiber and in devtools), not
      // the log, not the DOM. `tokenId` is not a secret and may be shown.
      let tokenId: string | null = null
      let minted = false
      // R2b-fe-3: only a throw from `flasher.write` itself becomes a `failure`, and the last
      // progress report says which part it died in. `plan` is hoisted so `catch` can read it.
      const boardKey = predictDeviceId(detected) ?? detected.chipName
      let plan: FlashPart[] = []
      let writing = false
      let lastPart: number | null = null

      try {
        // Validate before anything is minted or downloaded — the ordering rule
        // `POST /v1/enroll`, the simulator and `ff_cfg.py` all follow.
        setStep('Checking the configuration…')
        const fields = buildFfCfgFields(request.config)
        validateFfCfg(fields)

        // Check manifest compatibility against the detected chip before downloading.
        setStep('Reading the agent manifest…')
        const manifest = await api.agentManifest()
        const selected = selectBuild(manifest, detected)
        checkFlashable(selected, detected)
        assertSecureBootFlashAllowed({
          ...(request.secureBoot ?? {}),
          build: selected,
          chip: detected,
        })
        setBuild(selected)

        // Download and verify every part BEFORE minting so a garbled download costs no token.
        const downloaded = new Map<string, Uint8Array>()
        for (const part of selected.parts) {
          setStep(`Downloading ${part.name}…`)
          const bytes = await api.agentPart(selected.target, part.name, selected.partition_layout)
          await verifyPart(part, bytes)
          downloaded.set(part.name, bytes)
        }

        if (isSecureBootV2Bundle({ ...(request.secureBoot ?? {}), build: selected })) {
          assertSecureBootFlashAllowed({
            ...(request.secureBoot ?? {}),
            build: selected,
            chip: detected,
            parts: selected.parts.map((part) => ({
              label: part.name,
              address: part.offset,
              data: downloaded.get(part.name) ?? new Uint8Array(0),
            })),
          })
        }

        // Mint last: single-use credential only once every check and part download succeeded.
        setStep('Minting an enrollment token…')
        const groupId = request.groupId ?? null
        const issued = await (project
          ? api.issueEnrollmentToken(groupId, project)
          : api.issueEnrollmentToken(groupId))
        tokenId = issued.id
        minted = true

        const config = encodeFfCfg({ ...fields, token: issued.token })
        plan = planWrite(selected, downloaded, config)

        setStep('Writing…')
        writing = true
        await flasher.write(plan, {
          onProgress: (partIndex, written, total) => {
            lastPart = partIndex
            setProgress({
              partIndex,
              partCount: plan.length,
              label: plan[partIndex]?.label ?? `part ${partIndex + 1}`,
              written,
              total,
            })
          },
          secureBoot: {
            ...(request.secureBoot ?? {}),
            build: selected,
            chip: detected,
          },
        })
        writing = false

        setStep('Resetting the board…')
        await flasher.finish()
        flasherRef.current = null
        writeFailuresRef.current.delete(boardKey)
        setFlashedDeviceId(predictDeviceId(detected))
        setPhase('done')
        setStep('')
      } catch (err) {
        // R2b-fe-3: a throw from the write itself keeps esptool's own words. The
        // connect-time translation ("Hold BOOT while plugging it in") is wrong mid-write —
        // the board is already in the stub loader — and the card says the plain cause.
        const message =
          writing && !(err instanceof ApiError) ? rawErrorText(err) : handle(err)
        let text = message
        if (minted && tokenId !== null) {
          // An orphan live token is a fleet-join credential nobody is tracking, and a
          // half-flashed board has to be re-flashed anyway. Best effort, and say what
          // happened either way — the token ID is not a secret, the plaintext is.
          try {
            await api.revokeEnrollmentToken(tokenId)
            if (text !== null) text += ` — the enrollment token was revoked; retrying mints a new one.`
          } catch {
            if (text !== null) {
              text +=
                ` — the enrollment token could not be revoked. Revoke ${tokenId} from the` +
                ' list below; it is still live.'
            }
          }
        }
        if (text !== null) setError(text)
        // A 401 (`handle` returned null) bounced to the login gate: no card for it.
        if (writing && text !== null && !(err instanceof ApiError)) {
          const attempt = (writeFailuresRef.current.get(boardKey) ?? 0) + 1
          writeFailuresRef.current.set(boardKey, attempt)
          const part = lastPart === null ? undefined : plan[lastPart]
          setFailure(
            describeWriteFailure(err, {
              attempt,
              baudRate: request.baudRate,
              part: part?.label ?? null,
              address: part?.address ?? null,
            }),
          )
        }
        setPhase('error')
        setStep('')
      } finally {
        // Always release the port, whatever happened. `close()` is idempotent, so the
        // successful path's `finish()` having already closed it is fine.
        await flasherRef.current?.close()
        flasherRef.current = null
        setBusy(false)
      }
    },
    [handle, project],
  )

  /**
   * Re-acquire the port and flash again, in one click. S0-fe-6.
   *
   * No duplication of the flash body and no new error surface: `connect()` reports its own
   * failure (including a dismissed chooser), so a failed acquire simply stops here, and
   * the mint-last / revoke-on-failure discipline in `flash()` is inherited unchanged.
   */
  const reflash = useCallback(
    async (request: FlashRequest) => {
      await connect(request.baudRate)
      if (flasherRef.current === null || chipRef.current === null) return
      await flash(request)
    },
    [connect, flash],
  )

  return {
    phase,
    step,
    chip,
    build,
    error,
    failure,
    log,
    progress,
    flashedDeviceId,
    busy,
    connect,
    flash,
    reflash,
    reset,
  }
}

/** An error's own message, read without `instanceof` (see `explainFlashError`). */
function rawErrorText(error: unknown): string {
  const fault = (error ?? {}) as { message?: unknown }
  const message = typeof fault.message === 'string' ? fault.message : String(error)
  return message === '' ? 'flashing failed' : message
}

/** Length + sha256 against the manifest. Anything else is a corrupt image on a board. */
async function verifyPart(part: AgentPartInfo, bytes: Uint8Array): Promise<void> {
  if (bytes.length !== part.size) {
    throw new Error(
      `the ${part.name} image is ${bytes.length} bytes, not the ${part.size} the manifest ` +
        'declares — the download was truncated. Nothing was written.',
    )
  }
  const digest = await sha256Hex(bytes)
  if (digest !== part.sha256) {
    throw new Error(
      `the ${part.name} image does not match its manifest sha256 — the download was ` +
        'corrupted. Nothing was written.',
    )
  }
}
