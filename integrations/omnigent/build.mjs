// Bundles the official SDK directly from an operator-supplied upstream checkout.
import { copyFile, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { execFileSync } from "node:child_process";

if (process.argv.length !== 3) {
  throw new Error("Usage: node build.mjs /path/to/omnigent");
}
const here = dirname(fileURLToPath(import.meta.url));
const sdk = resolve(process.argv[2], "sdks/web-extension/src/index.ts");
const output = join(here, "src/omnigent_factory_extension/dist");
const temporary = await mkdtemp(join(tmpdir(), "omnigent-factory-bundle-"));
try {
  const bundle = join(temporary, "extension.js");
  execFileSync("npx", [
    "--yes", "esbuild@0.25.12", join(here, "web/main.ts"), "--bundle",
    "--format=iife", "--target=es2022", "--minify",
    `--alias:@omnigent/extension-sdk=${sdk}`, `--outfile=${bundle}`,
  ], { stdio: "inherit" });
  await writeFile(join(output, "extension.js"), [
    "/* Factory extension. Includes the Omnigent Web Extension SDK,",
    " * Copyright 2026 Databricks, Inc., Apache-2.0. See LICENSE-omnigent. */",
    await readFile(bundle, "utf-8"),
  ].join("\n"));
  await copyFile(join(here, "web/style.css"), join(output, "extension.css"));
} finally {
  await rm(temporary, { recursive: true, force: true });
}
