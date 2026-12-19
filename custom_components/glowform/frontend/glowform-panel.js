// Glowform panel in Home Assistant's sidebar: what's playing, on which lights, and the saved shows.
// Plain web component; talks to /api/glowform/* through hass.callApi (Home Assistant's own login).

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

class GlowformPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._status = null;
    this._error = null;
    this._busy = false;
    this._timer = null;
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first) this._refresh();
  }

  set narrow(v) { this._narrow = v; }
  set panel(v) { this._panel = v; }

  connectedCallback() {
    this._timer = setInterval(() => this._refresh(), 3000);
    this._render();
  }

  disconnectedCallback() {
    clearInterval(this._timer);
  }

  async _refresh() {
    if (!this._hass || this._busy) return;
    try {
      this._status = await this._hass.callApi("GET", "glowform/status");
      this._error = null;
    } catch (e) {
      this._error = (e && (e.body?.error || e.message)) || "Couldn't reach Glowform.";
    }
    this._render();
  }

  async _act(method, path, body) {
    this._busy = true;
    this._render();
    try {
      this._status = await this._hass.callApi(method, path, body);
      this._error = null;
    } catch (e) {
      this._error = (e && (e.body?.error || e.message)) || "That didn't work.";
    }
    this._busy = false;
    this._render();
  }

  _render() {
    const s = this._status;
    const playing = !!s?.playing;
    const shows = s?.shows || [];
    const lights = s?.lights || [];
    const problems = lights.filter((l) => l.ok === false);
    // What stopped the last show and when (#317), so one that ended overnight can be explained.
    const stop = !playing && s?.last_stop;
    const stopAt = stop?.at ? new Date(stop.at) : null;
    // The weekday alone only within the last six days; older stops say the date too.
    const recent = stopAt && Date.now() - stopAt.getTime() < 6 * 86400000;
    const stopWhen = stopAt && !isNaN(stopAt)
      ? stopAt.toLocaleString([], recent ? { weekday: "short", hour: "2-digit", minute: "2-digit" }
          : { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "";
    const stopLine = stop
      ? esc([stop.show ? `${stop.show} stopped` : "Stopped", stopWhen, stop.by ? `by ${stop.by}` : ""].filter(Boolean).join(" ")
          + (stop.reason ? `: ${stop.reason}` : "")) : "";

    const lightRows = lights.length
      ? lights.map((l) => {
          const state = l.ok === false ? "bad" : l.ok === true ? "good" : "idle";
          const kind = { twinkly: "Twinkly", wled: "WLED", pixel: "Pixel controller", ha_light: "Lamp" }[l.kind] || "";
          return `<li><span class="dot ${state}"></span><span class="grow">${esc(l.name)}</span><span class="muted">${esc(l.problem || kind)}</span></li>`;
        }).join("")
      : `<li class="muted">No lights yet.</li>`;

    const showRows = shows.length
      ? shows.map((sh) => {
          const isCurrent = sh.id === s.current;
          const live = isCurrent && playing;
          return `<li class="${isCurrent ? "current" : ""}">
            <div class="grow"><div class="title">${esc(sh.effect || sh.name || "Show")}${sh.music ? ` <span class="muted">· with Music Assistant</span>` : ""}</div><div class="muted">${esc(sh.room || "")}${sh.lights?.length ? ` · ${sh.lights.length} light${sh.lights.length === 1 ? "" : "s"}` : ""}</div></div>
            ${live ? `<span class="pill on">Playing</span>` : `<button class="small" data-play="${esc(sh.id)}" ${this._busy ? "disabled" : ""}>Play</button>`}
            <button class="small ghost" data-delete="${esc(sh.id)}" title="Remove" ${this._busy ? "disabled" : ""}>✕</button>
          </li>`;
        }).join("")
      : `<li class="muted">No saved shows yet. In the Glowform app, open the Effects tab, pick a room, choose an effect and tap Save.</li>`;

    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; min-height: 100vh; background: var(--primary-background-color); color: var(--primary-text-color);
                font-family: var(--paper-font-body1_-_font-family, -apple-system, system-ui, sans-serif); }
        header { display: flex; align-items: center; gap: 12px; height: 56px; padding: 0 16px;
                 background: var(--app-header-background-color, var(--primary-color)); color: var(--app-header-text-color, #fff); }
        header h1 { font-size: 20px; font-weight: 500; margin: 0; }
        main { max-width: 720px; margin: 0 auto; padding: 16px; display: grid; gap: 16px; }
        .card { background: var(--card-background-color); border-radius: var(--ha-card-border-radius, 12px);
                box-shadow: var(--ha-card-box-shadow, none); border: 1px solid var(--divider-color); padding: 16px; }
        .card h2 { font-size: 15px; font-weight: 600; margin: 0 0 10px; color: var(--secondary-text-color); text-transform: none; }
        .now { display: flex; align-items: center; gap: 14px; }
        .now .big { font-size: 22px; font-weight: 600; }
        .grow { flex: 1; min-width: 0; }
        .muted { color: var(--secondary-text-color); font-size: 13px; }
        ul { list-style: none; margin: 0; padding: 0; }
        li { display: flex; align-items: center; gap: 10px; padding: 10px 0; border-top: 1px solid var(--divider-color); }
        li:first-child { border-top: none; }
        li.current .title { color: var(--primary-color); }
        .title { font-weight: 500; }
        .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--disabled-text-color, #999); flex: none; }
        .dot.good { background: var(--success-color, #34c759); }
        .dot.bad { background: var(--error-color, #ff3b30); }
        .pill { font-size: 12px; font-weight: 600; padding: 4px 10px; border-radius: 999px; background: var(--secondary-background-color); }
        .pill.on { background: color-mix(in srgb, var(--success-color, #34c759) 20%, transparent); color: var(--success-color, #34c759); }
        button { font: inherit; font-weight: 600; border: none; border-radius: 999px; padding: 10px 18px; cursor: pointer;
                 background: var(--primary-color); color: var(--text-primary-color, #fff); }
        button.small { padding: 6px 14px; font-size: 13px; }
        button.ghost { background: transparent; color: var(--secondary-text-color); padding: 6px 8px; }
        button.stop { background: var(--secondary-background-color); color: var(--primary-text-color); }
        button:disabled { opacity: 0.5; cursor: default; }
        .error { color: var(--error-color, #ff3b30); }
      </style>
      <header><h1>Glowform</h1></header>
      <main>
        ${this._error ? `<div class="card error">${esc(this._error)}</div>` : ""}
        <div class="card">
          <div class="now">
            <div class="grow">
              <div class="muted">${playing ? "Playing now" : s ? "Stopped" : "Loading…"}</div>
              <div class="big">${esc(s?.effect || s?.show || "No show yet")}</div>
              <div class="muted">${esc(s?.room || "")}${problems.length ? ` · ${problems.length} light${problems.length === 1 ? "" : "s"} not reached` : ""}</div>
              ${stopLine ? `<div class="muted">${stopLine}</div>` : ""}
              ${playing && s?.music?.summary ? `<div class="muted">${esc(s.music.summary)}</div>` : ""}
            </div>
            ${s?.current ? (playing
              ? `<button class="stop" data-stop ${this._busy ? "disabled" : ""}>Stop</button>`
              : `<button data-play="${esc(s.current)}" ${this._busy ? "disabled" : ""}>Play</button>`) : ""}
          </div>
        </div>
        <div class="card"><h2>Lights</h2><ul>${lightRows}</ul></div>
        <div class="card"><h2>Saved shows</h2><ul>${showRows}</ul></div>
        <div class="muted">Glowform ${esc(s?.version || "")}. Shows play from Home Assistant with your phone closed, and stay on your home network.</div>
      </main>`;

    this.shadowRoot.querySelectorAll("[data-play]").forEach((b) =>
      b.addEventListener("click", () => this._act("POST", "glowform/play", { show: b.dataset.play })));
    this.shadowRoot.querySelectorAll("[data-stop]").forEach((b) =>
      b.addEventListener("click", () => this._act("POST", "glowform/stop", { from: "Glowform panel", reason: "Stop pressed" })));
    this.shadowRoot.querySelectorAll("[data-delete]").forEach((b) =>
      b.addEventListener("click", () => this._act("DELETE", `glowform/shows/${encodeURIComponent(b.dataset.delete)}`)));
  }
}

customElements.define("glowform-panel", GlowformPanel);
