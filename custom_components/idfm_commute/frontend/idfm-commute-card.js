/**
 * IDFM Commute — Custom Home Assistant Lovelace Card & Visual Editor
 * Reads directly from IDFM Commute sensor entities (no extra HTTP requests).
 *
 * Example YAML (auto-discovers your IDFM Commute sensors automatically):
 *   type: custom:idfm-commute-card
 *   direction: outbound      # or 'return'
 *   only_connecting: false   # optional: true to only show connecting bus/train trips
 *   lines:                   # optional: omit to show all lines
 *     - '204'
 *     - 'F'
 */

function normLineCode(code) {
  return String(code ?? '').trim().toUpperCase();
}

function discoverEntitiesForDirection(hass, direction) {
  const states = hass?.states || {};
  const autoBuses = [];
  let autoTrain = null;
  for (const [entityId, stateObj] of Object.entries(states)) {
    const a = stateObj?.attributes || {};
    if (a.integration !== 'idfm_commute' || a.direction !== direction) continue;
    if (a.mode === 'bus') autoBuses.push(entityId);
    else if (a.mode === 'train' && !autoTrain) autoTrain = entityId;
  }
  autoBuses.sort();
  return { trainEntity: autoTrain, busEntities: autoBuses };
}

function collectAvailableLines(hass, direction, trainOverride, busOverrides) {
  const resolved = discoverEntitiesForDirection(hass, direction);
  const trainEntity = trainOverride || resolved.trainEntity;
  const busEntities = Array.isArray(busOverrides) && busOverrides.length ? busOverrides : resolved.busEntities;

  const busMap = new Map();
  const trainMap = new Map();

  const ingestEntity = (entityId, targetMap) => {
    if (!entityId) return;
    const st = hass?.states?.[entityId];
    const attrs = st?.attributes || {};
    for (const item of attrs.available_lines || []) {
      const code = String(item?.code ?? '').trim();
      const key = normLineCode(code);
      if (key && !targetMap.has(key)) {
        targetMap.set(key, {
          code,
          color: item.color || '#0055c8',
          textColor: item.textColor || '#ffffff'
        });
      }
    }
    for (const dep of attrs.departures || []) {
      const code = String(dep?.lineCode ?? '').trim();
      const key = normLineCode(code);
      if (key && !targetMap.has(key)) {
        targetMap.set(key, {
          code,
          color: dep.lineColor || '#0055c8',
          textColor: dep.lineTextColor || '#ffffff'
        });
      }
    }
    for (const rawCode of attrs.lines || []) {
      const code = String(rawCode ?? '').trim();
      const key = normLineCode(code);
      if (key && !targetMap.has(key)) {
        targetMap.set(key, { code, color: '#0055c8', textColor: '#ffffff' });
      }
    }
  };

  for (const id of busEntities) ingestEntity(id, busMap);
  ingestEntity(trainEntity, trainMap);

  return {
    busLines: [...busMap.values()].sort((a, b) => a.code.localeCompare(b.code, 'fr', { numeric: true })),
    trainLines: [...trainMap.values()].sort((a, b) => a.code.localeCompare(b.code, 'fr', { numeric: true }))
  };
}

class IdfmCommuteCardEditor extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: 'open' });
    this._config = { direction: 'outbound' };
    this._hass = null;
    this._lastSig = '';
  }

  setConfig(config) {
    this._config = { ...(config || {}) };
    this._lastSig = '';
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    const dir = this._config.direction === 'return' ? 'return' : 'outbound';
    const { busLines, trainLines } = collectAvailableLines(
      hass,
      dir,
      this._config.train_entity,
      this._config.bus_entities
    );
    const sig = JSON.stringify({
      dir,
      onlyConn: Boolean(this._config.only_connecting),
      lines: this._config.lines || null,
      b: busLines.map((l) => l.code + ':' + l.color),
      t: trainLines.map((l) => l.code + ':' + l.color)
    });
    if (sig !== this._lastSig) {
      this._lastSig = sig;
      this._render();
    }
  }

  _esc(s) {
    return String(s ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  _emitConfig(nextConfig) {
    const cleaned = { ...nextConfig };
    if (!cleaned.title) delete cleaned.title;
    if (!cleaned.train_entity) delete cleaned.train_entity;
    if (!Array.isArray(cleaned.bus_entities) || cleaned.bus_entities.length === 0) {
      delete cleaned.bus_entities;
    }
    if (!Array.isArray(cleaned.lines)) {
      delete cleaned.lines;
    }
    if (!cleaned.only_connecting) {
      delete cleaned.only_connecting;
    } else {
      cleaned.only_connecting = true;
    }
    this._config = cleaned;
    this._lastSig = '';
    this.dispatchEvent(
      new CustomEvent('config-changed', {
        detail: { config: cleaned },
        bubbles: true,
        composed: true
      })
    );
    this._render();
  }

  _renderLineChips(items, selectedSet, allActive) {
    if (!items.length) {
      return '<div class="hint">Aucune ligne détectée pour cette direction.</div>';
    }
    return '<div class="chips">' + items.map((item) => {
      const key = normLineCode(item.code);
      const active = allActive || selectedSet.has(key);
      const bg = (item.color || '#0055c8').replace(/[^#a-fA-F0-9]/g, '');
      const fg = (item.textColor || '#ffffff').replace(/[^#a-fA-F0-9]/g, '');
      const cls = active ? 'chip active' : 'chip inactive';
      const actionVerb = active ? 'Masquer' : 'Afficher';
      return '<button type="button" class="' + cls + '" data-line-code="' + this._esc(item.code) + '" title="' + actionVerb + ' la ligne ' + this._esc(item.code) + '">' +
        '<span class="check">' + (active ? '✓' : '') + '</span>' +
        '<span class="line-badge" style="background:' + bg + ';color:' + fg + '">' + this._esc(item.code) + '</span>' +
      '</button>';
    }).join('') + '</div>';
  }

  _render() {
    const dir = this._config.direction === 'return' ? 'return' : 'outbound';
    const { busLines, trainLines } = collectAvailableLines(
      this._hass,
      dir,
      this._config.train_entity,
      this._config.bus_entities
    );
    const allDiscovered = [...busLines, ...trainLines];

    const onlyConn = Boolean(this._config.only_connecting);
    const rawLines = Array.isArray(this._config.lines) ? this._config.lines : null;
    const allActive = rawLines === null;
    const selectedSet = new Set((rawLines || []).map(normLineCode).filter(Boolean));

    const knownKeys = new Set(allDiscovered.map((l) => normLineCode(l.code)));
    const customLines = (rawLines || [])
      .filter((code) => normLineCode(code) && !knownKeys.has(normLineCode(code)))
      .map((code) => ({ code: String(code).trim(), color: '#334155', textColor: '#ffffff' }));

    const customHtml = customLines.length
      ? '<div><div class="sub-label">Autres lignes filtrées</div>' + this._renderLineChips(customLines, selectedSet, false) + '</div>'
      : '';

    this.shadowRoot.innerHTML = [
      '<style>',
      ':host { display: block; color: var(--primary-text-color, #e6edf3); font-family: var(--paper-font-body1_-_font-family, sans-serif); }',
      '.editor { display: flex; flex-direction: column; gap: 16px; padding: 4px 0; }',
      '.field-label { font-size: 0.85rem; font-weight: 600; margin-bottom: 6px; display: flex; justify-content: space-between; align-items: center; }',
      '.seg { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }',
      '.seg-btn { appearance: none; border: 1px solid var(--divider-color, #2a323d); background: var(--card-background-color, #161b22); color: var(--primary-text-color, #e6edf3); border-radius: 10px; padding: 10px 12px; font-size: 0.88rem; font-weight: 600; cursor: pointer; text-align: left; transition: border-color 0.15s, background 0.15s; }',
      '.seg-btn .sub { display: block; font-size: 0.74rem; font-weight: 400; opacity: 0.72; margin-top: 2px; }',
      '.seg-btn.active { border-color: var(--primary-color, #03a9f4); background: rgba(3, 169, 244, 0.14); }',
      '.group { border: 1px solid var(--divider-color, #2a323d); border-radius: 10px; padding: 12px; display: flex; flex-direction: column; gap: 10px; }',
      '.sub-label { font-size: 0.76rem; text-transform: uppercase; letter-spacing: 0.04em; opacity: 0.72; font-weight: 700; margin-bottom: 6px; }',
      '.chips { display: flex; flex-wrap: wrap; gap: 8px; }',
      '.chip { appearance: none; display: inline-flex; align-items: center; gap: 6px; padding: 5px 9px; border-radius: 8px; border: 1px solid var(--divider-color, #2a323d); background: var(--card-background-color, #161b22); color: var(--primary-text-color, #e6edf3); cursor: pointer; transition: opacity 0.15s, border-color 0.15s; }',
      '.chip.active { border-color: var(--primary-color, #03a9f4); background: rgba(3, 169, 244, 0.1); }',
      '.chip.inactive { opacity: 0.42; }',
      '.check { width: 14px; font-size: 0.78rem; font-weight: 800; color: var(--primary-color, #03a9f4); text-align: center; }',
      '.line-badge { min-width: 32px; text-align: center; font-weight: 800; font-size: 0.76rem; padding: 2px 6px; border-radius: 5px; }',
      '.link-btn { appearance: none; border: none; background: none; color: var(--primary-color, #03a9f4); font-size: 0.78rem; font-weight: 600; cursor: pointer; padding: 0; }',
      '.link-btn:disabled { opacity: 0.45; cursor: default; }',
      '.hint { font-size: 0.78rem; opacity: 0.68; }',
      '.chk-row { display: flex; align-items: center; gap: 10px; border: 1px solid var(--divider-color, #2a323d); background: var(--card-background-color, #161b22); border-radius: 10px; padding: 10px 12px; cursor: pointer; user-select: none; }',
      '.chk-row.active { border-color: var(--primary-color, #03a9f4); background: rgba(3, 169, 244, 0.1); }',
      '.chk-row input { width: 16px; height: 16px; accent-color: var(--primary-color, #03a9f4); cursor: pointer; margin: 0; }',
      '.chk-text { display: flex; flex-direction: column; }',
      '.chk-title { font-size: 0.86rem; font-weight: 600; }',
      '.chk-sub { font-size: 0.74rem; opacity: 0.72; margin-top: 1px; }',
      '</style>',
      '<div class="editor">',
        '<div>',
          '<div class="field-label">Sens du trajet</div>',
          '<div class="seg">',
            '<button type="button" class="seg-btn ' + (dir === 'outbound' ? 'active' : '') + '" data-dir="outbound">Aller<span class="sub">Bus → Gare → Destination</span></button>',
            '<button type="button" class="seg-btn ' + (dir === 'return' ? 'active' : '') + '" data-dir="return">Retour<span class="sub">Destination → Gare → Bus</span></button>',
          '</div>',
        '</div>',
        '<label class="chk-row ' + (onlyConn ? 'active' : '') + '">',
          '<input type="checkbox" id="only-connecting" ' + (onlyConn ? 'checked' : '') + ' />',
          '<span class="chk-text"><span class="chk-title">Correspondances uniquement</span><span class="chk-sub">Masquer les bus et trains sans correspondance</span></span>',
        '</label>',
        '<div>',
          '<div class="field-label"><span>Lignes affichées ' + (allActive ? '(toutes)' : '(' + selectedSet.size + ')') + '</span><button type="button" class="link-btn" id="reset-lines" ' + (allActive ? 'disabled' : '') + '>Tout afficher</button></div>',
          '<div class="group">',
            '<div><div class="sub-label">Bus</div>' + this._renderLineChips(busLines, selectedSet, allActive) + '</div>',
            '<div><div class="sub-label">Trains</div>' + this._renderLineChips(trainLines, selectedSet, allActive) + '</div>',
            customHtml,
          '</div>',
        '</div>',
      '</div>'
    ].join('');

    for (const btn of this.shadowRoot.querySelectorAll('[data-dir]')) {
      btn.addEventListener('click', () => {
        const nextDir = btn.getAttribute('data-dir') === 'return' ? 'return' : 'outbound';
        if (nextDir === dir) return;
        const next = { ...this._config, direction: nextDir };
        delete next.lines;
        this._emitConfig(next);
      });
    }

    const onlyConnChk = this.shadowRoot.getElementById('only-connecting');
    if (onlyConnChk) {
      onlyConnChk.addEventListener('change', (ev) => {
        const next = { ...this._config, only_connecting: Boolean(ev.target.checked) };
        this._emitConfig(next);
      });
    }

    const resetBtn = this.shadowRoot.getElementById('reset-lines');
    if (resetBtn) {
      resetBtn.addEventListener('click', () => {
        const next = { ...this._config };
        delete next.lines;
        this._emitConfig(next);
      });
    }

    for (const chip of this.shadowRoot.querySelectorAll('[data-line-code]')) {
      chip.addEventListener('click', () => {
        const code = chip.getAttribute('data-line-code');
        const key = normLineCode(code);
        if (!key) return;

        const allCodes = [
          ...allDiscovered.map((l) => l.code),
          ...customLines.map((l) => l.code)
        ];
        const currentCodes = allActive
          ? [...allCodes]
          : (this._config.lines || []).map((c) => String(c).trim()).filter(Boolean);

        const currentKeys = new Set(currentCodes.map(normLineCode));
        let nextCodes;
        if (currentKeys.has(key)) {
          nextCodes = currentCodes.filter((c) => normLineCode(c) !== key);
        } else {
          nextCodes = [...currentCodes, code];
        }

        const nextKeys = new Set(nextCodes.map(normLineCode));
        const everyDiscoveredSelected =
          allDiscovered.length > 0 &&
          allDiscovered.every((l) => nextKeys.has(normLineCode(l.code))) &&
          customLines.length === 0;

        const next = { ...this._config };
        if (everyDiscoveredSelected) {
          delete next.lines;
        } else {
          next.lines = nextCodes;
        }
        this._emitConfig(next);
      });
    }
  }
}

class IdfmCommuteCard extends HTMLElement {
  static getConfigElement() {
    return document.createElement('idfm-commute-card-editor');
  }

  static getStubConfig() {
    return { direction: 'outbound' };
  }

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
      only_connecting: Boolean(cfg.only_connecting),
      title: cfg.title || '',
      lines: Array.isArray(cfg.lines) ? cfg.lines.map(normLineCode).filter(Boolean) : null,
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
      const auto = discoverEntitiesForDirection(this._hass, dir);
      if (!trainEntity) trainEntity = auto.trainEntity;
      if (!busEntities) busEntities = auto.busEntities;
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
    if (diffMin < 60) return { label: diffMin + ' min', soon: diffMin <= 5 };
    const h = Math.floor(diffMin / 60);
    const m = diffMin % 60;
    return { label: m > 0 ? h + 'h' + String(m).padStart(2, '0') : h + 'h', soon: false };
  }

  _esc(s) {
    return String(s ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  _entityServesSelectedLines(attrs, allowedSet) {
    if (!allowedSet) return true;
    const known = new Set([
      ...(attrs.lines || []).map(normLineCode),
      ...(attrs.available_lines || []).map((x) => normLineCode(x?.code)),
      ...(attrs.departures || []).map((d) => normLineCode(d?.lineCode))
    ]);
    known.delete('');
    if (known.size === 0) return false;
    for (const k of known) {
      if (allowedSet.has(k)) return true;
    }
    return false;
  }

  _renderStopCard(entityId, mode, allowedSet) {
    const stateObj = this._hass?.states?.[entityId];
    if (!stateObj) {
      return '<section class="card"><div class="empty">Entité introuvable : ' + this._esc(entityId) + '</div></section>';
    }
    const attrs = stateObj.attributes || {};
    if (allowedSet && !this._entityServesSelectedLines(attrs, allowedSet)) {
      return '';
    }

    const onlyConn = Boolean(this._config.only_connecting);
    const title = attrs.friendly_name || entityId;
    const rawDeps = Array.isArray(attrs.departures) ? attrs.departures : [];
    const lineFilteredDeps = allowedSet
      ? rawDeps.filter((d) => allowedSet.has(normLineCode(d?.lineCode)))
      : rawDeps;
    const deps = onlyConn
      ? lineFilteredDeps.filter((dep) => {
          if (mode === 'bus') {
            const rc = Array.isArray(dep?.trainConnections) ? dep.trainConnections : [];
            const vc = allowedSet
              ? rc.filter((c) => !c?.trainLineCode || allowedSet.has(normLineCode(c.trainLineCode)))
              : rc;
            return vc.length > 0;
          }
          const rb = Array.isArray(dep?.busConnections) ? dep.busConnections : null;
          if (rb) {
            const vb = allowedSet
              ? rb.filter((b) => allowedSet.has(normLineCode(b?.lineCode)))
              : rb;
            return vb.length > 0;
          }
          return (dep?.connectedBusCount || 0) > 0;
        })
      : lineFilteredDeps;

    const trainSvg = '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M12 2c-4 0-8 .5-8 4v9.5C4 17.43 5.57 19 7.5 19L6 20.5v.5h2l2-2h4l2 2h2v-.5L16.5 19c1.93 0 3.5-1.57 3.5-3.5V6c0-3.5-4-4-8-4zM7.5 17c-.83 0-1.5-.67-1.5-1.5S6.67 14 7.5 14s1.5.67 1.5 1.5S8.33 17 7.5 17zm3.5-6H6V6h5v5zm2 0V6h5v5h-5zm3.5 6c-.83 0-1.5-.67-1.5-1.5s.67-1.5 1.5-1.5 1.5.67 1.5 1.5-.67 1.5-1.5 1.5z"/></svg>';

    const emptyMsg = onlyConn ? 'Aucune correspondance prévue.' : 'Aucun prochain départ prévu.';
    const body = deps.length === 0
      ? '<div class="empty">' + emptyMsg + '</div>'
      : '<ul class="list">' + deps.map((dep) => {
          const cd = this._fmtCountdown(dep.expectedTime);
          const depClock = this._fmtClock(dep.expectedTime);
          const arrClock = dep.arrivalTime ? this._fmtClock(dep.arrivalTime) : null;
          const range = arrClock ? depClock + ' → ' + arrClock : depClock;
          const rawConns = Array.isArray(dep.trainConnections) ? dep.trainConnections : [];
          const conns = allowedSet
            ? rawConns.filter((c) => !c?.trainLineCode || allowedSet.has(normLineCode(c.trainLineCode)))
            : rawConns;
          const highlightRow = Boolean(
            mode === 'bus' && conns.length > 0 && (this._config.direction === 'return' || conns.some((c) => c.isTer))
          );
          const linkedBuses = Array.isArray(dep.busConnections)
            ? (allowedSet ? dep.busConnections.filter((b) => allowedSet.has(normLineCode(b?.lineCode))) : dep.busConnections)
            : null;
          const trainLinkedCount = linkedBuses ? linkedBuses.length : (dep.connectedBusCount || 0);

          const cls = ['row'];
          if (dep.isLastOfDay) cls.push('is-last');
          if (highlightRow) cls.push('connects-ter');
          if (mode === 'train' && trainLinkedCount > 0) cls.push('train-linked');
          if (dep.reachableOnFoot === false) cls.push('unreachable');

          const pills = [];
          for (const c of conns) {
            const tightCls = c.tight ? ' tight' : '';
            const tClock = this._fmtClock(c.trainTime || c.trainArrivalTime);
            const hex = (c.trainLineColor || (c.isTer ? '#0088ce' : '#00b092')).replace(/[^#a-fA-F0-9]/g, '');
            const styleAttr = 'style="background:' + hex + '33;border-color:' + hex + '99;' + (c.tight ? '' : 'color:' + hex + ';') + '"';
            pills.push('<span class="conn' + tightCls + '" ' + styleAttr + ' title="' + this._esc(c.trainLineCode || 'Train') + ' ' + this._esc(tClock) + '">' + trainSvg + this._esc(tClock) + ' · ' + c.transferMinutes + 'm</span>');
          }
          if (dep.leaveHomeAt) {
            pills.push('<span class="pill-walk" title="Départ de chez vous">🚶 ' + this._esc(this._fmtClock(dep.leaveHomeAt)) + '</span>');
          } else if (dep.homeArrivalTime) {
            pills.push('<span class="pill-walk" title="Arrivée estimée chez vous">🏠 ' + this._esc(this._fmtClock(dep.homeArrivalTime)) + '</span>');
          }
          if (dep.isLastOfDay) pills.push('<span class="pill-last">DERNIER</span>');
          if (dep.status === 'delayed' && dep.delayMinutes > 0) {
            pills.push('<span class="pill-delay">+' + dep.delayMinutes + ' min</span>');
          }
          if (dep.platform) pills.push('<span class="pill-plat">Voie ' + this._esc(dep.platform) + '</span>');

          const linkedIds = conns.map((c) => c.trainId).filter(Boolean).join(',');
          const dataAttr = mode === 'train' && dep.id
            ? 'data-train-id="' + this._esc(dep.id) + '"'
            : (linkedIds ? 'data-connects-trains="' + this._esc(linkedIds) + '"' : '');

          return '<li class="' + cls.join(' ') + '" ' + dataAttr + '>' +
            '<span class="badge" style="background:' + this._esc(dep.lineColor || '#0055c8') + ';color:' + this._esc(dep.lineTextColor || '#fff') + '">' + this._esc(dep.lineCode) + '</span>' +
            '<div class="main"><div class="dest">' + this._esc(dep.destination) + '</div><div class="meta">' + pills.join('') + '</div></div>' +
            '<div class="time"><span class="cd ' + (cd.soon ? 'soon' : '') + '">' + this._esc(cd.label) + '</span><span class="clock">' + this._esc(range) + '</span></div>' +
          '</li>';
        }).join('') + '</ul>';

    return '<section class="card ' + (mode === 'train' ? 'train-card' : '') + '">' +
      '<div class="hdr"><h3>' + this._esc(title) + '</h3><span class="tag">' + (mode === 'train' ? 'Train' : 'Bus') + '</span></div>' +
      body +
    '</section>';
  }

  _bindHover() {
    const root = this.shadowRoot;
    const busRows = [...root.querySelectorAll('[data-connects-trains]')];
    const toggleTrain = (trainId, on) => {
      const t = root.querySelector('[data-train-id="' + CSS.escape(trainId) + '"]');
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
          const t = root.querySelector('[data-train-id="' + CSS.escape(id) + '"]');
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
    const allowedSet = Array.isArray(this._config.lines) ? new Set(this._config.lines) : null;
    const { trainEntity, busEntities } = this._resolveEntities();
    const busHtml = busEntities
      .map((id) => this._renderStopCard(id, 'bus', allowedSet))
      .filter(Boolean);
    const trainHtml = trainEntity
      ? [this._renderStopCard(trainEntity, 'train', allowedSet)].filter(Boolean)
      : [];
    const cards = isReturn ? [...trainHtml, ...busHtml] : [...busHtml, ...trainHtml];
    const gridBody = cards.join('') || '<section class="card"><div class="empty">Aucune ligne sélectionnée à afficher.</div></section>';

    this.shadowRoot.innerHTML = [
      '<style>',
      ':host { display: block; color: var(--primary-text-color, #e6edf3); font-family: var(--paper-font-body1_-_font-family, sans-serif); }',
      '.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; }',
      '.card { background: var(--ha-card-background, var(--card-background-color, #161b22)); border: 1px solid var(--divider-color, #2a323d); border-radius: 12px; padding: 14px; }',
      '.train-card { border-color: #2f4b7c; }',
      '.hdr { display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid var(--divider-color, #2a323d); padding-bottom: 8px; margin-bottom: 10px; }',
      'h3 { margin: 0; font-size: 1rem; }',
      '.tag { font-size: 0.7rem; text-transform: uppercase; opacity: 0.7; padding: 2px 7px; border: 1px solid var(--divider-color, #2a323d); border-radius: 999px; }',
      '.list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }',
      '.row { display: grid; grid-template-columns: auto 1fr auto; align-items: center; gap: 9px; padding: 9px 10px; border-radius: 9px; background: rgba(255,255,255,0.03); border: 1px solid transparent; }',
      '.row.is-last { border-color: #f59e0b; background: linear-gradient(90deg, rgba(245,158,11,0.14), rgba(255,255,255,0.03) 55%); }',
      '.row.connects-ter { border-color: rgba(0,136,206,0.65); border-left: 4px solid #00a8ff; background: linear-gradient(90deg, rgba(0,136,206,0.2), rgba(255,255,255,0.03) 62%); }',
      '.row.train-linked { border-left: 3px solid rgba(0,168,255,0.6); }',
      '.row.unreachable { opacity: 0.45; }',
      '.row.active { border-color: #38bdf8 !important; box-shadow: 0 0 0 2px rgba(56,189,248,0.35); }',
      '.pill-walk { background: rgba(148,163,184,0.16); color: #cbd5e1; padding: 1px 6px; border-radius: 4px; font-weight: 600; font-size: 0.68rem; }',
      '.badge { min-width: 40px; text-align: center; font-weight: 800; font-size: 0.8rem; padding: 4px 7px; border-radius: 6px; }',
      '.main { min-width: 0; }',
      '.dest { font-weight: 600; font-size: 0.9rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }',
      '.meta { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 3px; }',
      '.conn { display: inline-flex; align-items: center; gap: 4px; padding: 1px 6px; border-radius: 5px; background: rgba(0,136,206,0.24); border: 1px solid rgba(56,189,248,0.45); color: #7dd3fc; font-size: 0.7rem; font-weight: 700; white-space: nowrap; }',
      '.conn.line-n { background: rgba(0,176,146,0.2); border-color: rgba(0,176,146,0.55); color: #5eead4; }',
      '.conn.tight { color: #fde68a; }',
      '.conn svg { width: 12px; height: 12px; }',
      '.pill-last { background: #f59e0b; color: #111827; padding: 1px 6px; border-radius: 4px; font-weight: 700; font-size: 0.68rem; }',
      '.pill-delay { background: rgba(245,158,11,0.2); color: #fbbf24; padding: 1px 6px; border-radius: 4px; font-weight: 700; font-size: 0.68rem; }',
      '.pill-plat { background: rgba(56,139,253,0.18); color: #79c0ff; padding: 1px 6px; border-radius: 4px; font-weight: 700; font-size: 0.68rem; }',
      '.time { text-align: right; font-variant-numeric: tabular-nums; }',
      '.cd { display: block; font-weight: 800; font-size: 0.98rem; }',
      '.cd.soon { color: #4ade80; }',
      '.clock { display: block; font-size: 0.74rem; opacity: 0.72; }',
      '.empty { font-size: 0.85rem; opacity: 0.7; padding: 8px 4px; }',
      '</style>',
      '<div class="grid">' + gridBody + '</div>'
    ].join('');
    this._bindHover();
  }
}

if (!customElements.get('idfm-commute-card-editor')) {
  customElements.define('idfm-commute-card-editor', IdfmCommuteCardEditor);
}
if (!customElements.get('idfm-commute-card')) {
  customElements.define('idfm-commute-card', IdfmCommuteCard);
}
window.customCards = window.customCards || [];
if (!window.customCards.some((c) => c && c.type === 'idfm-commute-card')) {
  window.customCards.push({
    type: 'idfm-commute-card',
    name: 'IDFM Commute',
    description: 'Tableau Aller/Retour des bus et trains IDFM avec correspondances',
    preview: true
  });
}
