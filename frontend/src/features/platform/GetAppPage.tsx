import { PlayStoreButton, copyText, useAppInfo } from "@/components/layout/AppQrModal";

/** Public page of the app: to Google Play, no APK (owner, 17 Dec 2026). No login needed. */
export function GetAppPage() {
  const info = useAppInfo();
  const d = info.data;
  return (
    <div className="min-vh-100 d-flex align-items-center justify-content-center" style={{ background: "#F8F9FA", padding: 16 }}>
      <div className="card shadow-sm border-0" style={{ width: "100%", maxWidth: 440 }}>
        <div className="card-body p-4 text-center">
          <div className="avatar avatar-lg bg-primary d-inline-flex align-items-center justify-content-center rounded mb-3" style={{ width: 56, height: 56 }}><i className="ti ti-device-mobile text-white fs-3" /></div>
          <h4 className="mb-1">DMS Mobile App</h4>
          <p className="text-muted fs-13">Orders, deliveries and collections on your phone</p>
          {info.isLoading && <div className="text-muted py-3">Loading…</div>}
          {d && !d.play_url && <div className="alert alert-warning">The app is not on Google Play yet.</div>}
          {d?.play_url && (
            <>
              <PlayStoreButton url={d.play_url} className="btn btn-primary btn-lg w-100 mb-2" />
              <button className="btn btn-outline-secondary w-100" onClick={() => copyText(d.play_url)}><i className="ti ti-copy me-1" />Copy link</button>
              <div className="d-none d-md-block mt-3"><img src={`${d.play_qr_url}&scale=5`} alt="QR code of the app on Google Play" style={{ width: 140, height: 140, imageRendering: "pixelated" }} /><div className="fs-11 text-muted">Scan on your phone</div></div>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
