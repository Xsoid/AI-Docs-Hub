export function localPort(key: 'DOCS_PORT' | 'FIX_PORT', fallback: number): number {
  const raw = process.env[key] ?? String(fallback);
  if (!/^[0-9]{1,5}$/.test(raw) || Number(raw) < 1 || Number(raw) > 65535) {
    throw new Error(`${key} must be a TCP port from 1 to 65535`);
  }
  return Number(raw);
}
