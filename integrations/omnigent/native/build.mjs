// Bundle the existing Factory UI with the pinned, patched Omnigent SDK.
import { readFile } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { execFileSync } from "node:child_process";

if (process.argv.length !== 3) throw new Error("Usage: node build.mjs /path/to/patched/omnigent");
const here = dirname(fileURLToPath(import.meta.url));
const sdk = resolve(process.argv[2], "sdks/web-extension/src/index.ts");
const sdkSource = await readFile(sdk, "utf8");
if (!sdkSource.includes('request("factory.board"')) throw new Error("Apply the Factory board overlay first.");
const output = join(here, "src/omnigent_factory_board/dist");
execFileSync("npx", [
  "--yes", "esbuild@0.25.12", join(here, "web/main.ts"), "--bundle",
  "--format=iife", "--target=es2022", "--minify",
  `--alias:@omnigent/extension-sdk=${sdk}`,
  `--banner:js=/* Includes Omnigent Web Extension SDK. Copyright 2026 Databricks, Inc. Apache-2.0. */`,
  `--outfile=${join(output, "extension.js")}`,
], { stdio: "inherit" });
