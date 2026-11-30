// The live board feed for dashboard/public/live.html, behind the DASHBOARD_PASSWORD env var.
// The engine (titan/activity.py) uploads titan/activity.json to this project's Blob store whenever a number changes
// (it looks every 5 minutes in the day). The blob's address never changes, so it is looked up once per warm function
// and remembered: a page that refreshes every minute costs no Blob operations beyond the read itself.
import { head, list } from "@vercel/blob";

const PATH = "titan/activity.json";
let blobUrl = null;

async function locate() {
  if (blobUrl) return blobUrl;
  try {
    blobUrl = (await head(PATH)).url;
  } catch {
    const { blobs } = await list({ prefix: PATH, limit: 10 });
    if (!blobs.length) return null;
    blobs.sort((a, b) => new Date(b.uploadedAt) - new Date(a.uploadedAt));
    blobUrl = blobs[0].url;
  }
  return blobUrl;
}

export default async function handler(req, res) {
  res.setHeader("Cache-Control", "no-store");
  const expected = process.env.DASHBOARD_PASSWORD || "";
  const given = req.headers["x-dashboard-key"] || "";
  if (!expected) return res.status(500).json({ error: "DASHBOARD_PASSWORD is not set on the Vercel project" });
  if (given !== expected) return res.status(401).json({ error: "wrong password" });
  if (!process.env.BLOB_READ_WRITE_TOKEN) return res.status(500).json({ error: "Blob store not connected to this project" });
  try {
    const url = await locate();
    if (!url) return res.status(404).json({ error: "no live board yet: run `make live-board` on the machine that runs the engine" });
    let r = await fetch(`${url}?t=${Date.now()}`, { cache: "no-store" });
    if (!r.ok) { blobUrl = null; return res.status(502).json({ error: `blob fetch failed: ${r.status}` }); }
    res.setHeader("Content-Type", "application/json");
    return res.status(200).send(await r.text());
  } catch (e) {
    blobUrl = null;
    return res.status(500).json({ error: String(e && e.message || e).slice(0, 300) });
  }
}
