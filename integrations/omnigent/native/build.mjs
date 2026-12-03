// Bundle the existing Factory UI with the pinned, patched Omnigent SDK.
import { readFile, writeFile } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { execFileSync } from "node:child_process";

if (process.argv.length !== 3) throw new Error("Usage: node build.mjs /path/to/patched/omnigent");
const here = dirname(fileURLToPath(import.meta.url));
const factory = resolve(here, "../../..");
const sdk = resolve(process.argv[2], "sdks/web-extension/src/index.ts");
const sdkSource = await readFile(sdk, "utf8");
if (!sdkSource.includes('request("factory.board"')) throw new Error("Apply the Factory board overlay first.");
const output = join(here, "src/omnigent_factory_board/dist");
const web = join(factory, "factory/web");
const body = (await readFile(join(web, "index.html"), "utf8")).match(/<body>([\s\S]*?)<\/body>/i);
if (!body) throw new Error("Factory board body was not found");
execFileSync("npx", [
  "--yes", "esbuild@0.25.12", join(here, "web/main.ts"), "--bundle",
  "--format=iife", "--target=es2022", "--minify",
  `--alias:@omnigent/extension-sdk=${sdk}`, `--alias:@factory/board=${join(web, "app.js")}`,
  `--define:FACTORY_BOARD_BODY=${JSON.stringify(body[1])}`,
  `--banner:js=/* Includes Omnigent Web Extension SDK. Copyright 2026 Databricks, Inc. Apache-2.0. */`,
  `--outfile=${join(output, "extension.js")}`,
], { stdio: "inherit" });
const css = await readFile(join(web, "app.css"), "utf8");
const overrides = await readFile(join(here, "web/native.css"), "utf8");
await writeFile(join(output, "extension.css"), css + "\n" + overrides);
