// Make a throwaway DSH profile in an empty directory: `node install.mjs <directory>`.
//
//   <directory>/dsh      DSH's own packages from package-lock.json, and host.mjs
//   <directory>/bundle   TeamUp's plugin, from its packed tarball, with its own dependencies
//
// The two trees are separate and joined by a link, as in a real profile: the bundle's code can
// reach only the packages it declares, never the MCP client that DSH carries for itself.

import { execSync } from 'node:child_process';
import { copyFileSync, mkdirSync, readFileSync, realpathSync, symlinkSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
const PLUGIN = join(HERE, '../../../client/shared/harnesses/dsh-wake-plugin');
const QUIET = '--no-audit --no-fund --no-update-notifier --ignore-scripts';

const npm = (command, cwd) => execSync(`npm ${command}`, { cwd, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] });

export function installProfile(directory) {
  const root = realpathSync(directory);
  const dsh = join(root, 'dsh');
  const bundle = join(root, 'bundle');
  mkdirSync(dsh);
  mkdirSync(bundle);
  for (const name of ['package.json', 'package-lock.json', 'host.mjs']) copyFileSync(join(HERE, name), join(dsh, name));
  npm(`ci ${QUIET}`, dsh);

  const report = JSON.parse(npm(`pack --json --pack-destination "${bundle}"`, PLUGIN));
  const { filename } = Array.isArray(report) ? report[0] : Object.values(report)[0];
  writeFileSync(join(bundle, 'package.json'), '{"private":true}\n');
  npm(`install ${QUIET} "./${filename}"`, bundle);

  const installed = join(bundle, 'node_modules', 'teamup-dsh-wake');
  symlinkSync(installed, join(dsh, 'node_modules', 'teamup-dsh-wake'), 'junction');
  const manifest = JSON.parse(readFileSync(join(installed, 'package.json'), 'utf8'));
  return {
    host: join(dsh, 'host.mjs'),
    patch: readFileSync(join(installed, manifest.dsh.bundle.patch), 'utf8'),
  };
}

if (process.argv[1] && realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url))) {
  process.stdout.write(`${JSON.stringify(installProfile(process.argv[2]))}\n`);
}
