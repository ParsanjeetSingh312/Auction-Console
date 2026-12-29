/**
 * deliver.js
 * Two build steps about getting the site to a phone quickly.
 *
 * Plain JavaScript with types beside it, so the build needs no Node typings.
 */
import { readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { promisify } from "node:util";
import { brotliCompress, constants } from "node:zlib";

const compress = promisify(brotliCompress);

/** Below this a compressed copy saves less than a packet. */
const MIN_BYTES = 1024;

/**
 * Write `name.br` beside every script, style sheet and page. Done here once, at
 * the highest setting, so the server never spends a request compressing; it
 * picks the copy in api/static_files.py.
 */
export function brotliCopies() {
  return {
    name: "auctoniq:brotli-copies",
    apply: "build",
    enforce: "post",
    async writeBundle(options, bundle) {
      await Promise.all(
        Object.keys(bundle)
          .filter((name) => /\.(js|css|html|svg|json)$/.test(name))
          .map(async (name) => {
            const file = join(options.dir, name);
            const source = await readFile(file);
            if (source.length < MIN_BYTES) return;
            const packed = await compress(source, {
              params: {
                [constants.BROTLI_PARAM_MODE]: constants.BROTLI_MODE_TEXT,
                [constants.BROTLI_PARAM_QUALITY]: constants.BROTLI_MAX_QUALITY,
                [constants.BROTLI_PARAM_SIZE_HINT]: source.length,
              },
            });
            await writeFile(`${file}.br`, packed);
          }),
      );
    },
  };
}

/** Embed the first frame's typeface in the page (see index.html). */
export function firstFrameFont() {
  const slot = "%FIRST_FRAME_FONT%";
  return {
    name: "auctoniq:first-frame-font",
    transformIndexHtml: {
      order: "pre",
      async handler(html) {
        if (!html.includes(slot)) throw new Error("firstFrameFont: index.html has no place for it");
        const font = await readFile(new URL("../fonts/chakra-petch-400-latin.woff2", import.meta.url));
        return html.replace(slot, `data:font/woff2;base64,${font.toString("base64")}`);
      },
    },
  };
}

/** The two faces the Enter screen is set in. */
const GATE_FONTS = [/russo-one-400-latin-(?!ext-)/, /chakra-petch-400-latin-(?!ext-)/];

/** Everything a chunk imports directly, and their style sheets. */
function filesOf(bundle, chunk) {
  const scripts = new Set();
  const sheets = new Set();
  const walk = (name) => {
    const next = bundle[name];
    if (!next || next.type !== "chunk" || next.isEntry || scripts.has(name)) return;
    scripts.add(name);
    next.viteMetadata?.importedCss.forEach((css) => sheets.add(css));
    next.imports.forEach(walk);
  };
  walk(chunk.fileName);
  return { scripts: [...scripts], sheets: [...sheets] };
}

/**
 * Runs in the page (as text, so it stays plain and self-contained), after the
 * first frame it draws itself on a phone (index.html). As ordinary tags in the
 * head, the style sheet would hold that frame up until it had arrived.
 *
 * The main script runs only once the style sheet is in, so the app is never
 * seen without its styles. `/` also gets the landing's own files up front:
 * routes are lazy, and they would otherwise be discovered a round trip late.
 */
function boot(main, sheets, landing) {
  const add = (tag, props) => document.head.appendChild(Object.assign(document.createElement(tag), props));
  let waiting = sheets.length;
  const run = () => {
    if (--waiting === 0) add("script", { type: "module", crossOrigin: "", src: main });
  };
  sheets.forEach((href) => add("link", { rel: "stylesheet", crossOrigin: "", href, onload: run, onerror: run }));
  add("link", { rel: "modulepreload", crossOrigin: "", href: main });
  if (location.pathname === "/") {
    landing.forEach(([rel, as, href]) => add("link", as ? { rel, as, crossOrigin: "", href } : { rel, crossOrigin: "", href }));
  }
}

/**
 * Replace the main script and style sheet tags with `boot`, above. The landing's
 * list is only what it imports directly: its dynamic imports (the stadium, the
 * trophy, three.js) wait for a visitor, as before.
 */
export function bootAfterFirstFrame() {
  const slot = "<!--app-->";
  return {
    name: "auctoniq:boot-after-first-frame",
    apply: "build",
    transformIndexHtml: {
      order: "post",
      handler(html, { bundle }) {
        if (!bundle) return html;
        const files = Object.values(bundle);
        const page = files.find(
          (f) => f.type === "chunk" && f.facadeModuleId?.replace(/\\/g, "/").endsWith("/pages/Auctiq.tsx"),
        );
        const fonts = files
          .map((f) => f.fileName)
          .filter((name) => GATE_FONTS.some((face) => face.test(name)));

        let main = "";
        const sheets = [];
        const rest = html
          .replace(/\n\s*<script type="module"[^>]* src="([^"]+)"><\/script>/, (_, src) => ((main = src), ""))
          .replace(/\n\s*<link rel="stylesheet"[^>]* href="([^"]+)">/g, (_, href) => (sheets.push(href), ""));

        // A build that would ship a page without its app, or a slower one, fails.
        if (!page) throw new Error("bootAfterFirstFrame: the landing's chunk was not found");
        if (fonts.length !== GATE_FONTS.length) throw new Error("bootAfterFirstFrame: a gate font was not found");
        if (!main || !sheets.length || !rest.includes(slot)) throw new Error("bootAfterFirstFrame: index.html is not as expected");

        const own = filesOf(bundle, page);
        const landing = [
          ...fonts.map((f) => ["preload", "font", `/${f}`]),
          ...own.sheets.map((f) => ["preload", "style", `/${f}`]),
          ...own.scripts.map((f) => ["modulepreload", "", `/${f}`]),
        ];
        const args = [main, sheets, landing].map((value) => JSON.stringify(value)).join(",");
        return rest.replace(slot, () => `<script>(${boot.toString()})(${args})</script>`);
      },
    },
  };
}
