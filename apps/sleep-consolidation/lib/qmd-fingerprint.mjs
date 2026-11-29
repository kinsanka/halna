import { createHash } from "node:crypto";
import { readFileSync, statSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const root = process.cwd();
const require = createRequire(join(root, "runtime", "package.json"));
const glob = require("fast-glob");
const yaml = require("yaml");
const { DEFAULT_GLOB, splitGlobMask } = await import(pathToFileURL(
  join(root, "runtime/node_modules/@tobilu/qmd/dist/store.js")
));
const config = yaml.parse(readFileSync(join(process.env.QMD_CONFIG_DIR, "index.yml"), "utf8"));
const hash = createHash("sha256");
const excluded = ["node_modules", ".git", ".cache", "vendor", "dist", "build"];

for (const name of ["navigation", "knowledge", "memories"]) {
  const collection = config.collections[name];
  hash.update(JSON.stringify([name, collection, config.models?.embed]));
  const files = glob.sync(splitGlobMask(collection.pattern || DEFAULT_GLOB), {
    cwd: collection.path,
    onlyFiles: true,
    followSymbolicLinks: false,
    dot: false,
    ignore: [...excluded.map(dir => `**/${dir}/**`), ...(collection.ignore || [])],
  });
  for (const file of files.sort()) {
    if (file.split("/").some(part => part.startsWith("."))) continue;
    const info = statSync(join(collection.path, file), { bigint: true });
    hash.update(JSON.stringify([file, info.mtimeNs.toString(), info.size.toString()]));
  }
}

console.log(hash.digest("hex"));
