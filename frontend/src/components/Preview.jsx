import { useEffect, useRef, useState } from "react";
import { api, url } from "../api.js";
import { DesktopIcon, ExternalIcon, PhoneIcon, TabletIcon } from "./icons.jsx";

const DEVICES = {
  desktop: { width: "100%", label: "Desktop", Icon: DesktopIcon },
  tablet: { width: "820px", label: "Tablet", Icon: TabletIcon },
  mobile: { width: "390px", label: "Mobile", Icon: PhoneIcon },
};

export default function Preview({ projectId, version, latest, reloadKey, busy, tierLabel, picking, selection, onSelect, onStop, scrollCommand }) {
  const frameRef = useRef(null);
  const scrollY = useRef(0);
  const [device, setDevice] = useState("desktop");
  const [flash, setFlash] = useState(false);
  const src = url(`/preview/${projectId}/?v=${version}&r=${reloadKey}`);

  const post = (msg) => frameRef.current?.contentWindow?.postMessage({ source: "vox-build-host", ...msg }, "*");

  useEffect(() => {
    const onMessage = (e) => {
      if (e.source !== frameRef.current?.contentWindow) return;
      if (e.data?.source !== "vox-build") return;
      if (e.data.type === "select") onSelect(e.data.selection);
      else if (e.data.type === "scroll") scrollY.current = e.data.y;
      // Where each photo sits on the page, so Vox understands "the image on the left".
      else if (e.data.type === "layout") api.layout(projectId, e.data.images).catch(() => {});
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [onSelect, projectId]);

  useEffect(() => {
    post({ type: "pick", on: picking });
  }, [picking]);
  useEffect(() => {
    post({ type: "highlight", path: selection?.path || null });
  }, [selection]);
  // Vox's scroll_to: "scroll to the menu", "next section", "top".
  useEffect(() => {
    if (scrollCommand) post({ type: "scroll-section", vox_id: scrollCommand.vox_id, id: scrollCommand.id, direction: scrollCommand.direction });
  }, [scrollCommand]);

  useEffect(() => {
    if (reloadKey === 0) return;
    setFlash(true);
    const t = setTimeout(() => setFlash(false), 900);
    return () => clearTimeout(t);
  }, [reloadKey]);

  const onLoad = () => {
    post({ type: "scroll-to", y: scrollY.current });
    post({ type: "pick", on: picking });
    post({ type: "highlight", path: selection?.path || null });
  };

  return (
    <section className="preview" aria-label="Website preview">
      <div className="preview-bar">
        <div className="segmented" role="group" aria-label="Preview size">
          {Object.entries(DEVICES).map(([id, { label, Icon }]) => (
            <button key={id} className={id === device ? "is-on" : ""} onClick={() => setDevice(id)} aria-pressed={id === device} title={label}>
              <Icon /> <span>{label}</span>
            </button>
          ))}
        </div>
        <div className="address" title="Preview address">
          <span className="address-path">/preview/{projectId}/</span>
          <span className="address-version">
            v{version}
            {latest > version ? ` of ${latest}` : ""}
          </span>
        </div>
        <a className="icon-btn" href={url(`/preview/${projectId}/`)} target="_blank" rel="noreferrer" title="Open in a new tab" aria-label="Open in a new tab">
          <ExternalIcon />
        </a>
      </div>

      <div className="stage">
        <div className={`frame ${flash ? "is-updated" : ""} ${picking ? "is-picking" : ""}`} style={{ width: DEVICES[device].width }}>
          {busy && (
            <div className="frame-status" role="status">
              <span className="progress" aria-hidden="true" />
              <span className="frame-status-text">
                <strong>{tierLabel[busy.tier] || "Vox"}</strong> is working on "{busy.instruction}"
              </span>
              {onStop && <button className="btn small stop-btn" onClick={onStop}>Stop</button>}
            </div>
          )}
          {picking && !busy && (
            <div className="frame-status is-picking" role="status">
              <span className="frame-status-text">Click any element on the page, then say what to change about it.</span>
            </div>
          )}
          <iframe ref={frameRef} key={src} src={src} title="Website preview" onLoad={onLoad} />
        </div>
      </div>
    </section>
  );
}
