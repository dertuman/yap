// The owner's spelling vocabulary, the same one Yap's dictation, Pushkin and the command centre use:
//   ~/Library/Application Support/Yap/vocabulary/words.txt   names + "heard -> written" fixes
//   ~/Library/Application Support/Yap/vocabulary/repos.txt   spoken repo names -> folder names
// Same rules as Sources/Vocabulary.swift and scripts/vocab: a bare line is a name for Whisper's
// prompt (first 16 only), fixes match whole words in any case, longer phrases first, words.txt
// before repos.txt, a lowercase fix keeps the capital of what it replaces. Re-read when a file changes.
import { readFileSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';

const DIR = process.env.YAP_VOCAB_DIR || join(homedir(), 'Library/Application Support/Yap/vocabulary');
const MAX_TERMS = 16;

function parse(text) {
  const terms = [];
  const pairs = [];
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith('#')) continue;
    const parts = line.split('->');
    if (parts.length === 2) {
      const heard = parts[0].trim();
      if (heard) pairs.push([heard, parts[1].trim()]);
    } else if (parts.length === 1) terms.push(line);
  }
  return { terms, pairs };
}

const escape = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

function compile(pairs) {
  return [...pairs]
    .sort((a, b) => b[0].length - a[0].length)
    .map(([heard, written]) => ({
      pattern: new RegExp(`(?<![\\p{L}\\p{N}])${heard.split(/\s+/).filter(Boolean).map(escape).join('\\s+')}(?![\\p{L}\\p{N}])`, 'giu'),
      written,
    }));
}

/** One vocabulary from file texts, in order (words.txt, then repos.txt). */
export function vocabulary(...files) {
  const terms = [];
  const seen = new Set();
  const fixes = [];
  for (const text of files) {
    const p = parse(text || '');
    for (const t of p.terms) {
      if (!seen.has(t.toLowerCase())) {
        seen.add(t.toLowerCase());
        terms.push(t);
      }
    }
    fixes.push(...compile(p.pairs));
  }
  const names = terms.slice(0, MAX_TERMS);
  return {
    terms: names,
    prompt() {
      if (!names.length) return '';
      const list = names.length === 1 ? names[0] : `${names.slice(0, -1).join(', ')} and ${names.at(-1)}`;
      return `I talk about my projects: ${list}.`;
    },
    apply(text) {
      let out = text || '';
      for (const { pattern, written } of fixes) {
        out = out.replace(pattern, (m) =>
          written === written.toLowerCase() && !/[-_]/.test(written) && /^\p{Lu}/u.test(m)
            ? written.charAt(0).toUpperCase() + written.slice(1)
            : written,
        );
      }
      return out;
    },
  };
}

let cached = null;
let stamp = '';

/** The current vocabulary, re-read when words.txt or repos.txt changes. */
export function load() {
  const read = (name) => {
    try {
      const p = join(DIR, name);
      return { text: readFileSync(p, 'utf8'), m: statSync(p).mtimeMs };
    } catch {
      return { text: '', m: 0 };
    }
  };
  const words = read('words.txt');
  const repos = read('repos.txt');
  const now = `${words.m}:${repos.m}`;
  if (!cached || now !== stamp) {
    cached = vocabulary(words.text, repos.text);
    stamp = now;
  }
  return cached;
}
