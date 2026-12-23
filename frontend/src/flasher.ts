// The Port, Adapter and Contract boundary between "what flashing a board means" and
// "esptool-js over Web Serial".
//
// Same idiom and the same reason as `EventSourceFactory` in `fleet.ts`: jsdom has no
// `navigator.serial` at all, so the engine has to take its flasher as an argument rather
// than reach for a global. Everything here is structural — a test double needs no DOM,
// and the real adapter satisfies these types without a cast.
//
// **Nothing in this file imports esptool-js.** `src/esptoolFlasher.ts` is the only file
// in the app that does, and the only one that touches `navigator.serial`.

export type ChipInfo = {
  /** `ESPLoader.chip.CHIP_NAME`, which is EXACTLY the manifest's `chip_family`. */
  chipName: string
  /** `ESPLoader.main()`'s return value — chip name plus revision, for display. */
  description: string
  /** `aa:bb:cc:dd:ee:ff`, or null if the ROM would not say. */
  macAddress: string | null
  /** From `detectFlashSize()`. The check that stops a 2 MB board getting an A/B layout. */
  flashSizeBytes: number
  features: string[]
  /** Optional chip major revision when supplied by caller/test. */
  chipRevision?: number | null
}

/** One write: bytes at an address that came out of the manifest, never out of a constant. */
export type FlashPart = { label: string; address: number; data: Uint8Array }

export class EfuseSafeguardError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'EfuseSafeguardError'
  }
}

export type SecureBootOptIn = {
  allowSecureBootV2?: boolean
  confirmNewBoardEfuseBurn?: boolean
  confirmSignedImages?: boolean
  isExistingEnrollment?: boolean
  signedBootloaderVerified?: boolean
}

export type SecureBootBuildDescriptor = {
  target?: string
  partition_layout?: string
  secure_boot_v2?: boolean
  parts?: Array<{ name: string; offset: number }>
}

export type SecureBootCheckInput = SecureBootOptIn & {
  secureBootV2?: boolean
  build?: SecureBootBuildDescriptor | null
  chip?: Pick<ChipInfo, 'chipName' | 'description' | 'chipRevision'> | null
  parts?: FlashPart[]
  eraseAll?: boolean
}

const SB2_LAYOUT_ID = 'ab-4m-sb2-v1'
const ARDUINO_LAYOUT_ID = 'ab-4m-arduino-v1'
const SB2_PT_MIN_OFFSET = 0x10000
const SB2_SECTOR_BYTES = 4096

export function hasSecureBootV2SignatureBlock(bytes: Uint8Array): boolean {
  if (bytes.length < SB2_SECTOR_BYTES * 2 || bytes.length % SB2_SECTOR_BYTES !== 0) {
    return false
  }
  const sigOffset = bytes.length - SB2_SECTOR_BYTES
  return bytes[sigOffset] === 0xe7 && bytes[sigOffset + 1] === 0x02
}

export function parseChipMajorRevision(
  chip: Pick<ChipInfo, 'description' | 'chipRevision'>,
): number | null {
  if (typeof chip.chipRevision === 'number' && Number.isFinite(chip.chipRevision)) {
    return Math.floor(chip.chipRevision)
  }
  const match = /\(revision\s+v?(\d+)(?:\.\d+)?\)/i.exec(chip.description)
  return match ? Number.parseInt(match[1], 10) : null
}

export function isSecureBootV2Bundle(input: SecureBootCheckInput): boolean {
  if (input.secureBootV2 === true || input.build?.secure_boot_v2 === true) {
    return true
  }
  if (input.build?.partition_layout === SB2_LAYOUT_ID) {
    return true
  }
  if (input.build?.partition_layout === ARDUINO_LAYOUT_ID) {
    return false
  }
  const manifestPt = input.build?.parts?.find((part) => part.name === 'partition-table')
  if (manifestPt !== undefined && manifestPt.offset >= SB2_PT_MIN_OFFSET) {
    return true
  }
  const writePt = input.parts?.find((part) => part.label === 'partition-table')
  return writePt !== undefined && writePt.address >= SB2_PT_MIN_OFFSET
}

export function assertSecureBootFlashAllowed(input: SecureBootCheckInput): void {
  if (!isSecureBootV2Bundle(input)) {
    return
  }
  if (input.eraseAll === true) {
    throw new EfuseSafeguardError(
      'eraseAll is forbidden for Hardware Secure Boot v2 bundles.',
    )
  }
  if (input.allowSecureBootV2 !== true) {
    throw new EfuseSafeguardError(
      'Hardware Secure Boot v2 flashing is blocked by default because it triggers a one-way ' +
        'irreversible eFuse burn. Opt in explicitly for newly flashed boards only.',
    )
  }
  if (input.confirmNewBoardEfuseBurn !== true) {
    throw new EfuseSafeguardError(
      'Confirm that this target is a newly flashed board and that the one-way Secure Boot v2 ' +
        'eFuse burn is intended.',
    )
  }
  if (input.isExistingEnrollment === true) {
    throw new EfuseSafeguardError(
      'Hardware Secure Boot v2 is for newly flashed boards only and cannot be flashed onto an ' +
        'already-enrolled board.',
    )
  }
  if (input.chip?.chipName === 'ESP32') {
    const rev = parseChipMajorRevision(input.chip)
    if (rev === null || rev < 3) {
      const label = rev === null ? 'unknown revision' : `revision v${rev}`
      throw new EfuseSafeguardError(
        `ESP32 ${label} cannot be verified for Hardware Secure Boot v2 (ECO3 / revision 3.0+ required).`,
      )
    }
  }
  if (input.signedBootloaderVerified !== true && input.confirmSignedImages !== true) {
    throw new EfuseSafeguardError(
      'Confirm that bootloader.bin and app.bin were externally signed with ' +
        'espsecure.py sign_data --version 2.',
    )
  }
  const bootloader = input.parts?.find((part) => part.label === 'bootloader')
  if (bootloader !== undefined && !hasSecureBootV2SignatureBlock(bootloader.data)) {
    throw new EfuseSafeguardError(
      'bootloader.bin does not carry a 4096-byte-aligned Secure Boot v2 signature sector (0xE7 0x02).',
    )
  }
  const app = input.parts?.find((part) => part.label === 'app')
  if (app !== undefined && !hasSecureBootV2SignatureBlock(app.data)) {
    throw new EfuseSafeguardError(
      'app.bin does not carry a 4096-byte-aligned Secure Boot v2 signature sector (0xE7 0x02).',
    )
  }
}

export type WriteOptions = {
  /*
   * There is deliberately no `eraseAll` here, and adding it back would put a whole-chip
   * erase one boolean away. A chip-wide erase destroys the cached RF calibration, which
   * lives in NVS under IDF's `phy` namespace — a board that loses it re-runs the cold full
   * calibration, the largest current draw in startup, on every boot.
   *
   * Nothing in the write plan is allowed to touch NVS either: `flash.ts` erases nothing at
   * all now and asserts it (`assertLeavesNvsAlone`). Clearing the stored broker credential
   * is the agent's job — `ff_store_sync_token` drops the `ff` namespace when the `ff_cfg`
   * token changes (S0-fw-4).
   */
  /** esptool-js reports COMPRESSED bytes when `compress: true` — `total` is not `part.size`. */
  onProgress: (partIndex: number, written: number, total: number) => void
  secureBoot?: SecureBootCheckInput
}

export interface BoardFlasher {
  detect(): Promise<ChipInfo>
  write(parts: FlashPart[], options: WriteOptions): Promise<void>
  /** Hard reset so the board runs what was just written, then release the port. */
  finish(): Promise<void>
  /** Idempotent; safe in a `finally`. */
  close(): Promise<void>
}

/**
 * Requests the port and connects.
 *
 * MUST be called synchronously from a click handler: `navigator.serial.requestPort()`
 * needs a live user gesture, and any `await` before it spends one.
 */
export type FlasherFactory = (options: {
  baudRate: number
  onLog: (line: string) => void
}) => Promise<BoardFlasher>

export const webSerialSupported = (): boolean =>
  typeof navigator !== 'undefined' && 'serial' in navigator

/**
 * What a dismissed chooser reads as. Exported because the view treats it as a cue, not
 * only as a message: an operator whose board has no COM port opens the chooser, sees
 * nothing that is theirs, and closes it — so this is the moment to open "My board isn't
 * listed" (S0-fe-8).
 */
export const NO_BOARD_SELECTED = 'No board selected.'

/** `checkChosenPort`'s refusal. Exported for the same reason as `NO_BOARD_SELECTED`. */
export const BUILT_IN_PORT =
  'That port is built into the computer (COM1 on most Windows PCs), not a USB board. ' +
  "If it was the only one listed, the board has no port yet — see “My board isn't listed”."

/**
 * USB vendor ids of what an ESP32 board actually presents. Everything an ESP32 can be
 * reached through is one of these: the chip's own USB (C3/C6/S3) or the bridge chip on
 * the board. A port with an id outside this table is unusual, not wrong — a board on a
 * Prolific or CH9102-clone bridge still flashes.
 */
const USB_SERIAL_VENDORS: Record<number, string> = {
  0x303a: 'Espressif native USB (no driver needed)',
  0x10c4: 'Silicon Labs CP210x bridge',
  0x1a86: 'WCH CH340/CH9102 bridge',
  0x0403: 'FTDI bridge',
}

const hex4 = (value: number): string => value.toString(16).padStart(4, '0')

/** How a port reads in the log: the vendor's name when we know it, always the raw ids. */
export function describePort(info: SerialPortInfo): string {
  const vendor = info.usbVendorId
  if (vendor === undefined) return 'a built-in port (no USB id)'
  const product = info.usbProductId === undefined ? '' : `:${hex4(info.usbProductId)}`
  const known = USB_SERIAL_VENDORS[vendor]
  const ids = `USB ${hex4(vendor)}${product}`
  return known === undefined ? ids : `${known} (${ids})`
}

/**
 * Stops the one choice that is plainly not an ESP32, before any handshake. S0-fe-8.
 *
 * A port with NO USB vendor id is built into the computer: the motherboard's `COM1` on
 * Windows, `ttyS0` on Linux. On a Windows box with no bridge driver it is the only entry
 * the chooser lists, so it is what a stuck operator picks — and esptool would then spend
 * its whole sync window on it and report "the board did not answer", which sends them to
 * the BOOT button for a board that was never on the line.
 *
 * Anything with a USB id goes through; a known vendor is named in the log so the
 * bridge chip is on record next to whatever happens next.
 */
export function checkChosenPort(info: SerialPortInfo, onLog: (line: string) => void): void {
  const vendor = info.usbVendorId
  if (vendor === undefined) {
    throw new Error(BUILT_IN_PORT)
  }
  onLog(
    USB_SERIAL_VENDORS[vendor] === undefined
      ? `port: ${describePort(info)} — not a USB-serial chip this page recognises; trying it anyway`
      : `port: ${describePort(info)}`,
  )
}

/**
 * Web Serial and esptool-js describe the protocol. This describes the bench.
 *
 * It lives HERE, not in `esptoolFlasher.ts`, because the most common failure of all —
 * the operator dismissing the port chooser — is thrown by `requestPort()` before the
 * adapter object exists, and is therefore caught by the engine (`flash.ts`), which must
 * not import esptool-js. This function touches nothing but `Error` fields.
 *
 * An unrecognised failure is returned verbatim rather than swallowed; the raw esptool
 * output is in the log panel either way.
 *
 * It reads `name`/`message` off the value instead of testing `instanceof Error`: the one
 * throw that matters most is a `DOMException`, which is an `Error` in Chromium but NOT
 * across realms (jsdom's, for one) — and an `instanceof` that is false there would send
 * the commonest failure of all down the "unknown fault" path.
 */
export function explainFlashError(error: unknown): string {
  const fault = (error ?? {}) as { name?: unknown; message?: unknown }
  const name = typeof fault.name === 'string' ? fault.name : ''
  const message = typeof fault.message === 'string' ? fault.message : String(error)

  // Chromium throws NotFoundError both when no port matches and when the operator
  // dismisses the chooser, which is by far the common case.
  if (name === 'NotFoundError') return NO_BOARD_SELECTED
  // S0-fe-6. Chromium's wording when the transient user activation window has closed —
  // the recovery click awaits `release()` before `requestPort()`, and a slow release can
  // outlive it. It is not a security misconfiguration, and telling the operator to check
  // HTTPS sends them nowhere. Must stay ABOVE the `SecurityError` branch: this is thrown
  // as a `SecurityError` too.
  if (/user gesture/i.test(message)) {
    return 'The browser needs a fresh click to open the port chooser. Press the button again.'
  }
  if (name === 'SecurityError') {
    return 'The browser blocked serial access; the page must be on HTTPS or localhost.'
  }
  if (name === 'InvalidStateError' || /failed to open serial port/i.test(message)) {
    return 'The port is already open — close any serial monitor and try again.'
  }
  if (/no serial data received/i.test(message)) {
    return (
      'The board did not answer. Hold BOOT while plugging it in, or try a slower baud rate ' +
      '(115200 — some USB-serial chips, CH340 especially, do not survive 921600).'
    )
  }
  if (/timed out|timeout/i.test(message)) {
    return `${message} — try 115200; some USB-serial chips do not survive 921600.`
  }
  return message
}

/**
 * The real adapter, loaded on demand.
 *
 * The dynamic import is deliberate: esptool-js pulls in pako and the ROM stubs, and a
 * Firefox or Safari visitor who can never flash anything should never download them.
 */
export const defaultFlasherFactory: FlasherFactory = async (options) =>
  (await import('./esptoolFlasher')).createEsptoolFlasher(options)
