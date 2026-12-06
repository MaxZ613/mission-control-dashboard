import { createContext, useContext, type ReactNode } from "react";
import { useFullscreen, useFullscreenKeys, type Fullscreen } from "./useFullscreen";

const NONE: Fullscreen = {
  supported: false,
  isFullscreen: false,
  toggle: () => undefined,
  exit: () => undefined,
};

const FullscreenContext = createContext<Fullscreen>(NONE);

/** One `useFullscreen` for the whole app (one window subscription, not one per consumer), plus the F11 / Esc keys. */
export function FullscreenProvider({ children }: { children: ReactNode }) {
  const fullscreen = useFullscreen();
  useFullscreenKeys(fullscreen);
  return <FullscreenContext.Provider value={fullscreen}>{children}</FullscreenContext.Provider>;
}

/** The app's fullscreen state; "unsupported" outside a `FullscreenProvider`. */
export function useFullscreenState(): Fullscreen {
  return useContext(FullscreenContext);
}
