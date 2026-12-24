// The `ff_cfg` flash-time configuration blob — **the third implementation of a
// cross-language contract**, and the only one that runs in a browser.
//
// The other two are `agent/tools/ff_cfg.py` (the writer the QEMU harness uses, and the
// authoritative prose description of the format — read its module docstring first) and
// `agent/main/ff_cfg.c` (the firmware reader). All three must agree about sixteen bytes.
// A disagreement is not a failed test on this box: it is a board that boots, does not
// recognise its own config partition, and idles. On a bench that looks like dead firmware.
//
// Layout — little-endian, a 16-byte header then compact JSON, `0xff` to the end:
//
//     0x000  4  magic       "FFCF"
//     0x004  2  version     u16 = 1
//     0x006  2  reserved    u16 = 0
//     0x008  4  payload_len u32, 1 … 4080
//     0x00c  4  crc32       u32, IEEE (the same polynomial zlib.crc32 uses)
//     0x010  N  payload     compact UTF-8 JSON object
//
// `frontend/src/ffcfg.vector.json` (one network) and `frontend/src/ffcfg.nets.vector.json`
// (known networks: the top-level `ssid`/`psk` are network 1, `nets` holds networks 2..N)
// are golden vectors both this file's tests and `tests/test_ff_cfg.py` assert against, so
// the two writers cannot drift while both suites stay green. Both digests come from the
// Python writer, never from this one. It is ASCII-only on purpose: Python's `json.dumps` defaults to
// `ensure_ascii=True` and `JSON.stringify` does not, so a non-ASCII SSID produces
// *different bytes* from the two writers even though both decode to the same object.
// The contract is the decoded object; the vector can only pin bytes where they agree.
//
// **DOM-free and dependency-free on purpose.** `scripts/emit-ffcfg.ts` compiles this
// same file under `tsconfig.node.json` so the QEMU harness can boot a blob produced by
// the browser's encoder — which is the only hardware-free way to prove this writer
// against the real firmware reader.

export const MAGIC = 'FFCF'
export const VERSION = 1
export const HEADER_SIZE = 16

// `agent/partitions.csv` → `ff_cfg, data, 0x40, 0x12000, 0x1000`, frozen at R0. Retyped
// rather than derived: a blob that is not exactly one partition long cannot be flashed
// at an offset without overwriting a neighbour. The *offset* is never retyped — it comes
// from the manifest (see `flash.ts`).
export const PARTITION_SIZE = 4096
export const MAX_PAYLOAD = PARTITION_SIZE - HEADER_SIZE

// Erased flash. `0xff` rather than `0x00` so a short write still looks erased after its
// payload instead of looking like a payload of NUL bytes.
export const FILL = 0xff

/** Every key `agent/main/ff_cfg.c` reads, in the order `ff_cfg.py:fields_from_args` emits. */
export const KEY_ORDER = [
  'api_base',
  'mqtt_uri',
  'token',
  'ssid',
  'psk',
  'link',
  'ntp',
  'hb_s',
  'power',
  'wake_s',
  'nets',
  'ca',
  'thread_dataset',
] as const

/** The two the firmware cannot invent a default for: nowhere to enroll, nowhere to connect. */
export const REQUIRED_KEYS = ['api_base', 'mqtt_uri'] as const

export const LINKS = ['wifi', 'ethernet', 'thread'] as const
export const POWER_CLASSES = ['always_on', 'sleepy'] as const

// Known-network limits, retyped from `agent/main/ff_cfg.h` (`FF_CFG_MAX_NETS`, and
// `FF_CFG_MAX_SSID` 33 / `FF_CFG_MAX_PSK` 65 minus the NUL) and `agent/tools/ff_cfg.py`.
// UTF-8 bytes, not JS string length. `tests/test_ff_cfg.py` greps for these three lines.
export const MAX_NETWORKS = 4
export const MAX_SSID_BYTES = 32
export const MAX_PSK_BYTES = 64
export const MAX_URI_BYTES = 159
export const MAX_TOKEN_BYTES = 127
export const MAX_NTP_BYTES = 63
export const MAX_CA_PEM_BYTES = 1023
export const MAX_THREAD_DATASET_HEX = 508
export const MAX_HB_S = 86400

/** The first agent that reads `nets`. Older agents join network 1 only. */
export const NETS_MIN_AGENT = '0.4.6'

export type FfCfgKey = (typeof KEY_ORDER)[number]
/** One entry of `nets`. `psk` is ABSENT for an open network, never `""`. */
export type FfCfgNet = { ssid: string; psk?: string }
type FfCfgScalarKey = Exclude<FfCfgKey, 'nets'>
export type FfCfgFields = Partial<Record<FfCfgScalarKey, string | number>> & { nets?: FfCfgNet[] }
/** One extra network as the operator typed it; a blank `psk` means an open network. */
export type FlashNetworkInput = { ssid: string; psk?: string }

/** Always fatal, and never carries a secret value — lengths only, like `ff_cfg.py:describe`. */
export class FfCfgError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'FfCfgError'
  }
}

/**
 * The form, as the operator filled it in — strings throughout, because that is what an
 * `<input>` yields and what a CLI flag yields.
 *
 * A blank optional value is an ABSENT KEY, not an empty one: `ff_cfg.c` applies its own
 * defaults (from `spec/prd.md` → *Timing*), and writing today's default into the blob
 * would freeze it into every board flashed today. `ntp` is the one exception — `''` is a
 * meaningful value there ("no SNTP", the R0-fw-1 clock knob), so `undefined` omits it and
 * `''` writes it.
 */
export type FlashConfigInput = {
  apiBase: string
  mqttUri: string
  token?: string
  ssid?: string
  psk?: string
  link?: string
  ntp?: string
  hbS?: string
  power?: string
  wakeS?: string
  /** Networks 2..N, in priority order (`ssid`/`psk` above are network 1). */
  nets?: FlashNetworkInput[]
  /** Optional local-CA PEM root certificate (S-4, <= MAX_CA_PEM_BYTES). */
  ca?: string
  /** Optional OpenThread active dataset TLV hex (V3-2, <= MAX_THREAD_DATASET_HEX). */
  threadDataset?: string
}

/** A blank-tolerant integer parse. `field` names the *key*, never the value. */
function intOrUndefined(text: string | undefined, field: string): number | undefined {
  if (text === undefined || text.trim() === '') return undefined
  const value = Number(text)
  if (!Number.isInteger(value)) {
    throw new FfCfgError(`${field} must be a whole number of seconds`)
  }
  return value
}

/**
 * The operator's form as blob fields, in `KEY_ORDER`, with every blank omitted.
 *
 * Key order carries no meaning to the reader (it is JSON), but a stable order makes two
 * blobs diffable by eye and keeps the golden vector byte-comparable with the Python writer.
 */
export function buildFfCfgFields(input: FlashConfigInput): FfCfgFields {
  const fields: FfCfgFields = {}
  // `ff_cfg.py:fields_from_args` does `args.api_base.rstrip("/")`. Same here, and here
  // rather than in `encodeFfCfg`, so the two writers normalise at the same stage.
  fields.api_base = input.apiBase.replace(/\/+$/, '')
  fields.mqtt_uri = input.mqttUri
  if (input.token) fields.token = input.token
  if (input.ssid) fields.ssid = input.ssid
  if (input.psk) fields.psk = input.psk
  if (input.link) fields.link = input.link
  if (input.ntp !== undefined) fields.ntp = input.ntp
  const hb = intOrUndefined(input.hbS, 'heartbeat interval')
  if (hb !== undefined) fields.hb_s = hb
  if (input.power) fields.power = input.power
  const wake = intOrUndefined(input.wakeS, 'wake interval')
  if (wake !== undefined) fields.wake_s = wake
  // Last, as in `KEY_ORDER` and `ff_cfg.py:fields_from_args`. No extra rows → no key, so a
  // one-network flash is byte-identical to the format before `nets`. Rows are neither
  // trimmed nor dropped: a blank row the operator added is refused by `validateFfCfg`.
  if (input.nets && input.nets.length > 0) {
    fields.nets = input.nets.map((n) => (n.psk ? { ssid: n.ssid, psk: n.psk } : { ssid: n.ssid }))
  }
  if (input.ca !== undefined) {
    const normalizedCa = input.ca.replace(/\r\n?/g, '\n').trim()
    if (normalizedCa !== '') {
      fields.ca = `${normalizedCa}\n`
    }
  }
  if (input.threadDataset !== undefined) {
    const normalizedDs = input.threadDataset.trim().toLowerCase()
    if (normalizedDs !== '') {
      fields.thread_dataset = normalizedDs
    }
  }
  return fields
}

const utf8Length = (s: string): number => new TextEncoder().encode(s).length

/**
 * The known-network rules — `ff_cfg.py:_validate_networks` branch for branch. Messages
 * name a network by its position on the form ("network 1" is the top level, `nets[i]` is
 * "network i+2"), NEVER by value: the value may be a passphrase.
 */
function validateNetworks(fields: FfCfgFields): void {
  const ssid: unknown = fields.ssid
  const psk: unknown = fields.psk
  if (ssid !== undefined && (typeof ssid !== 'string' || utf8Length(ssid) > MAX_SSID_BYTES)) {
    throw new FfCfgError(`network 1's SSID is over ${MAX_SSID_BYTES} bytes (UTF-8)`)
  }
  if (psk !== undefined && (typeof psk !== 'string' || utf8Length(psk) > MAX_PSK_BYTES)) {
    throw new FfCfgError(`network 1's passphrase is over ${MAX_PSK_BYTES} bytes (UTF-8)`)
  }
  const nets: unknown = fields.nets
  if (nets === undefined || nets === null) return
  if (!Array.isArray(nets)) {
    throw new FfCfgError('the extra networks must be a list of {ssid, psk} entries')
  }
  if (!ssid) {
    throw new FfCfgError(
      `more networks need network 1: its SSID is the one agents older than ${NETS_MIN_AGENT} join`,
    )
  }
  if (1 + nets.length > MAX_NETWORKS) {
    throw new FfCfgError(
      `at most ${MAX_NETWORKS} networks: network 1 plus ${MAX_NETWORKS - 1} more; this config ` +
        `lists ${1 + nets.length}`,
    )
  }
  const seen = new Set<string>([ssid as string])
  nets.forEach((entry: unknown, index: number) => {
    const where = `network ${index + 2}`
    if (typeof entry !== 'object' || entry === null || Array.isArray(entry)) {
      throw new FfCfgError(`${where} must be an object with an SSID`)
    }
    const { ssid: entrySsid, psk: entryPsk } = entry as { ssid?: unknown; psk?: unknown }
    if (typeof entrySsid !== 'string' || entrySsid === '') {
      throw new FfCfgError(`${where} needs an SSID, or remove it`)
    }
    if (utf8Length(entrySsid) > MAX_SSID_BYTES) {
      throw new FfCfgError(`${where}'s SSID is over ${MAX_SSID_BYTES} bytes (UTF-8)`)
    }
    if (entryPsk !== undefined && entryPsk !== null) {
      if (typeof entryPsk !== 'string') {
        throw new FfCfgError(`${where}'s passphrase must be text`)
      }
      if (utf8Length(entryPsk) > MAX_PSK_BYTES) {
        throw new FfCfgError(`${where}'s passphrase is over ${MAX_PSK_BYTES} bytes (UTF-8)`)
      }
    }
    if (seen.has(entrySsid)) {
      throw new FfCfgError(`${where} repeats an SSID already listed`)
    }
    seen.add(entrySsid)
  })
}

/**
 * Whether an agent version reads `nets` (≥ `NETS_MIN_AGENT`). Any suffix after the
 * `X.Y.Z` is ignored (`0.4.6-rbtest` reads it). Unparseable → `null`: no claim either way.
 */
export function agentReadsNets(version: string): boolean | null {
  const parse = (v: string) => {
    const m = /^(\d+)\.(\d+)\.(\d+)/.exec(v)
    return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : null
  }
  const have = parse(version)
  const need = parse(NETS_MIN_AGENT)
  if (have === null || need === null) return null
  for (let i = 0; i < 3; i += 1) {
    if (have[i] !== need[i]) return have[i] > need[i]
  }
  return true
}

/**
 * Refuse, before a token is minted, what the server or the firmware would refuse after.
 *
 * Mirrors `ff_cfg.py:validate` branch for branch. The ordering rule matters: a `sleepy`
 * board with no wake interval that reaches `POST /v1/enroll` spends a single-use token to
 * earn a 422 — the same rule the simulator and the CLI both follow.
 */
function validateCa(fields: FfCfgFields): void {
  const ca: unknown = fields.ca
  if (ca === undefined || ca === null) return
  if (typeof ca !== 'string' || /[^\x00-\x7f]/.test(ca)) {
    throw new FfCfgError('ca must be an ASCII PEM certificate string')
  }
  if (utf8Length(ca) > MAX_CA_PEM_BYTES) {
    throw new FfCfgError(`ca must be at most ${MAX_CA_PEM_BYTES} bytes`)
  }
  if (ca.includes('PRIVATE KEY')) {
    throw new FfCfgError('ca must be a public PEM certificate, never a private key')
  }
  const begin = ca.indexOf('-----BEGIN CERTIFICATE-----')
  const end = ca.indexOf('-----END CERTIFICATE-----')
  if (begin < 0 || end <= begin) {
    throw new FfCfgError('ca must contain a PEM CERTIFICATE block')
  }
}

export function validateFfCfg(fields: FfCfgFields): void {
  const link = String(fields.link ?? 'wifi')
  if (!(LINKS as readonly string[]).includes(link)) {
    throw new FfCfgError(`link must be one of ${LINKS.join(', ')}, not "${link}"`)
  }
  if (link === 'wifi' && !fields.ssid) {
    throw new FfCfgError('link=wifi needs an SSID: the board cannot join a network without one')
  }
  const power = String(fields.power ?? 'always_on')
  if (!(POWER_CLASSES as readonly string[]).includes(power)) {
    throw new FfCfgError(`power must be one of ${POWER_CLASSES.join(', ')}, not "${power}"`)
  }
  if (power === 'sleepy' && !(Number(fields.wake_s ?? 0) > 0)) {
    throw new FfCfgError(
      'power=sleepy needs a positive wake interval, or POST /v1/enroll refuses the identity ' +
        '(422) and presence has no 2.5x window to compute from',
    )
  }
  if (fields.hb_s !== undefined) {
    const hb = Number(fields.hb_s)
    if (!Number.isInteger(hb) || hb < 1 || hb > MAX_HB_S) {
      throw new FfCfgError(`the heartbeat interval must be an integer between 1 and ${MAX_HB_S}`)
    }
  }
  for (const [key, limit] of [
    ['api_base', MAX_URI_BYTES],
    ['mqtt_uri', MAX_URI_BYTES],
    ['token', MAX_TOKEN_BYTES],
    ['ntp', MAX_NTP_BYTES],
  ] as const) {
    const value: unknown = fields[key]
    if (value === undefined) continue
    if (typeof value !== 'string' || utf8Length(value) > limit) {
      throw new FfCfgError(`${key} is over ${limit} bytes (UTF-8)`)
    }
  }
  validateNetworks(fields)
  for (const [scheme, key] of [
    ['http', 'api_base'],
    ['mqtt', 'mqtt_uri'],
  ] as const) {
    const value = String(fields[key] ?? '')
    if (!value.startsWith(`${scheme}://`) && !value.startsWith(`${scheme}s://`)) {
      throw new FfCfgError(
        `${key} must start with ${scheme}:// or ${scheme}s:// — the scheme is what selects ` +
          `TLS on the device (got "${value}")`,
      )
    }
  }
  validateCa(fields)
  const ds: unknown = fields.thread_dataset
  if (ds !== undefined && ds !== null) {
    if (
      typeof ds !== 'string' ||
      ds.length === 0 ||
      ds.length > MAX_THREAD_DATASET_HEX ||
      ds.length % 2 !== 0 ||
      !/^[0-9a-fA-F]+$/.test(ds)
    ) {
      throw new FfCfgError(
        `thread_dataset must be even-length hex of at most ${MAX_THREAD_DATASET_HEX} chars`,
      )
    }
  }
}

// CRC-32/IEEE: reflected, polynomial 0xEDB88320, init and xorout 0xFFFFFFFF. Exactly what
// `zlib.crc32` computes on the Python side and what `ff_cfg.c` checks on the device.
// Built once, lazily, at first use.
let crcTable: Uint32Array | null = null

function crc32Table(): Uint32Array {
  if (crcTable !== null) return crcTable
  const table = new Uint32Array(256)
  for (let n = 0; n < 256; n += 1) {
    let c = n
    for (let k = 0; k < 8; k += 1) {
      c = (c & 1) === 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1
    }
    table[n] = c >>> 0
  }
  crcTable = table
  return table
}

/** CRC-32/IEEE over exactly `bytes`, as an unsigned 32-bit number. */
export function crc32(bytes: Uint8Array): number {
  const table = crc32Table()
  let crc = 0xffffffff
  for (let i = 0; i < bytes.length; i += 1) {
    crc = table[(crc ^ bytes[i]) & 0xff] ^ (crc >>> 8)
  }
  return (crc ^ 0xffffffff) >>> 0
}

/**
 * Serialise `fields` into exactly `PARTITION_SIZE` bytes.
 *
 * `JSON.stringify` already emits compact separators and drops `undefined` values, which
 * is the "absent flags are absent keys, never nulls" rule. Keys are NOT sorted —
 * insertion order is the order, and `buildFfCfgFields` set it.
 */
export function encodeFfCfg(fields: FfCfgFields): Uint8Array {
  const missing = REQUIRED_KEYS.filter((key) => !fields[key])
  if (missing.length > 0) {
    throw new FfCfgError(
      `ff_cfg needs ${missing.join(', ')}: the agent has no compiled-in default for ` +
        'either, and a board that guesses one connects somewhere unexpected',
    )
  }

  const payload = new TextEncoder().encode(JSON.stringify(fields))
  if (payload.length > MAX_PAYLOAD) {
    // Lengths, never values: this message is rendered to the operator and `token`/`psk`
    // are both in the payload being measured.
    throw new FfCfgError(
      `ff_cfg payload is ${payload.length} bytes, ${payload.length - MAX_PAYLOAD} over the ` +
        `${MAX_PAYLOAD}-byte limit (${PARTITION_SIZE}-byte partition minus a ` +
        `${HEADER_SIZE}-byte header). A long URL plus a long Wi-Fi passphrase really does ` +
        'reach this; shorten one.',
    )
  }

  const blob = new Uint8Array(PARTITION_SIZE).fill(FILL)
  const view = new DataView(blob.buffer)
  for (let i = 0; i < 4; i += 1) {
    blob[i] = MAGIC.charCodeAt(i)
  }
  // Little-endian on every field. `DataView` defaults to BIG-endian, so the flag is not
  // optional: omit one and the firmware reads a version of 256 and refuses to boot.
  view.setUint16(4, VERSION, true)
  view.setUint16(6, 0, true)
  view.setUint32(8, payload.length, true)
  view.setUint32(12, crc32(payload), true)
  blob.set(payload, HEADER_SIZE)
  return blob
}
