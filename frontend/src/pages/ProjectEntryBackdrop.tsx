import { useEffect, useRef, useState } from "react";
import type { OceanEngine } from "../vendor/ascii-sharks/engine";

// Canvas rendering uses stackedlol/ascii-sharks, fff1af0. See the vendored MIT license.
export default function ProjectEntryBackdrop() {
  const canvas = useRef<HTMLCanvasElement>(null);
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    let disposed = false;
    let engine: OceanEngine | undefined;
    const dark = window.matchMedia("(prefers-color-scheme: dark)");
    const getTheme = () => {
      const theme = document.documentElement.dataset.theme;
      return theme === "dark" || (theme !== "light" && dark.matches) ? "dark" : "light";
    };
    const applyTheme = () => engine?.setTheme(getTheme());
    const applyPause = () => engine?.setStill(document.hidden);
    const observer = new MutationObserver(applyTheme);
    import("../vendor/ascii-sharks/engine").then(({ OceanEngine }) => {
      if (disposed || !canvas.current) return;
      engine = new OceanEngine(canvas.current, [
        { kind: "hammerhead", size: 1.77 },
        { kind: "classic", size: 1.44 },
        { kind: "mako", size: 1.2 },
      ], {
        theme: getTheme(), fish: 5, pointer: false, contain: true,
        clearCentre: true, still: document.hidden,
      });
      setLoaded(true);
      observer.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
      dark.addEventListener("change", applyTheme);
      document.addEventListener("visibilitychange", applyPause);
    }).catch(() => undefined); // The form still works without canvas support.
    return () => {
      disposed = true;
      observer.disconnect();
      dark.removeEventListener("change", applyTheme);
      document.removeEventListener("visibilitychange", applyPause);
      engine?.destroy();
    };
  }, []);

  return <canvas ref={canvas} aria-hidden="true" className={`project-entry-ocean${loaded ? " is-ready" : ""}`} />;
}
