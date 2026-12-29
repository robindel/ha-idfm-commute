/**
 * IDFM Commute — Custom Home Assistant Lovelace Card
 * Reads directly from IDFM Commute sensor entities (no extra HTTP requests).
 *
 * Example YAML (auto-discovers your IDFM Commute sensors automatically):
 *   type: custom:idfm-commute-card
 *   direction: outbound   # or "return"
 *
 * Optional explicit overrides if you configure multiple commutes:
 *   train_entity: sensor.aller_train_my_station
 *   bus_entities:
 *     - sensor.aller_bus_my_stop_1
 */

class IdfmCommuteCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._config = {};
    this._hass = null;
  }

  setConfig(config) {
    const cfg = config || {};
    this._config = {
      direction: cfg.direction === 'return' ? 'return' : 'outbound',
      title: cfg.title || '',
      train_entity: cfg.train_entity || null,
      bus_entities: Array.isArray(cfg.bus_entities) ? cfg.bus_entities : null
    };
    this._render();
  }

  _resolveEntities() {
    const dir = this._config.direction;
    let trainEntity = this._config.train_entity;
    let busEntities = this._config.bus_entities;

    if (!trainEntity || !busEntities) {
      const states = this._hass?.states || {};
      const autoBuses = [];
      let autoTrain = null;
      for (const [entityId, stateObj] of Object.entries(states)) {
        const a = stateObj?.attributes || {};
        if (a.integration !== 'idfm_commute' || a.direction !== dir) continue;
        if (a.mode === 'bus') autoBuses.push(entityId);
        else if (a.mode === 'train' && !autoTrain) autoTrain = entityId;
      }
      autoBuses.sort();
      if (!trainEntity) trainEntity = autoTrain;
      if (!busEntities) busEntities = autoBuses;
    }
    return { trainEntity, busEntities: busEntities || [] };
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  getCardSize() {
    return 5;
  }

  _fmtClock(iso) {
    if (!iso) return '';
    return new Intl.DateTimeFormat('fr-FR', {
      timeZone: 'Europe/Paris',
      hour: '2-digit',
      minute: '2-digit'
    }).format(new Date(iso));
  }

  _fmtCountdown(iso) {
    const diffMin = Math.round((new Date(iso).getTime() - Date.now()) / 60000);
    if (diffMin <= 0) return { label: 'Maintenant', soon: true };
    if (diffMin < 60) return { label: `${diffMin} min`, soon: diffMin <= 5 };
    const h = Math.floor(diffMin / 60);
    const m = diffMin % 60;
    return { label: m > 0 ? `${h}h${String(m).padStart(2, '0')}` : `${h}h`, soon: false };
  }

  _esc(s) {
    return String(s ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  _renderStopCard(entityId, mode) {
    const stateObj = this._hass?.states?.[entityId];
    if (!stateObj) {
      return `<section class="card"><div class="empty">Entité introuvable : ${this._esc(entityId)}</div></section>`;
    }
    const attrs = stateObj.attributes || {};
    const title = attrs.friendly_name || entityId;
    const deps = Array.isArray(attrs.departures) ? attrs.departures : [];
    const trainSvg = '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M12 2c-4 0-8 .5-8 4v9.5C4 17.43 5.57 19 7.5 19L6 20.5v.5h2l2-2h4l2 2h2v-.5L16.5 19c1.93 0 3.5-1.57 3.5-3.5V6c0-3.5-4-4-8-4zM7.5 17c-.83 0-1.5-.67-1.5-1.5S6.67 14 7.5 14s1.5.67 1.5 1.5S8.33 17 7.5 17zm3.5-6H6V6h5v5zm2 0V6h5v5h-5zm3.5 6c-.83 0-1.5-.67-1.5-1.5s.67-1.5 1.5-1.5 1.5.67 1.5 1.5-.67 1.5-1.5 1.5z"/></svg>';

    const body =
      deps.length === 0
        ? '<div class="empty">Aucun prochain départ prévu.</div>'
        : `<ul class="list">${deps
            .map((dep) => {
              const cd = this._fmtCountdown(dep.expectedTime);
              const depClock = this._fmtClock(dep.expectedTime);
              const arrClock = dep.arrivalTime ? this._fmtClock(dep.arrivalTime) : null;
              const range = arrClock ? `${depClock} → ${arrClock}` : depClock;
              const conns = Array.isArray(dep.trainConnections) ? dep.trainConnections : [];
              const highlightRow = Boolean(
                dep.terConnection || dep.trainConnection || (mode === 'bus' && conns.some((c) => c.isTer))
              );

              const cls = ['row'];
              if (dep.isLastOfDay) cls.push('is-last');
              if (highlightRow) cls.push('connects-ter');
              if (mode === 'train' && dep.connectedBusCount > 0) cls.push('train-linked');
              if (dep.reachableOnFoot === false) cls.push('unreachable');

              const pills = [];
              for (const c of conns) {
                const tightCls = c.tight ? ' tight' : '';
                const tClock = this._fmtClock(c.trainTime || c.trainArrivalTime);
                const hex = (c.trainLineColor || (c.isTer ? '#0088ce' : '#00b092')).replace(/[^#a-fA-F0-9]/g, '');
                const styleAttr = `style="background:${hex}33;border-color:${hex}99;${c.tight ? '' : `color:${hex};`}"`;
                pills.push(`<span class="conn${tightCls}" ${styleAttr} title="${this._esc(c.trainLineCode || 'Train')} ${this._esc(tClock)}">${trainSvg}${this._esc(tClock)} · ${c.transferMinutes}m</span>`);
              }
              if (dep.leaveHomeAt) {
                pills.push(`<span class="pill-walk" title="Départ de chez vous">🚶 ${this._esc(this._fmtClock(dep.leaveHomeAt))}</span>`);
              } else if (dep.homeArrivalTime) {
                pills.push(`<span class="pill-walk" title="Arrivée estimée chez vous">🏠 ${this._esc(this._fmtClock(dep.homeArrivalTime))}</span>`);
              }
              if (dep.isLastOfDay) pills.push('<span class="pill-last">DERNIER</span>');
              if (dep.status === 'delayed' && dep.delayMinutes > 0) {
                pills.push(`<span class="pill-delay">+${dep.delayMinutes} min</span>`);
              }
              if (dep.platform) pills.push(`<span class="pill-plat">Voie ${this._esc(dep.platform)}</span>`);

              const linkedIds = conns.map((c) => c.trainId).filter(Boolean).join(',');
              const dataAttr =
                mode === 'train' && dep.id
                  ? `data-train-id="${this._esc(dep.id)}"`
                  : linkedIds
                    ? `data-connects-trains="${this._esc(linkedIds)}"`
                    : '';

              return `
                <li class="${cls.join(' ')}" ${dataAttr}>
                  <span class="badge" style="background:${this._esc(dep.lineColor || '#0055c8')};color:${this._esc(dep.lineTextColor || '#fff')}">${this._esc(dep.lineCode)}</span>
                  <div class="main">
                    <div class="dest">${this._esc(dep.destination)}</div>
                    <div class="meta">${pills.join('')}</div>
                  </div>
                  <div class="time">
                    <span class="cd ${cd.soon ? 'soon' : ''}">${this._esc(cd.label)}</span>
                    <span class="clock">${this._esc(range)}</span>
                  </div>
                </li>
              `;
            })
            .join('')}</ul>`;

    return `
      <section class="card ${mode === 'train' ? 'train-card' : ''}">
        <div class="hdr">
          <h3>${this._esc(title)}</h3>
          <span class="tag">${mode === 'train' ? 'Train' : 'Bus'}</span>
        </div>
        ${body}
      </section>
    `;
  }

  _bindHover() {
    const root = this.shadowRoot;
    const busRows = [...root.querySelectorAll('[data-connects-trains]')];
    const toggleTrain = (trainId, on) => {
      const t = root.querySelector(`[data-train-id="${CSS.escape(trainId)}"]`);
      if (t) t.classList.toggle('active', on);
      for (const b of busRows) {
        if ((b.getAttribute('data-connects-trains') || '').split(',').includes(trainId)) {
          b.classList.toggle('active', on);
        }
      }
    };

    for (const row of busRows) {
      const ids = (row.getAttribute('data-connects-trains') || '').split(',').filter(Boolean);
      const set = (on) => {
        row.classList.toggle('active', on);
        for (const id of ids) {
          const t = root.querySelector(`[data-train-id="${CSS.escape(id)}"]`);
          if (t) t.classList.toggle('active', on);
        }
      };
      row.addEventListener('mouseenter', () => set(true));
      row.addEventListener('mouseleave', () => set(false));
    }

    for (const row of root.querySelectorAll('[data-train-id].train-linked')) {
      const id = row.getAttribute('data-train-id');
      row.addEventListener('mouseenter', () => toggleTrain(id, true));
      row.addEventListener('mouseleave', () => toggleTrain(id, false));
    }
  }

  _render() {
    if (!this._hass || !this._config) return;
    const isReturn = this._config.direction === 'return';
    const { trainEntity, busEntities } = this._resolveEntities();
    const busHtml = busEntities.map((id) => this._renderStopCard(id, 'bus'));
    const trainHtml = trainEntity ? [this._renderStopCard(trainEntity, 'train')] : [];
    const cards = isReturn ? [...trainHtml, ...busHtml] : [...busHtml, ...trainHtml];

    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; color: var(--primary-text-color, #e6edf3); font-family: var(--paper-font-body1_-_font-family, sans-serif); }
        .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; }
        .card { background: var(--ha-card-background, var(--card-background-color, #161b22)); border: 1px solid var(--divider-color, #2a323d); border-radius: 12px; padding: 14px; }
        .train-card { border-color: #2f4b7c; }
        .hdr { display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid var(--divider-color, #2a323d); padding-bottom: 8px; margin-bottom: 10px; }
        h3 { margin: 0; font-size: 1rem; }
        .tag { font-size: 0.7rem; text-transform: uppercase; opacity: 0.7; padding: 2px 7px; border: 1px solid var(--divider-color, #2a323d); border-radius: 999px; }
        .list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
        .row { display: grid; grid-template-columns: auto 1fr auto; align-items: center; gap: 9px; padding: 9px 10px; border-radius: 9px; background: rgba(255,255,255,0.03); border: 1px solid transparent; }
        .row.is-last { border-color: #f59e0b; background: linear-gradient(90deg, rgba(245,158,11,0.14), rgba(255,255,255,0.03) 55%); }
        .row.connects-ter { border-color: rgba(0,136,206,0.65); border-left: 4px solid #00a8ff; background: linear-gradient(90deg, rgba(0,136,206,0.2), rgba(255,255,255,0.03) 62%); }
        .row.train-linked { border-left: 3px solid rgba(0,168,255,0.6); }
        .row.unreachable { opacity: 0.45; }
        .row.active { border-color: #38bdf8 !important; box-shadow: 0 0 0 2px rgba(56,189,248,0.35); }
        .pill-walk { background: rgba(148,163,184,0.16); color: #cbd5e1; padding: 1px 6px; border-radius: 4px; font-weight: 600; font-size: 0.68rem; }
        .badge { min-width: 40px; text-align: center; font-weight: 800; font-size: 0.8rem; padding: 4px 7px; border-radius: 6px; }
        .main { min-width: 0; }
        .dest { font-weight: 600; font-size: 0.9rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .meta { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 3px; }
        .conn { display: inline-flex; align-items: center; gap: 4px; padding: 1px 6px; border-radius: 5px; background: rgba(0,136,206,0.24); border: 1px solid rgba(56,189,248,0.45); color: #7dd3fc; font-size: 0.7rem; font-weight: 700; white-space: nowrap; }
        .conn.line-n { background: rgba(0,176,146,0.2); border-color: rgba(0,176,146,0.55); color: #5eead4; }
        .conn.tight { color: #fde68a; }
        .conn svg { width: 12px; height: 12px; }
        .pill-last { background: #f59e0b; color: #111827; padding: 1px 6px; border-radius: 4px; font-weight: 700; font-size: 0.68rem; }
        .pill-delay { background: rgba(245,158,11,0.2); color: #fbbf24; padding: 1px 6px; border-radius: 4px; font-weight: 700; font-size: 0.68rem; }
        .pill-plat { background: rgba(56,139,253,0.18); color: #79c0ff; padding: 1px 6px; border-radius: 4px; font-weight: 700; font-size: 0.68rem; }
        .time { text-align: right; font-variant-numeric: tabular-nums; }
        .cd { display: block; font-weight: 800; font-size: 0.98rem; }
        .cd.soon { color: #4ade80; }
        .clock { display: block; font-size: 0.74rem; opacity: 0.72; }
        .empty { font-size: 0.85rem; opacity: 0.7; padding: 8px 4px; }
      </style>
      <div class="grid">${cards.join('')}</div>
    `;
    this._bindHover();
  }
}

customElements.define('idfm-commute-card', IdfmCommuteCard);
window.customCards = window.customCards || [];
window.customCards.push({
  type: 'idfm-commute-card',
  name: 'IDFM Commute',
  description: 'Tableau Aller/Retour des bus et trains IDFM avec correspondances'
});
