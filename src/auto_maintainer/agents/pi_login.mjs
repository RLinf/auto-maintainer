// Copyright 2026 The RLinf Authors.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     https://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// pi's own sign-in to one subscription, without its terminal UI.
//
//     node pi_login.mjs <pi package folder> <provider id>
//
// pi signs in with `/login` inside its interactive UI, which also runs any shell
// command typed after `!`, so the service never shows that UI to anyone. This script
// calls pi's own login (`ModelRuntime.login` in `@earendil-works/pi-coding-agent`,
// or `AuthStorage.login` in legacy `@mariozechner/pi-coding-agent` installs) and
// relays it the way `agents/login.py` reads every CLI's sign-in: it prints the page
// to open, a device code when there is one, and a line asking to paste when it needs
// the code or the address the browser landed on; each line it reads from standard
// input is only ever that answer. pi stores the sign-in in `$HOME/.pi/agent/auth.json`.
// Nothing else is reachable from here: no prompt goes to a model and no command runs.

import { existsSync } from "node:fs";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { pathToFileURL } from "node:url";

const [pkg, providerId] = process.argv.slice(2);
if (!pkg || !providerId) {
  console.log("usage: pi_login.mjs <pi package folder> <provider id>");
  process.exit(2);
}

// Prefer the self-contained bundle entry so container logins need only the package folder.
const bundleEntry = join(pkg, "dist", "bundle", "index.js");
const entry = existsSync(bundleEntry) ? bundleEntry : join(pkg, "dist", "index.js");
const mod = await import(pathToFileURL(entry).href);

const input = createInterface({ input: process.stdin });
const queued = [];
const waiting = [];
let closed = false;
input.on("line", (line) => {
  const take = waiting.shift();
  if (take) take.resolve(line);
  else queued.push(line);
});
input.on("close", () => {
  closed = true;
  while (waiting.length) waiting.shift().reject(new Error("Input closed before sign-in finished"));
});
const nextLine = (signal) => {
  if (queued.length) return Promise.resolve(queued.shift());
  if (signal?.aborted) return Promise.reject(new Error("Login cancelled"));
  if (closed) return Promise.reject(new Error("Input closed before sign-in finished"));
  return new Promise((resolve, reject) => {
    const waiter = { resolve, reject };
    const onAbort = () => {
      const idx = waiting.indexOf(waiter);
      if (idx >= 0) waiting.splice(idx, 1);
      reject(new Error("Login cancelled"));
    };
    if (signal) signal.addEventListener("abort", onAbort, { once: true });
    waiter.resolve = (line) => {
      if (signal) signal.removeEventListener("abort", onAbort);
      resolve(line);
    };
    waiter.reject = (error) => {
      if (signal) signal.removeEventListener("abort", onAbort);
      reject(error);
    };
    waiting.push(waiter);
  });
};

const DEVICE_CODE = /\b([A-Z0-9]{4}-[A-Z0-9]{4,6})\b/;
const ask = async (question, signal) => {
  console.log(/paste/i.test(question) ? question : `${question} Paste it here:`);
  return (await nextLine(signal)).trim();
};

const loginModelRuntime = async () => {
  const runtime = await mod.ModelRuntime.create({
    allowModelNetwork: false,
    refreshOnCreate: false,
  });
  const provider = runtime.getProvider(providerId);
  if (!provider?.auth?.oauth) {
    console.log(`pi has no sign-in named ${providerId}`);
    process.exit(2);
  }
  const loginOptions = {};
  if (typeof mod.SettingsManager?.create === "function" && typeof mod.getAgentDir === "function") {
    const settings = mod.SettingsManager.create(process.cwd(), mod.getAgentDir(), {
      projectTrusted: false,
    });
    if (typeof settings.getOrCreateDeviceId === "function") {
      loginOptions.getDeviceId = () => settings.getOrCreateDeviceId();
    }
  }
  try {
    await runtime.login(
      providerId,
      "oauth",
      {
        notify(event) {
          if (event.type === "auth_url") {
            console.log(`Open ${event.url}`);
            const code = (event.instructions ?? "").match(DEVICE_CODE);
            if (code) console.log(code[1]);
            else if (event.instructions) console.log(event.instructions);
          } else if (event.type === "device_code") {
            console.log(`Open ${event.verificationUri}`);
            console.log(event.userCode);
            console.log("Waiting for sign-in...");
          } else if (typeof event.message === "string" && event.message) {
            console.log(event.message);
          }
        },
        async prompt(request) {
          if (request.type === "select") {
            // Headless sign-in: pick the non-browser method when one exists (copy_code for
            // Anthropic, device_code for OpenAI Codex), matching `pi auth login --no-browser`.
            const [first, ...others] = request.options ?? [];
            const choice = others[0] ?? first;
            if (!choice) throw new Error(`No login option available for ${providerId}`);
            return choice.id;
          }
          if (request.type === "text" && /\bblank\b/i.test(request.message ?? "")) {
            // GitHub Copilot's only optional question is an Enterprise domain: github.com.
            return "";
          }
          const promptText =
            request.message ||
            "Paste the code, or the whole localhost address the browser landed on, here:";
          return ask(promptText, request.signal);
        },
      },
      loginOptions,
    );
  } catch (error) {
    if (!(mod.CredentialSynchronizationError && error instanceof mod.CredentialSynchronizationError)) {
      throw error;
    }
  }
  await runtime.settleCredentialWrites?.();
  console.log(`Signed in to ${provider.auth.oauth.name || provider.name}.`);
};

const loginLegacyAuthStorage = async () => {
  const storage = mod.AuthStorage.create();
  const provider = storage.getOAuthProviders().find((p) => p.id === providerId);
  if (!provider) {
    console.log(`pi has no sign-in named ${providerId}`);
    process.exit(2);
  }
  await storage.login(providerId, {
    onAuth: ({ url, instructions }) => {
      console.log(`Open ${url}`);
      const code = (instructions ?? "").match(DEVICE_CODE);
      if (code) console.log(code[1]);
      if (provider.usesCallbackServer) {
        console.log("After you sign in, the browser goes to a localhost address that does not load on your computer.");
      }
    },
    onManualCodeInput: () => ask("Paste the code, or the whole localhost address the browser landed on, here:"),
    onPrompt: async ({ message, allowEmpty }) => {
      // GitHub Copilot's only optional question is an Enterprise domain: github.com.
      if (allowEmpty) return "";
      return ask(message);
    },
    onSelect: async () => undefined,
    onProgress: (message) => {
      if (typeof message === "string") console.log(message);
    },
  });
  console.log(`Signed in to ${provider.name}.`);
};

try {
  if (typeof mod.ModelRuntime?.create === "function") {
    await loginModelRuntime();
  } else if (typeof mod.AuthStorage?.create === "function") {
    await loginLegacyAuthStorage();
  } else {
    console.log("pi package exports neither ModelRuntime nor AuthStorage");
    process.exit(2);
  }
  process.exit(0);
} catch (error) {
  console.log(`The sign-in failed: ${error instanceof Error ? error.message : String(error)}`);
  process.exit(1);
}
