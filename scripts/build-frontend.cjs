const fs = require('node:fs');
const path = require('node:path');

const root = path.resolve(__dirname, '..');
const source = path.join(root, 'frontend');
const output = path.join(source, 'dist');
const config = {
  apiUrl: process.env.PUZZLEFINDER_API_URL || '',
  supabaseUrl: process.env.PUZZLEFINDER_SUPABASE_URL || '',
  supabaseAnonKey: process.env.PUZZLEFINDER_SUPABASE_ANON_KEY || '',
};

const missing = Object.entries(config)
  .filter(([, value]) => !value)
  .map(([name]) => name);

if (missing.length) {
  throw new Error(`Missing frontend environment variables: ${missing.join(', ')}`);
}

fs.rmSync(output, { recursive: true, force: true });
function copyDirectory(from, to) {
  fs.mkdirSync(to, { recursive: true });
  for (const entry of fs.readdirSync(from, { withFileTypes: true })) {
    if (['dist', 'build.cjs', 'node_modules', '.vercel'].includes(entry.name)) continue;
    const sourcePath = path.join(from, entry.name);
    const outputPath = path.join(to, entry.name);
    if (entry.isDirectory()) copyDirectory(sourcePath, outputPath);
    else if (entry.isFile()) fs.copyFileSync(sourcePath, outputPath);
  }
}

copyDirectory(source, output);
fs.writeFileSync(
  path.join(output, 'config.js'),
  `window.PUZZLEFINDER_CONFIG = ${JSON.stringify(config)};\n`,
);
