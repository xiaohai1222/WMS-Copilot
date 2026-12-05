export interface PasswordStrengthChecks {
  length: boolean;
  upper: boolean;
  lower: boolean;
  number: boolean;
  symbol: boolean;
  noSpace: boolean;
  notAllDigits: boolean;
}

export interface PasswordStrengthResult {
  checks: PasswordStrengthChecks;
  passedCount: number;
  valid: boolean;
  level: "empty" | "weak" | "medium" | "strong";
  label: string;
}

export function evaluatePasswordStrength(password: string): PasswordStrengthResult {
  const checks: PasswordStrengthChecks = {
    length: password.length >= 6 && password.length <= 128,
    upper: /[A-Z]/.test(password),
    lower: /[a-z]/.test(password),
    number: /[0-9]/.test(password),
    symbol: /[^A-Za-z0-9\s]/.test(password),
    noSpace: password.length > 0 && !/\s/.test(password),
    notAllDigits: password.length > 0 && !/^\d+$/.test(password),
  };

  const passedCount = [
    password.length >= 8,
    checks.upper,
    checks.lower,
    checks.number,
    checks.symbol,
  ].filter(Boolean).length;

  const varietyCount = [
    checks.upper,
    checks.lower,
    checks.number,
    checks.symbol,
  ].filter(Boolean).length;

  const valid = checks.length && checks.noSpace && checks.notAllDigits;

  if (!password) {
    return { checks, passedCount: 0, valid: false, level: "empty", label: "" };
  }
  if (password.length >= 10 && varietyCount >= 4 && checks.noSpace) {
    return { checks, passedCount, valid, level: "strong", label: "强" };
  }
  if (password.length >= 8 && varietyCount >= 2 && checks.noSpace) {
    return { checks, passedCount, valid, level: "medium", label: "中" };
  }
  return { checks, passedCount, valid, level: "weak", label: "弱" };
}

const UPPER_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ";
const LOWER_CHARS = "abcdefghijkmnpqrstuvwxyz";
const NUMBER_CHARS = "23456789";
const SYMBOL_CHARS = "!@#$%^&*_-+=?";
const ALL_CHARS = `${UPPER_CHARS}${LOWER_CHARS}${NUMBER_CHARS}${SYMBOL_CHARS}`;

function randomIndex(max: number): number {
  const buf = new Uint32Array(1);
  if (typeof window !== "undefined" && window.crypto?.getRandomValues) {
    window.crypto.getRandomValues(buf);
    return buf[0] % max;
  }
  return Math.floor(Math.random() * max);
}

export function generateStrongPassword(length = 14): string {
  const targetLen = Math.max(8, Math.min(32, length));
  const chars: string[] = [];

  for (const pool of [UPPER_CHARS, LOWER_CHARS, NUMBER_CHARS, SYMBOL_CHARS]) {
    chars.push(pool[randomIndex(pool.length)]);
    chars.push(pool[randomIndex(pool.length)]);
  }

  while (chars.length < targetLen) {
    chars.push(ALL_CHARS[randomIndex(ALL_CHARS.length)]);
  }

  for (let i = chars.length - 1; i > 0; i -= 1) {
    const j = randomIndex(i + 1);
    const tmp = chars[i];
    chars[i] = chars[j];
    chars[j] = tmp;
  }

  return chars.join("");
}
