import js from '@eslint/js'
import globals from 'globals'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'
import tseslint from 'typescript-eslint'
import { defineConfig, globalIgnores } from 'eslint/config'

export default defineConfig([
  globalIgnores(['dist']),
  {
    files: ['**/*.{ts,tsx}'],
    extends: [
      js.configs.recommended,
      tseslint.configs.recommended,
      reactHooks.configs.flat.recommended,
      reactRefresh.configs.vite,
    ],
    languageOptions: {
      ecmaVersion: 2020,
      globals: globals.browser,
    },
    // React Compiler is not enabled in this Vite app. Keep the core Hooks
    // rules from the recommended preset, but do not enforce compiler-only
    // restrictions against the existing non-compiler component patterns.
    rules: {
      'react-hooks/preserve-manual-memoization': 'off',
      'react-hooks/refs': 'off',
      'react-hooks/set-state-in-effect': 'off',
      'react-hooks/static-components': 'off',
    },
  },
  {
    // These modules intentionally colocate providers/components with hooks or
    // pure helpers. Fast Refresh remains enabled for ordinary component files.
    files: [
      'src/components/SidebarStatusStrip.tsx',
      'src/i18n/context.tsx',
      'src/themes/context.tsx',
    ],
    rules: {
      'react-refresh/only-export-components': 'off',
    },
  },
])
