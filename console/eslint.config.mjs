import next from "eslint-config-next/core-web-vitals";
import ts from "eslint-config-next/typescript";

const config = [
  ...next,
  ...ts,
  // The showcase build preload is CommonJS by necessity (node --require).
  { files: ["showcase/**/*.cjs"], rules: { "@typescript-eslint/no-require-imports": "off" } },
  { ignores: [".next/**", ".showcase/**", "node_modules/**", "playwright-report/**", "test-results/**"] },
];

export default config;
