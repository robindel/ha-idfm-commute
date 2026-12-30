const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

class FakeElement {
  constructor(tag = 'div') {
    this.tagName = tag.toUpperCase();
    this._innerHTML = '';
    this.listeners = {};
    this.attributes = {};
    this.checked = false;
  }
  attachShadow() {
    this.shadowRoot = {
      innerHTML: '',
      querySelectorAll: () => [],
      querySelector: () => null,
      getElementById: () => null
    };
    return this.shadowRoot;
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  dispatchEvent(ev) {
    for (const fn of this.listeners[ev.type] || []) fn(ev);
    return true;
  }
}

const registry = new Map();
const sandbox = {
  HTMLElement: FakeElement,
  CustomEvent: class CustomEvent {
    constructor(type, init = {}) {
      this.type = type;
      this.detail = init.detail;
    }
  },
  CSS: { escape: (s) => String(s) },
  Intl,
  Date,
  Map,
  Set,
  JSON,
  Array,
  Object,
  String,
  Boolean,
  Math,
  customElements: {
    get: (name) => registry.get(name),
    define: (name, cls) => registry.set(name, cls)
  },
  document: {
    createElement: (name) => {
      const Cls = registry.get(name);
      return Cls ? new Cls() : new FakeElement(name);
    }
  },
  window: { customCards: [] }
};

const cardCode = fs.readFileSync(
  path.join(__dirname, '..', 'custom_components', 'idfm_commute', 'frontend', 'idfm-commute-card.js'),
  'utf8'
);
vm.runInNewContext(cardCode, sandbox);

const CardCls = registry.get('idfm-commute-card');
const EditorCls = registry.get('idfm-commute-card-editor');
assert.ok(CardCls, 'idfm-commute-card registered');
assert.ok(EditorCls, 'idfm-commute-card-editor registered');
assert.deepEqual(JSON.parse(JSON.stringify(CardCls.getStubConfig())), { direction: 'outbound' });
assert.ok(CardCls.getConfigElement() instanceof EditorCls);

const mockHass = {
  states: {
    'sensor.aller_bus_alpha': {
      state: '20:04',
      attributes: {
        integration: 'idfm_commute',
        mode: 'bus',
        direction: 'outbound',
        friendly_name: 'Aller · Bus Alpha',
        lines: ['204'],
        available_lines: [{ code: '204', color: '#ff5a00', textColor: '#000000' }],
        departures: [
          {
            id: 'b1',
            lineCode: '204',
            destination: 'Gare Centrale',
            expectedTime: '2026-12-30T20:04:00+01:00',
            trainConnections: [{ trainId: 't1', trainLineCode: 'F', trainTime: '2026-12-30T20:19:00+01:00', transferMinutes: 6, isTer: true }]
          },
          {
            id: 'b2',
            lineCode: '204',
            destination: 'Gare Centrale',
            expectedTime: '2026-12-30T20:34:00+01:00',
            trainConnections: []
          }
        ]
      }
    },
    'sensor.aller_bus_beta': {
      state: '20:10',
      attributes: {
        integration: 'idfm_commute',
        mode: 'bus',
        direction: 'outbound',
        friendly_name: 'Aller · Bus Beta',
        lines: ['312'],
        available_lines: [{ code: '312', color: '#10b981', textColor: '#000000' }],
        departures: [
          {
            id: 'b3',
            lineCode: '312',
            destination: 'Gare Centrale',
            expectedTime: '2026-12-30T20:10:00+01:00',
            trainConnections: []
          }
        ]
      }
    },
    'sensor.aller_train': {
      state: 'F 20:19',
      attributes: {
        integration: 'idfm_commute',
        mode: 'train',
        direction: 'outbound',
        friendly_name: 'Aller · Train',
        lines: ['F', 'S'],
        available_lines: [
          { code: 'F', color: '#0284c7', textColor: '#ffffff' },
          { code: 'S', color: '#7c3aed', textColor: '#ffffff' }
        ],
        departures: [
          {
            id: 't1',
            lineCode: 'F',
            destination: 'Gare Principale',
            expectedTime: '2026-12-30T20:19:00+01:00',
            connectedBusCount: 1,
            busConnections: [{ stopId: '1', stopName: 'Alpha', lineCode: '204', transferMinutes: 6 }]
          },
          {
            id: 't2',
            lineCode: 'S',
            destination: 'Gare Principale',
            expectedTime: '2026-12-30T20:45:00+01:00',
            connectedBusCount: 0,
            busConnections: []
          }
        ]
      }
    }
  }
};

// 1. Default outbound shows both bus stops & both trains
const card = new CardCls();
card.setConfig({ direction: 'outbound' });
card.hass = mockHass;
assert.ok(card.shadowRoot.innerHTML.includes('Aller · Bus Alpha'));
assert.ok(card.shadowRoot.innerHTML.includes('Aller · Bus Beta'));
assert.ok(card.shadowRoot.innerHTML.includes('20:34'));
assert.ok(card.shadowRoot.innerHTML.includes('>S<'));

// 2. Filtering lines: ['204', 'F'] hides Bus Beta (312) and hides Train S
card.setConfig({ direction: 'outbound', lines: ['204', 'F'] });
assert.ok(card.shadowRoot.innerHTML.includes('Aller · Bus Alpha'));
assert.ok(!card.shadowRoot.innerHTML.includes('Aller · Bus Beta'));
assert.ok(!card.shadowRoot.innerHTML.includes('>S<'));

// 3. Enabling only_connecting: true hides non-connecting 20:34 bus & non-connecting Train S
card.setConfig({ direction: 'outbound', only_connecting: true });
assert.ok(card.shadowRoot.innerHTML.includes('20:04'));
assert.ok(!card.shadowRoot.innerHTML.includes('20:34'));
assert.ok(card.shadowRoot.innerHTML.includes('>F<'));
assert.ok(!card.shadowRoot.innerHTML.includes('>S<'));
assert.ok(card.shadowRoot.innerHTML.includes('Aucune correspondance prévue.'));

// 4. Visual editor renders direction buttons, only-connecting checkbox, and discovered colored line chips
const editor = new EditorCls();
editor.setConfig({ direction: 'outbound', only_connecting: true });
editor.hass = mockHass;
assert.ok(editor.shadowRoot.innerHTML.includes('Correspondances uniquement'));
assert.ok(editor.shadowRoot.innerHTML.includes('data-line-code="204"'));
assert.ok(editor.shadowRoot.innerHTML.includes('data-line-code="312"'));
assert.ok(editor.shadowRoot.innerHTML.includes('data-line-code="F"'));
assert.ok(editor.shadowRoot.innerHTML.includes('data-line-code="S"'));

// 5. Return view renders return train on left + return buses with home arrival pill & connection
mockHass.states['sensor.retour_train'] = {
  state: 'F 21:05',
  attributes: {
    integration: 'idfm_commute',
    mode: 'train',
    direction: 'return',
    friendly_name: 'Retour · Train',
    lines: ['F'],
    available_lines: [{ code: 'F', color: '#0284c7', textColor: '#ffffff' }],
    departures: [
      {
        id: 'rt1',
        lineCode: 'F',
        destination: 'Gare Centrale',
        expectedTime: '2026-12-30T21:05:00+01:00',
        arrivalTime: '2026-12-30T21:36:00+01:00',
        connectedBusCount: 1,
        busConnections: [{ stopId: 'return-1', stopName: 'Alpha', lineCode: '204', transferMinutes: 8 }]
      }
    ]
  }
};
mockHass.states['sensor.retour_bus_alpha'] = {
  state: '21:44',
  attributes: {
    integration: 'idfm_commute',
    mode: 'bus',
    direction: 'return',
    friendly_name: 'Retour · Bus Alpha',
    lines: ['204'],
    available_lines: [{ code: '204', color: '#ff5a00', textColor: '#000000' }],
    departures: [
      {
        id: 'rb1',
        lineCode: '204',
        destination: 'Quartier Ouest',
        expectedTime: '2026-12-30T21:44:00+01:00',
        arrivalTime: '2026-12-30T21:53:00+01:00',
        homeArrivalTime: '2026-12-30T21:58:00+01:00',
        trainConnections: [{ trainId: 'rt1', trainLineCode: 'F', trainArrivalTime: '2026-12-30T21:36:00+01:00', transferMinutes: 8, isTer: true }]
      }
    ]
  }
};
card.setConfig({ direction: 'return' });
assert.ok(card.shadowRoot.innerHTML.includes('Retour · Train'));
assert.ok(card.shadowRoot.innerHTML.includes('Retour · Bus Alpha'));
assert.ok(card.shadowRoot.innerHTML.includes('🏠 21:58'));
assert.ok(card.shadowRoot.innerHTML.indexOf('Retour · Train') < card.shadowRoot.innerHTML.indexOf('Retour · Bus Alpha'));

console.log('JS_CARD_AND_EDITOR_TESTS_OK');
