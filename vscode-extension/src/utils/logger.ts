import * as vscode from 'vscode';

const SECRET_PATTERNS: RegExp[] = [
  /(Bearer\s+)[A-Za-z0-9._\-~+/]+=*/gi,
  /((?:api[_-]?key|token|secret|password|authorization)["']?\s*[:=]\s*["']?)[^\s"',]+/gi,
  /\b(sk-[A-Za-z0-9_-]{8,})\b/g,
];

/** Remove bearer tokens, key/token/password values and API-key-shaped strings. */
export function redactSecrets(text: string): string {
  let out = text;
  for (const pattern of SECRET_PATTERNS) {
    out = out.replace(pattern, (_m, prefix: string) =>
      typeof prefix === 'string' && !prefix.startsWith('sk-') ? `${prefix}[redacted]` : '[redacted]',
    );
  }
  return out;
}

/** The "KeyStone" output channel. Everything written here is redacted. */
export class Logger {
  private static channel: vscode.OutputChannel | undefined;

  public static initialize(): void {
    if (!this.channel) {
      this.channel = vscode.window.createOutputChannel('KeyStone');
    }
  }

  private static write(level: string, message: string): void {
    this.initialize();
    this.channel?.appendLine(`[${level}] ${new Date().toISOString()} ${redactSecrets(message)}`);
  }

  public static info(message: string): void {
    this.write('INFO', message);
  }

  public static warn(message: string): void {
    this.write('WARN', message);
  }

  public static error(message: string, error?: unknown): void {
    this.write('ERROR', message);
    if (error) {
      this.write('ERROR', error instanceof Error ? error.stack || error.message : String(error));
    }
  }

  /** Raw engine output lines (already prefixed by the caller). */
  public static engine(line: string): void {
    this.initialize();
    this.channel?.appendLine(redactSecrets(line));
  }

  public static show(): void {
    this.initialize();
    this.channel?.show(true);
  }

  public static dispose(): void {
    this.channel?.dispose();
    this.channel = undefined;
  }
}
