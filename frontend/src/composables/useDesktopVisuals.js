import { onScopeDispose, readonly, ref } from 'vue'

const desktopVisualQuery = '(min-width: 761px) and (hover: hover) and (pointer: fine)'

export function useDesktopVisuals() {
  const media = typeof window === 'undefined' ? null : window.matchMedia?.(desktopVisualQuery)
  const matches = ref(Boolean(media?.matches))
  const sync = event => { matches.value = event.matches }
  media?.addEventListener('change', sync)
  onScopeDispose(() => media?.removeEventListener('change', sync))
  return readonly(matches)
}
