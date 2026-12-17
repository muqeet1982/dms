import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/api/client";
import { toast } from "@/lib/toast";
import { Modal } from "../ui/Modal";

export function useAppInfo(platform = "android") {
  return useQuery({ queryKey: ["app-info", platform], queryFn: () => api.get(`/api/v1/app/${platform}`), staleTime: 300_000 });
}

export async function copyText(text: string) {
  try {
    await navigator.clipboard.writeText(text);
    toast.success("Link copied");
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text; document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); toast.success("Link copied"); } catch { toast.error("Copy failed — long-press the link to copy"); }
    ta.remove();
  }
}

/** The button to the app's page on Google Play — the website's only way to the app (owner, 17 Dec 2026: "only give open to
 *  download from playstore NOT the apk"). */
export function PlayStoreButton({ url, className = "btn btn-primary" }: { url: string; className?: string }) {
  return <a className={className} href={url} target="_blank" rel="noopener noreferrer"><i className="ti ti-brand-google-play me-2" />Get it on Google Play</a>;
}

/** Top-bar icon: the app on Google Play, with its QR code for a phone. */
export function AppQrButton() {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" className="d-flex align-items-center justify-content-center rounded-circle bg-transparent border-0" style={{ width: 34, height: 34 }} title="Get the app on Google Play" onClick={() => setOpen(true)}>
        <i className="ti ti-brand-google-play" style={{ fontSize: 19, color: "#5c5c5c" }} />
      </button>
      <AppQrModal open={open} onClose={() => setOpen(false)} />
    </>
  );
}

export function AppQrModal({ open, onClose }: { open: boolean; onClose: () => void }) {
  const info = useAppInfo();
  const d = info.data;
  return (
    <Modal open={open} onClose={onClose} title={<><i className="ti ti-device-mobile me-2 text-primary" />Get the DMS mobile app</>} size="sm"
      footer={d?.play_url ? <><button className="btn btn-outline-secondary" onClick={() => copyText(d.play_url)}><i className="ti ti-copy me-1" />Copy link</button><PlayStoreButton url={d.play_url} /></> : <button className="btn btn-light" onClick={onClose}>Close</button>}>
      {info.isLoading && <div className="text-center text-muted py-4">Loading…</div>}
      {d && (d.play_url ? (
        <div className="text-center">
          <img src={`${d.play_qr_url}&scale=7`} alt="QR code of the app on Google Play" style={{ width: 220, height: 220, imageRendering: "pixelated" }} className="border rounded p-1 bg-white" />
          <p className="fs-13 mt-2 mb-0">Scan with your phone camera to open Google Play.</p>
        </div>
      ) : <div className="text-center text-muted py-4">The app is not on Google Play yet.</div>)}
    </Modal>
  );
}

/** "Get the app" on the login page: Google Play, and its QR code for a phone. */
export function GetAppStrip() {
  const info = useAppInfo();
  const [open, setOpen] = useState(false);
  const d = info.data;
  if (!d?.play_url) return null;
  return (
    <div className="text-center mt-4 pt-3 border-top">
      <div className="fs-13 text-muted mb-2"><i className="ti ti-device-mobile me-1" />Using a phone? Get the DMS Android app</div>
      <div className="d-flex flex-wrap justify-content-center gap-2">
        <PlayStoreButton url={d.play_url} className="btn btn-sm btn-outline-primary" />
        <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => setOpen(true)}><i className="ti ti-qrcode me-1" />QR code</button>
      </div>
      <AppQrModal open={open} onClose={() => setOpen(false)} />
    </div>
  );
}
