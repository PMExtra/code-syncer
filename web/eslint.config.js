// @ts-check
import vueI18n from "@intlify/eslint-plugin-vue-i18n";
import pluginVue from "eslint-plugin-vue";
import globals from "globals";
import tseslint from "typescript-eslint";

export default tseslint.config(
  { ignores: ["node_modules/", "dist/", "package.json", "package-lock.json", "tsconfig.json"] },
  {
    settings: {
      "vue-i18n": { localeDir: "./src/locales/*.json", messageSyntaxVersion: "^11.0.0" },
    },
  },
  ...tseslint.configs.recommended,
  ...pluginVue.configs["flat/recommended"],
  ...vueI18n.configs.recommended,
  {
    files: ["**/*.{ts,vue}"],
    languageOptions: {
      globals: globals.browser,
      parserOptions: { parser: tseslint.parser, extraFileExtensions: [".vue"] },
    },
    rules: {
      // Every text comes from the locale files (REQ-UI-01, design §15.1).
      "@intlify/vue-i18n/no-raw-text": [
        "error",
        { ignorePattern: "^[-–—→:/()·,.#%+0-9\\s]+$", ignoreNodes: ["code"] },
      ],
      "@intlify/vue-i18n/no-missing-keys": "error",
      "@intlify/vue-i18n/no-v-html": "error",
      "vue/multi-word-component-names": "off",
      "vue/max-attributes-per-line": "off",
      "vue/singleline-html-element-content-newline": "off",
      "vue/html-self-closing": "off",
    },
  },
  {
    // Reported on the locale file itself; keys built at runtime are listed in ignores.
    files: ["src/locales/*.json"],
    rules: {
      "@intlify/vue-i18n/no-unused-keys": [
        "error",
        {
          src: "./src",
          extensions: [".ts", ".vue"],
          ignores: ["/^errors\\./", "/^enums\\./"],
        },
      ],
    },
  },
);
