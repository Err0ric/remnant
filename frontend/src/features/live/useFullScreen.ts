import { useCallback, useEffect, useState } from "react";

const REST = 480; // the rest of the page: header, filters, key numbers, both strips, the first rows
const LEAST = 420;

/** Full screen for a screen on the wall: the whole document, so lists that open over the
 * page still show, with the top bar and the rail hidden (`data-wall`, globals.css). `height`
 * is what the picture may take, or undefined when not full screen; no `toggle` where the
 * browser has no full screen. Leaving the page leaves full screen. */
export function useFullScreen(): { height: number | undefined; toggle?: () => void } {
  const [height, setHeight] = useState<number>();
  useEffect(() => {
    const root = document.documentElement;
    const read = () => {
      const on = document.fullscreenElement === root;
      root.toggleAttribute("data-wall", on);
      setHeight(on ? Math.max(LEAST, window.innerHeight - REST) : undefined);
    };
    document.addEventListener("fullscreenchange", read);
    window.addEventListener("resize", read);
    return () => {
      document.removeEventListener("fullscreenchange", read);
      window.removeEventListener("resize", read);
      root.removeAttribute("data-wall");
      if (document.fullscreenElement) void document.exitFullscreen();
    };
  }, []);
  const toggle = useCallback(() => {
    if (document.fullscreenElement) void document.exitFullscreen();
    // Refused by the browser's own settings: the page stays as it is.
    else document.documentElement.requestFullscreen().catch(() => undefined);
  }, []);
  return { height, toggle: document.fullscreenEnabled ? toggle : undefined };
}
