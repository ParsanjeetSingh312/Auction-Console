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

/** The two faces the Enter screen is set in. */
const GATE_FONTS = [/russo-one-400-latin-(?!ext-)/, /chakra-petch-400-latin-(?!ext-)/];

/**
 * On `/` only, ask for the landing's own files while the main script is still
 * downloading. Routes are lazy, so without this the browser learns what the
 * landing needs only after the main script has arrived and run: one more trip
 * to the server before anything can be painted.
 *
 * Only what the landing imports directly. Its dynamic imports (the stadium,
 * the trophy, three.js) wait for a visitor, as before.
 */
export function preloadLanding() {
  return {
    name: "auctoniq:preload-landing",
    apply: "build",
    transformIndexHtml: {
      order: "post",
      handler(html, { bundle }) {
        if (!bundle) return html;
        const files = Object.values(bundle);
        const landing = files.find(
          (f) => f.type === "chunk" && f.facadeModuleId?.replace(/\\/g, "/").endsWith("/pages/Auctiq.tsx"),
        );
        if (!landing) throw new Error("preloadLanding: the landing's chunk was not found");

        const scripts = new Set();
        const sheets = new Set();
        const walk = (name) => {
          const chunk = bundle[name];
          if (!chunk || chunk.type !== "chunk" || chunk.isEntry || scripts.has(name)) return;
          scripts.add(name);
          chunk.viteMetadata?.importedCss.forEach((css) => sheets.add(css));
          chunk.imports.forEach(walk);
        };
        walk(landing.fileName);
        const fonts = files
          .map((f) => f.fileName)
          .filter((name) => GATE_FONTS.some((face) => face.test(name)));
        if (fonts.length !== GATE_FONTS.length) throw new Error("preloadLanding: a gate font was not found");

        const list = [
          ...fonts.map((f) => ["preload", f, "font"]),
          ...[...sheets].map((f) => ["preload", f, "style"]),
          ...[...scripts].map((f) => ["modulepreload", f, ""]),
        ];
        const script =
          `<script>if(location.pathname==="/")${JSON.stringify(list)}.forEach(function(p){` +
          `var l=document.createElement("link");l.rel=p[0];l.crossOrigin="";if(p[2])l.as=p[2];` +
          `l.href="/"+p[1];document.head.appendChild(l)})</script>`;
        // After the title and description, before the main script and style sheet.
        return html.replace(/(\n\s*)(<script type="module")/, (_, gap, tag) => `${gap}${script}${gap}${tag}`);
      },
    },
  };
}
