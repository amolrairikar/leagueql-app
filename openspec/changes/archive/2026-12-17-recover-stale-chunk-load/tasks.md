## 1. Automatic reload

- [x] 1.1 Add `frontend/src/lib/chunk-reload.ts` (listener installer, `isStaleChunkError`) with
  unit tests in `lib/__tests__` covering first failure, within 60s, after 60s, offline and
  throwing storage; verify with `npx vitest run src/lib`
- [x] 1.2 Install the listener in `frontend/src/app/main.tsx` before render; verify with
  `npm run build:ci`

## 2. Fallback

- [x] 2.1 Render the new-version fallback in `components/error-boundary.tsx` for stale chunk
  errors; extend `components/__tests__/error-boundary.test.tsx` for the message, Reload button,
  hidden raw error and unchanged generic fallback
- [x] 2.2 Update `app/__tests__/route-code-splitting.feature` and its steps for the online and
  offline failure scenarios; verify with `npx vitest run src/app`

## 3. Verification

- [x] 3.1 Run `npm run format:fix`, `npm run lint` and `npm run test:coverage`; all pass
- [x] 3.2 Against a production build (`npm run build` and `npx vite preview`), load the app,
  delete a not-yet-visited page chunk from `dist/assets`, navigate to it, and confirm one reload
  followed by the fallback with no loop
