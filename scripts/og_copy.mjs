// Builds app/og/copy.json, the words used by link previews of reports
// (app/og/__init__.py): verdict names, "words", "N of M engines flagged it",
// the tagline and language names, per site locale.
//
// The copy itself lives in the site's locale files; this script only extracts
// it, and uses Node's Intl for language names and number separators so the
// preview reads like the report page does. Rerun it when the site's verdict or
// share copy changes, then scripts/og_fonts.py for the glyphs:
//
//   node scripts/og_copy.mjs ../sloptotal-web/frontend/pseo/locales
//   python scripts/og_fonts.py <folder with the source fonts>

import { readFileSync, writeFileSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const dir = process.argv[2];
if (!dir) {
  console.error('usage: node scripts/og_copy.mjs <site>/frontend/pseo/locales');
  process.exit(2);
}
const root = join(dirname(fileURLToPath(import.meta.url)), '..');

// Every code app/language.py's detect_language can return, except "other".
const LANGUAGES = ['en', 'es', 'fr', 'de', 'pt', 'it', 'nl', 'pl', 'tr', 'ro', 'ca', 'id', 'vi', 'sv', 'da', 'fi', 'cs', 'hu', 'zh', 'ja', 'ru', 'uk', 'ko', 'ar', 'hi'];

const registry = JSON.parse(readFileSync(join(dir, 'registry.json'), 'utf8'));
const en = JSON.parse(readFileSync(join(dir, 'en.json'), 'utf8'));
const out = {};
for (const loc of registry) {
  const d = JSON.parse(readFileSync(join(dir, `${loc.code}.json`), 'utf8'));
  const pick = (get) => get(d) ?? get(en);
  const names = new Intl.DisplayNames([loc.hreflang], { type: 'language' });
  const parts = new Intl.NumberFormat(loc.hreflang).formatToParts(1234567.5);
  const digits = new Intl.NumberFormat(loc.hreflang, { useGrouping: false }).format(1234567890).slice(-10);
  out[loc.code] = {
    path: loc.path,
    ogLocale: loc.ogLocale,
    dir: loc.dir,
    siteName: pick((x) => x.siteName),
    verdicts: pick((x) => x.home?.bands)?.map((b) => b.label),
    words: pick((x) => x.report?.words),
    flagged: pick((x) => x.report?.share?.imageFlagged),
    tagline: pick((x) => x.report?.share?.imageTagline),
    reportTitle: pick((x) => x.report?.metaTitle),
    group: parts.find((p) => p.type === 'group')?.value ?? ',',
    // Digits as the locale writes them, "0" to "9" (Arabic uses ٠ to ٩).
    digits: [...'0123456789'].map((n) => digits['1234567890'.indexOf(n)]).join(''),
    languages: Object.fromEntries(LANGUAGES.map((c) => [c, names.of(c)])),
  };
}
writeFileSync(join(root, 'app/og/copy.json'), `${JSON.stringify(out, null, 1)}\n`);
console.log(`wrote ${Object.keys(out).length} locales`);
