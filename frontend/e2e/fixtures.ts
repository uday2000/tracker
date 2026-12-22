import { test as base, expect, type BrowserContext } from "@playwright/test";
import { spawn, spawnSync, type ChildProcess } from "node:child_process";
import crypto from "node:crypto";
import { once } from "node:events";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  EDGE_HOLDINGS,
  EDGE_CSV,
  HOLDING,
  ONE_PAN,
  ONE_PAN_CSV,
  SEED_CSV,
  TAX_PEOPLE,
  UNKNOWN_TAX_PERSON,
} from "./testData";

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const E2E_DIR = path.join(REPO_ROOT, "frontend", "e2e");
const TEMP_PREFIX = "chavanni-e2e-";
const OWNER_MARKER = ".chavanni-e2e-owner";
const HOOKS_MARKER = ".python-hooks-ready";
const OFFLINE_ATTEMPTS = ".offline-attempts";
const BUILD_INDEX = path.join(REPO_ROOT, "src/chavanni/web/static/index.html");
const SEED_DATA_SCRIPT = path.join(E2E_DIR, "seed_data.py");
const SEED_PRICES_SCRIPT = path.join(E2E_DIR, "seed_prices.py");
const ENV_FOLDERS = {
  CHAVANNI_DATA_DIR: "data",
  CHAVANNI_CONFIG_DIR: "config",
  HOME: "home",
  XDG_DATA_HOME: "xdg-data",
  XDG_CONFIG_HOME: "xdg-config",
} as const;

export interface TempEnvironment {
  root: string;
  marker: string;
  env: NodeJS.ProcessEnv;
  hooksMarker: string;
  offlineAttempts: string;
}

interface OutsideWatcher {
  url: string;
  connections: () => number;
  close: () => Promise<void>;
}

function assertOwnedTempEnvironment(temp: TempEnvironment): void {
  const realTmp = fs.realpathSync(os.tmpdir());
  const realRoot = fs.realpathSync(temp.root);
  if (
    path.dirname(realRoot) !== realTmp ||
    !path.basename(realRoot).startsWith(TEMP_PREFIX)
  ) {
    throw new Error(`Refusing to use ${temp.root}: not a temporary folder this test made.`);
  }
  const markerPath = path.join(realRoot, OWNER_MARKER);
  if (!fs.existsSync(markerPath) || fs.readFileSync(markerPath, "utf8") !== temp.marker) {
    throw new Error(`Refusing to use ${temp.root}: missing or wrong ownership marker.`);
  }
  for (const [key, folder] of Object.entries(ENV_FOLDERS)) {
    const value = temp.env[key];
    if (!value) throw new Error(`Refusing to start: ${key} is not set to a test folder.`);
    const resolved = fs.realpathSync(path.resolve(value));
    const expected = path.join(realRoot, folder);
    if (resolved !== expected) {
      throw new Error(
        `Refusing to start: ${key}=${value} is not the temporary folder ${expected} this test made.`
      );
    }
  }
}

function createTempEnvironment(): TempEnvironment {
  const realTmp = fs.realpathSync(os.tmpdir());
  const root = fs.realpathSync(fs.mkdtempSync(path.join(realTmp, TEMP_PREFIX)));
  const marker = crypto.randomUUID();
  const hooksMarker = path.join(root, HOOKS_MARKER);
  const offlineAttempts = path.join(root, OFFLINE_ATTEMPTS);
  fs.writeFileSync(path.join(root, OWNER_MARKER), marker, { mode: 0o600 });
  const folders = Object.fromEntries(
    Object.entries(ENV_FOLDERS).map(([key, folder]) => [key, path.join(root, folder)])
  ) as Record<keyof typeof ENV_FOLDERS, string>;
  for (const folder of Object.values(folders)) fs.mkdirSync(folder, { mode: 0o700 });
  const baseEnv: NodeJS.ProcessEnv = { ...process.env };
  // A developer's environment must not leak a real data/config folder or host override into a test.
  for (const key of Object.keys(baseEnv)) {
    if (key.startsWith("CHAVANNI_")) delete baseEnv[key];
  }
  const temp: TempEnvironment = {
    root,
    marker,
    hooksMarker,
    offlineAttempts,
    env: {
      ...baseEnv,
      ...folders,
      // The local test server speaks http://localhost; a Secure-only cookie is not needed for it.
      CHAVANNI_COOKIE_SECURE: "0",
      // Test-only hooks loaded by every child Python process (see sitecustomize.py in this folder).
      PYTHONPATH: [E2E_DIR, baseEnv.PYTHONPATH].filter(Boolean).join(path.delimiter),
      CHAVANNI_TEST_HOOKS_MARKER: hooksMarker,
      CHAVANNI_OFFLINE_ATTEMPTS: offlineAttempts,
    },
  };
  assertOwnedTempEnvironment(temp);
  return temp;
}

function removeTempEnvironment(temp: TempEnvironment): void {
  // Check again immediately before removing anything; this only ever deletes the folder made above.
  assertOwnedTempEnvironment(temp);
  fs.rmSync(temp.root, { recursive: true, force: true });
}

function offlineAttempts(temp: TempEnvironment): string[] {
  if (!fs.existsSync(temp.offlineAttempts)) return [];
  return fs
    .readFileSync(temp.offlineAttempts, "utf8")
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
}

async function startOutsideWatcher(): Promise<OutsideWatcher> {
  let connections = 0;
  const server = net.createServer((socket) => {
    connections += 1;
    socket.destroy();
  });
  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => resolve());
  });
  const address = server.address();
  if (!address || typeof address === "string") {
    server.close();
    throw new Error("Could not start the outside-request watcher");
  }
  return {
    url: `http://127.0.0.1:${address.port}`,
    connections: () => connections,
    close: () =>
      new Promise<void>((resolve) => {
        server.close(() => resolve());
      }),
  };
}

function applyProxyEnv(env: NodeJS.ProcessEnv, watcher: OutsideWatcher): void {
  for (const key of [
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
  ]) {
    delete env[key];
  }
  for (const key of ["HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"]) {
    env[key] = watcher.url;
  }
  env.NO_PROXY = "localhost,127.0.0.1";
  env.no_proxy = "localhost,127.0.0.1";
}

function chavanniCommand(args: string[]): { command: string; args: string[] } {
  const venvBin = path.join(REPO_ROOT, ".venv", "bin", "chavanni");
  if (fs.existsSync(venvBin)) return { command: venvBin, args };
  return { command: "uv", args: ["run", "chavanni", ...args] };
}

function pythonCommand(args: string[]): { command: string; args: string[] } {
  const venvPython = path.join(REPO_ROOT, ".venv", "bin", "python");
  if (fs.existsSync(venvPython)) return { command: venvPython, args };
  return { command: "uv", args: ["run", "python", ...args] };
}

export class AppServer {
  readonly url: string;
  readonly temp: TempEnvironment;
  readonly watcher: OutsideWatcher;
  private process: ChildProcess | null = null;
  private logs = "";

  constructor(temp: TempEnvironment, watcher: OutsideWatcher, url: string) {
    this.temp = temp;
    this.watcher = watcher;
    this.url = url;
  }

  attach(proc: ChildProcess): void {
    this.process = proc;
    const collect = (chunk: Buffer) => {
      this.logs += chunk.toString("utf8");
      if (this.logs.length > 40_000) this.logs = this.logs.slice(-40_000);
    };
    proc.stdout?.on("data", collect);
    proc.stderr?.on("data", collect);
  }

  assertNoOutside(when: string): void {
    const attempts = offlineAttempts(this.temp);
    const connections = this.watcher.connections();
    if (attempts.length > 0 || connections > 0) {
      throw new Error(
        `The test setup/server tried to reach an outside site ${when}: ` +
          `${attempts.length} blocked request(s)${attempts.length ? ` (${attempts[0]})` : ""}, ` +
          `${connections} connection(s) to the outside-request watcher.`
      );
    }
  }

  runCli(args: string[]): string {
    assertOwnedTempEnvironment(this.temp);
    const { command, args: argv } = chavanniCommand(args);
    const result = spawnSync(command, argv, {
      cwd: REPO_ROOT,
      env: this.temp.env,
      encoding: "utf8",
      timeout: 60_000,
    });
    if (result.status !== 0) {
      throw new Error(
        `chavanni ${args.join(" ")} failed (${result.status}):\n${result.stdout}\n${result.stderr}`
      );
    }
    if (!fs.existsSync(this.temp.hooksMarker)) {
      throw new Error("The Python test hooks did not load in the chavanni child process.");
    }
    this.assertNoOutside(`during chavanni ${args[0]}`);
    return result.stdout.trim();
  }

  runPython(args: string[]): string {
    assertOwnedTempEnvironment(this.temp);
    const { command, args: argv } = pythonCommand(args);
    const result = spawnSync(command, argv, {
      cwd: REPO_ROOT,
      env: this.temp.env,
      encoding: "utf8",
      timeout: 60_000,
    });
    if (result.status !== 0) {
      throw new Error(
        `python ${args.join(" ")} failed (${result.status}):\n${result.stdout}\n${result.stderr}`
      );
    }
    if (!fs.existsSync(this.temp.hooksMarker)) {
      throw new Error("The Python test hooks did not load in the python child process.");
    }
    this.assertNoOutside(`during python ${path.basename(args[0] ?? "script")}`);
    return result.stdout.trim();
  }

  createSession(): string {
    // Migrate the disposable test database, then create a session through the same
    // authentication service used by the web app. The old auth CLI commands were removed.
    this.runCli(["migrate", "--yes"]);
    const script = [
      "from chavanni.core.config import Config",
      "from chavanni.core.db.connect import connect_rw",
      "from chavanni.web.auth import create_session",
      "cfg = Config.load()",
      "conn = connect_rw(cfg.db_path)",
      "try:",
      "    print(create_session(conn, scope='full').session_id)",
      "finally:",
      "    conn.close()",
    ].join("\n");
    const output = this.runPython(["-c", script]);
    const sid = output.split(/\r?\n/).filter(Boolean).at(-1)?.trim();
    if (!sid) throw new Error(`No session id in output: ${output}`);
    return sid;
  }

  get logText(): string {
    return this.logs;
  }
}

export async function signInWithCreateSession(
  server: AppServer,
  context: BrowserContext
): Promise<void> {
  const cookieName = "chavanni_session";
  await context.addCookies([
    {
      name: cookieName,
      value: server.createSession(),
      url: server.url,
      httpOnly: true,
      secure: false,
      sameSite: "Strict",
    },
  ]);
  const stored = await context.cookies(server.url);
  if (!stored.some((cookie) => cookie.name === cookieName)) {
    throw new Error("The CLI session cookie was not stored by the browser.");
  }
}

async function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.once("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const address = srv.address();
      const port = typeof address === "object" && address ? address.port : 0;
      srv.close(() => resolve(port));
    });
  });
}

async function waitForOwnServer(
  server: AppServer,
  proc: ChildProcess,
  sessionId: string,
  timeoutMs = 25_000
): Promise<boolean> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (proc.exitCode !== null) return false;
    try {
      const res = await fetch(`${server.url}/api/auth/status`, {
        headers: { Cookie: `chavanni_session=${sessionId}` },
        signal: AbortSignal.timeout(1_000),
      });
      if (res.ok) {
        const body = (await res.json()) as { authenticated?: boolean };
        if (body.authenticated === true && proc.exitCode === null) return true;
      }
    } catch {
      // Server is still starting, or another process answered without our session.
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`Chavanni web did not become ready at ${server.url}:\n${server.logText}`);
}

async function waitForExit(proc: ChildProcess, ms: number): Promise<boolean> {
  if (proc.exitCode !== null || proc.signalCode !== null) return true;
  return Promise.race([
    once(proc, "exit").then(() => true),
    new Promise<boolean>((resolve) => setTimeout(() => resolve(false), ms)),
  ]);
}

async function stopServerProcess(server: AppServer): Promise<void> {
  const proc = server.process;
  if (!proc) return;
  if (await waitForExit(proc, 0)) return;
  proc.kill("SIGTERM");
  if (!(await waitForExit(proc, 5_000))) {
    proc.kill("SIGKILL");
    await waitForExit(proc, 5_000);
  }
}

export async function startServer(options: StartServerOptions = {}): Promise<AppServer> {
  if (!fs.existsSync(BUILD_INDEX)) {
    throw new Error(
      "The frontend is not built. Run `pnpm --dir frontend build` (or `pnpm --dir frontend test:e2e`)."
    );
  }
  const temp = createTempEnvironment();
  const watcher = await startOutsideWatcher();
  applyProxyEnv(temp.env, watcher);
  const probe = new AppServer(temp, watcher, "");
  try {
    probe.runCli(["migrate", "--yes"]);
    const dataset = options.dataset ?? "default";
    const importCsv = (name: string, csv: string) => {
      const seedPath = path.join(temp.root, name);
      fs.writeFileSync(seedPath, csv, { mode: 0o600 });
      const imported = probe.runPython([SEED_DATA_SCRIPT, seedPath]);
      if (!imported.includes("Committed import #")) {
        throw new Error(`The browser-test seed data was not imported:\n${imported}`);
      }
    };
    if (dataset === "default") {
      probe.runCli(["seed-demo"]);
      importCsv("seed-data.csv", SEED_CSV);
      const pricePairs = [
        `${HOLDING.ticker}=${HOLDING.earlierPrice},${HOLDING.currentPrice}`,
        ...TAX_PEOPLE.map((person) => `${person.ticker}=${person.buyPrice}`),
        `${UNKNOWN_TAX_PERSON.ticker}=${UNKNOWN_TAX_PERSON.sellPrice}`,
      ];
      probe.runPython([
        SEED_PRICES_SCRIPT,
        path.join(temp.env.CHAVANNI_DATA_DIR ?? "", "chavanni.db"),
        ...pricePairs,
      ]);
    } else if (dataset === "two_pan") {
      probe.runCli(["seed-demo"]);
    } else if (dataset === "edge") {
      importCsv("edge-data.csv", EDGE_CSV);
      probe.runPython([
        SEED_PRICES_SCRIPT,
        path.join(temp.env.CHAVANNI_DATA_DIR ?? "", "chavanni.db"),
        ...EDGE_HOLDINGS.map((h) => `${h.ticker}=${h.earlierPrice},${h.currentPrice}`),
      ]);
    } else if (dataset === "one_pan") {
      importCsv("one-pan.csv", ONE_PAN_CSV);
      probe.runPython([
        SEED_PRICES_SCRIPT,
        path.join(temp.env.CHAVANNI_DATA_DIR ?? "", "chavanni.db"),
        `${ONE_PAN.ticker}=100.00,${ONE_PAN.currentPrice.toFixed(2)}`,
      ]);
    }
    // Browser tests must make no outside requests. Disable scheduled jobs so the web app's
    // startup catch-up stays idle in the temporary test database.
    probe.runPython([
      "-c",
      [
        "from chavanni.core.config import Config",
        "from chavanni.core.db.connect import connect_rw",
        "from chavanni.core.scheduler import SCHEDULED_JOBS, scheduler_setting_keys",
        "from chavanni.core.settings import set_app_settings",
        "conn = connect_rw(Config.load().db_path)",
        "try:",
        "    set_app_settings(conn, {scheduler_setting_keys(spec)[0]: 'false' for spec in SCHEDULED_JOBS})",
        "finally:",
        "    conn.close()",
      ].join("\n"),
    ]);
    const probeSession = probe.createSession();
    probe.assertNoOutside("during test setup");

    let lastLogs = "";
    for (let attempt = 1; attempt <= 5; attempt += 1) {
      // Choose the port immediately before spawning the server, and retry if another process
      // takes it in the gap. A CLI-created session proves the auth status answer is our server.
      const port = await freePort();
      const url = `http://localhost:${port}`;
      assertOwnedTempEnvironment(temp);
      const { command, args } = chavanniCommand([
        "web",
        "--host",
        "127.0.0.1",
        "--port",
        String(port),
      ]);
      const proc = spawn(command, args, {
        cwd: REPO_ROOT,
        env: temp.env,
        stdio: ["ignore", "pipe", "pipe"],
      });
      const candidate = new AppServer(temp, watcher, url);
      candidate.attach(proc);
      if (await waitForOwnServer(candidate, proc, probeSession)) {
        if (!fs.existsSync(temp.hooksMarker)) {
          await stopServerProcess(candidate);
          throw new Error("The Python test hooks did not load in the web server process.");
        }
        candidate.assertNoOutside("while starting the web server");
        return candidate;
      }
      lastLogs = candidate.logText;
      await stopServerProcess(candidate);
      if (/address already in use|Errno 98|EADDRINUSE/i.test(lastLogs)) {
        continue;
      }
      throw new Error(`Chavanni web failed to start:\n${lastLogs}`);
    }
    throw new Error(
      `Chavanni web could not bind a free port after 5 attempts:\n${lastLogs}`
    );
  } catch (err) {
    await stopServerProcess(probe);
    await watcher.close();
    removeTempEnvironment(temp);
    throw err;
  }
}

export type DatasetKind = "default" | "empty" | "one_pan" | "two_pan" | "edge";

export interface StartServerOptions {
  dataset?: DatasetKind;
}

export async function disposeServer(server: AppServer): Promise<void> {
  await stopServerProcess(server);
  await server.watcher.close();
  removeTempEnvironment(server.temp);
}

export const test = base.extend<{ appServer: AppServer }>({
  appServer: async ({}, use) => {
    const server = await startServer();
    let testError: unknown;
    try {
      await use(server);
    } catch (err) {
      testError = err;
      throw err;
    } finally {
      let outsideError: unknown;
      try {
        server.assertNoOutside("during the test");
      } catch (err) {
        outsideError = err;
      }
      await disposeServer(server);
      if (outsideError && !testError) throw outsideError;
    }
  },
});

export { expect };
