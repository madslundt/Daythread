import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react(), {
    name: "compress-web-assets",
    enforce: "post",
    generateBundle: {
      // Compress after Vite rewrites dynamic imports and their preload dependencies.
      order: "post",
      async handler(_, bundle) {
        for (const asset of Object.values(bundle)) {
          if (!/\.(js|css)$/.test(asset.fileName)) continue;
          const content = asset.type === "chunk" ? asset.code : asset.source;
          const bytes = typeof content === "string" ? new TextEncoder().encode(content) : Uint8Array.from(content);
          const stream = new Blob([bytes]).stream().pipeThrough(new CompressionStream("gzip"));
          const source = new Uint8Array(await new Response(stream).arrayBuffer());
          this.emitFile({ type: "asset", fileName: asset.fileName + ".gz", source });
        }
      },
    },
  }],
  server: { proxy: { "/v1": "http://127.0.0.1:8787" } },
});
