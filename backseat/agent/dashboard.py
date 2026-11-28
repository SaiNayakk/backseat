"""Web dashboard HTML template and security headers."""

_HTML = {
    "Content-Type": "text/html; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}

_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Backseat Dashboard</title>
<style>
  :root {
    --bg: #0c0c0e;
    --panel-bg: #141418;
    --panel-header-bg: #18181e;
    --border: #2a2a32;
    --border-light: #383844;
    --accent: #7c6af7;
    --accent-hover: #9687ff;
    --text: #e0e0e6;
    --text-dim: #717182;
    --text-muted: #4e4e5d;
    --c-green: #4caf50;
    --c-yellow: #f0a500;
    --c-red: #e05555;
    --c-blue: #5dade2;
    --c-cyan: #38d39f;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background: var(--bg);
    color: var(--text);
    font-family: 'JetBrains Mono', 'Fira Code', 'Cascadia Code', 'SF Mono', Menlo, Consolas, monospace;
    font-size: 13px;
    line-height: 1.5;
    min-height: 100vh;
    padding: clamp(0.75rem, 2vw, 1.75rem);
    display: flex;
    flex-direction: column;
    align-items: center;
  }
  .app-container {
    width: 100%;
    max-width: 1300px;
    display: flex;
    flex-direction: column;
    gap: 1rem;
  }
  /* Header Panel */
  .header-card {
    background: var(--panel-bg);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 0.75rem 1.1rem;
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.5rem;
  }
  .header-left {
    display: flex;
    align-items: center;
    gap: 0.85rem;
    flex-wrap: wrap;
  }
  .logo {
    color: var(--accent);
    font-weight: 700;
    font-size: 0.95rem;
    letter-spacing: 0.06em;
  }
  .conn-info {
    color: var(--text-dim);
    font-size: 0.85rem;
  }
  .header-right {
    font-size: 0.8rem;
    color: var(--text-dim);
    display: flex;
    align-items: center;
    gap: 0.4rem;
  }
  .header-right.err { color: var(--c-red); }

  /* 2-Column Grid Layout */
  .grid-layout {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1.1fr);
    gap: 1rem;
  }
  @media (max-width: 860px) {
    .grid-layout {
      grid-template-columns: 1fr;
    }
  }
  .col {
    display: flex;
    flex-direction: column;
    gap: 1rem;
  }

  /* Panels */
  .panel {
    background: var(--panel-bg);
    border: 1px solid var(--border);
    border-radius: 6px;
    display: flex;
    flex-direction: column;
    overflow: hidden;
  }
  .panel-title {
    color: var(--accent);
    font-weight: 700;
    font-size: 0.85rem;
    padding: 0.5rem 0.9rem;
    background: var(--panel-header-bg);
    border-bottom: 1px solid var(--border);
    display: flex;
    align-items: center;
    justify-content: space-between;
  }
  .panel-body {
    padding: 0.9rem;
    flex: 1;
  }

  /* Progress Bars */
  .bar-row {
    display: grid;
    grid-template-columns: 80px minmax(100px, 1fr) auto;
    align-items: center;
    gap: 0.8rem;
    margin-bottom: 0.75rem;
  }
  .bar-label {
    font-weight: 600;
    color: #fff;
  }
  .bar-track {
    background: #1e1e26;
    border-radius: 3px;
    height: 10px;
    overflow: hidden;
    position: relative;
    border: 1px solid #282834;
  }
  .bar-fill {
    height: 100%;
    border-radius: 2px;
    transition: width 0.4s ease, background-color 0.4s ease;
  }
  .bar-val {
    font-size: 0.85rem;
    text-align: right;
    white-space: nowrap;
  }

  /* System Metrics Info */
  .sys-info {
    margin-top: 0.6rem;
    padding-top: 0.6rem;
    border-top: 1px dashed var(--border);
    display: flex;
    flex-wrap: wrap;
    gap: 1.5rem;
    font-size: 0.85rem;
  }
  .sys-metric {
    display: flex;
    gap: 0.5rem;
  }
  .sys-metric .label {
    font-weight: 600;
    color: #fff;
  }
  .sys-metric .val {
    color: var(--c-cyan);
    font-weight: 500;
  }

  /* Tables */
  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.85rem;
  }
  th {
    text-align: left;
    color: var(--text-dim);
    font-weight: 600;
    padding: 0.35rem 0.5rem;
    border-bottom: 1px solid var(--border);
  }
  td {
    padding: 0.4rem 0.5rem;
    border-bottom: 1px solid #1a1a22;
  }
  tr:last-child td {
    border-bottom: none;
  }

  /* Badges & Dots */
  .dot {
    display: inline-block;
    width: 8px;
    height: 8px;
    border-radius: 50%;
    margin-right: 4px;
  }
  .dot.active { background: var(--c-green); box-shadow: 0 0 6px rgba(76, 175, 80, 0.4); }
  .dot.inactive { background: var(--text-muted); }
  .dot.crashed { background: var(--c-red); box-shadow: 0 0 6px rgba(224, 85, 85, 0.4); }

  .badge {
    display: inline-block;
    padding: 0.1rem 0.5rem;
    border-radius: 4px;
    font-size: 0.75rem;
    font-weight: 600;
  }
  .badge-running { background: rgba(76, 175, 80, 0.15); color: var(--c-green); border: 1px solid rgba(76, 175, 80, 0.3); }
  .badge-crashed { background: rgba(224, 85, 85, 0.15); color: var(--c-red); border: 1px solid rgba(224, 85, 85, 0.3); }
  .badge-stopped { background: #1e1e24; color: var(--text-dim); border: 1px solid var(--border); }

  /* Tunnel info */
  .tunnel-box {
    display: flex;
    flex-direction: column;
    gap: 0.5rem;
  }
  .tunnel-status-line {
    font-size: 0.9rem;
    font-weight: 600;
  }
  .tunnel-url {
    color: var(--accent);
    font-weight: 600;
    text-decoration: underline;
    word-break: break-all;
    font-size: 0.85rem;
    transition: color 0.2s;
  }
  .tunnel-url:hover {
    color: var(--accent-hover);
  }
  .hint-text {
    color: var(--text-dim);
    font-size: 0.8rem;
    margin-top: 0.4rem;
  }
  .hint-code {
    color: #fff;
    background: #1e1e26;
    padding: 0.15rem 0.4rem;
    border-radius: 3px;
    font-size: 0.8rem;
  }

  /* Footer */
  .footer {
    text-align: center;
    color: var(--text-muted);
    font-size: 0.75rem;
    margin-top: 0.5rem;
  }
</style>
</head>
<body>
<div class="app-container">
  <!-- Header -->
  <div class="header-card">
    <div class="header-left">
      <span class="logo">⬡ BACKSEAT</span>
      <span class="conn-info" id="hdr-conn">Phone Agent</span>
    </div>
    <div class="header-right" id="hdr-right">
      <span class="dot active"></span> <span id="hdr-updated">Connecting...</span>
    </div>
  </div>

  <!-- Body Grid -->
  <div class="grid-layout">
    <!-- Left Column: System + Cloudflare Tunnel -->
    <div class="col">
      <!-- System Panel -->
      <div class="panel">
        <div class="panel-title">System</div>
        <div class="panel-body">
          <div class="bar-row">
            <span class="bar-label">CPU</span>
            <div class="bar-track"><div class="bar-fill" id="cpu-fill" style="width: 0%;"></div></div>
            <span class="bar-val" id="cpu-val">—</span>
          </div>
          <div class="bar-row">
            <span class="bar-label">RAM</span>
            <div class="bar-track"><div class="bar-fill" id="ram-fill" style="width: 0%;"></div></div>
            <span class="bar-val" id="ram-val">—</span>
          </div>
          <div class="bar-row">
            <span class="bar-label">Storage</span>
            <div class="bar-track"><div class="bar-fill" id="disk-fill" style="width: 0%;"></div></div>
            <span class="bar-val" id="disk-val">—</span>
          </div>
          <div class="sys-info">
            <div class="sys-metric">
              <span class="label">Uptime</span>
              <span class="val" id="uptime-val">—</span>
            </div>
            <div class="sys-metric">
              <span class="label">Requests</span>
              <span class="val" id="requests-val">—</span>
            </div>
          </div>
        </div>
      </div>

      <!-- Cloudflare Tunnel Panel -->
      <div class="panel">
        <div class="panel-title">Cloudflare Tunnel</div>
        <div class="panel-body">
          <div class="tunnel-box" id="tunnel-content">
            <div style="color: var(--text-dim);">Checking tunnel...</div>
          </div>
        </div>
      </div>
    </div>

    <!-- Right Column: Processes + Apps -->
    <div class="col">
      <!-- Processes Panel -->
      <div class="panel">
        <div class="panel-title">Processes</div>
        <div class="panel-body" style="padding: 0.4rem 0.6rem;">
          <table>
            <thead>
              <tr>
                <th>Name</th>
                <th style="text-align: right; width: 65px; color: var(--c-yellow);">CPU%</th>
                <th style="text-align: right; width: 65px; color: var(--c-blue);">MEM%</th>
              </tr>
            </thead>
            <tbody id="procs-tbody">
              <tr><td colspan="4" style="color: var(--text-dim); text-align: center; padding: 1rem;">Loading...</td></tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- Apps Panel -->
      <div class="panel">
        <div class="panel-title">Apps</div>
        <div class="panel-body" style="padding: 0.6rem 0.8rem;">
          <div id="apps-container">
            <div style="color: var(--text-dim);">Loading apps...</div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <div class="footer">
    Backseat Terminal View • Polling every 2s
  </div>
</div>

<script>
// Public, read-only: everything comes from /public/status.
function barColor(pct) {
  if (pct >= 85) return 'var(--c-red)';
  if (pct >= 65) return 'var(--c-yellow)';
  return 'var(--c-green)';
}

function fmtUptime(s) {
  if (s == null) return '—';
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  if (d) return `${d}d ${h}h ${m}m`;
  if (h) return `${h}h ${m}m`;
  if (m) return `${m}m ${sec}s`;
  return `${sec}s`;
}

function esc(s) {
  const d = document.createElement('div');
  d.textContent = s == null ? '' : String(s);
  return d.innerHTML;
}

async function tick() {
  try {
    const h = await fetch('/public/status').then(r => r.json());
    const apps = h.apps;

    // Header info
    document.getElementById('hdr-conn').textContent = location.host;
    document.getElementById('hdr-right').className = 'header-right';
    document.getElementById('hdr-right').innerHTML = `<span class="dot active"></span> <span>Updated ${new Date().toLocaleTimeString()}</span>`;

    // CPU
    const cpuFill = document.getElementById('cpu-fill');
    const cpuVal = document.getElementById('cpu-val');
    const cpuPct = Math.min(100, Math.max(0, h.cpu_percent || 0));
    cpuFill.style.width = `${cpuPct}%`;
    cpuFill.style.backgroundColor = barColor(cpuPct);
    cpuVal.style.color = barColor(cpuPct);
    cpuVal.textContent = `${cpuPct.toFixed(0)}%`;

    // RAM
    const ramFill = document.getElementById('ram-fill');
    const ramVal = document.getElementById('ram-val');
    const ramPct = Math.min(100, Math.max(0, h.ram_percent || 0));
    ramFill.style.width = `${ramPct}%`;
    ramFill.style.backgroundColor = barColor(ramPct);
    ramVal.innerHTML = `<span style="color:${barColor(ramPct)}">${ramPct.toFixed(0)}%</span>  <span style="color:var(--text-dim);font-size:0.8rem">${h.ram_used_mb || 0}/${h.ram_total_mb || 0} MB</span>`;

    // Storage
    const diskFill = document.getElementById('disk-fill');
    const diskVal = document.getElementById('disk-val');
    const diskPct = Math.min(100, Math.max(0, h.storage_percent || 0));
    diskFill.style.width = `${diskPct}%`;
    diskFill.style.backgroundColor = barColor(diskPct);
    diskVal.innerHTML = `<span style="color:${barColor(diskPct)}">${diskPct.toFixed(0)}%</span>  <span style="color:var(--text-dim);font-size:0.8rem">${h.storage_used_gb || 0}/${h.storage_total_gb || 0} GB</span>`;

    // Uptime & Requests
    document.getElementById('uptime-val').textContent = fmtUptime(h.uptime_seconds);
    document.getElementById('requests-val').textContent = h.request_count || 0;

    // Tunnel Panel
    const tunnelEl = document.getElementById('tunnel-content');
    const t = h.tunnel || {};
    tunnelEl.innerHTML = t.active && t.hostnames.length ? `
      <div><span class="dot active"></span> <strong style="color:var(--c-green)">Active</strong> <span style="color:var(--text-dim);font-size:0.8rem">(Cloudflare named tunnel)</span></div>
      <table style="margin-top:0.4rem;"><tbody>
        ${t.hostnames.map(rt => `<tr><td><span class="dot ${rt.live ? 'active' : 'inactive'}"></span> ${esc(rt.hostname)}</td></tr>`).join('')}
      </tbody></table>` : '<div style="color:var(--text-dim);">○ No active tunnel</div>';

    // Processes
    const procsTbody = document.getElementById('procs-tbody');
    if (Array.isArray(h.processes) && h.processes.length > 0) {
      procsTbody.innerHTML = h.processes.slice(0, 8).map(p => {
        const cpu = p.cpu_percent || 0;
        const cpuColor = cpu > 50 ? 'var(--c-red)' : cpu > 20 ? 'var(--c-yellow)' : '#fff';
        return `<tr>
          <td style="color:#fff;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:180px;">${esc(p.name)}</td>
          <td style="text-align:right;color:${cpuColor};font-weight:500;">${cpu.toFixed(1)}</td>
          <td style="text-align:right;color:var(--c-blue);">${(p.mem_percent || 0).toFixed(1)}</td>
        </tr>`;
      }).join('');
    } else {
      procsTbody.innerHTML = '<tr><td colspan="3" style="color:var(--text-dim);text-align:center;">No processes reported</td></tr>';
    }

    // Apps
    const appsEl = document.getElementById('apps-container');
    if (Array.isArray(apps) && apps.length > 0) {
      appsEl.innerHTML = `
        <table>
          <thead>
            <tr>
              <th>Name</th>
              <th>Status</th>
              <th style="text-align:right">Uptime</th>
              <th style="text-align:right">Restarts</th>
            </tr>
          </thead>
          <tbody>
            ${apps.map(a => {
              const badgeClass = a.status === 'running' ? 'badge-running' : a.status === 'crashed' ? 'badge-crashed' : 'badge-stopped';
              return `<tr>
                <td style="font-weight:600;color:#fff;">${esc(a.name)}</td>
                <td><span class="badge ${badgeClass}">${esc(a.status)}</span></td>
                <td style="text-align:right;color:var(--text-dim);">${fmtUptime(a.uptime_seconds)}</td>
                <td style="text-align:right;color:var(--text-dim);">${esc(a.restart_count)}</td>
              </tr>`;
            }).join('')}
          </tbody>
        </table>`;
    } else {
      appsEl.innerHTML = `
        <div style="color:var(--text-dim);">No managed apps.</div>
        <div class="hint-text" style="margin-top:0.5rem;">Deploy one with:<br><span class="hint-code" style="display:inline-block;margin-top:0.25rem;">backseat deploy &lt;local&gt; &lt;remote&gt; --start "&lt;cmd&gt;"</span></div>`;
    }

  } catch (err) {
    const hdrRight = document.getElementById('hdr-right');
    if (hdrRight) {
      hdrRight.className = 'header-right err';
      hdrRight.innerHTML = `⚠ <span>Connection lost — retrying...</span>`;
    }
  }
}

tick();
setInterval(tick, 2000);
</script>
</body>
</html>"""
