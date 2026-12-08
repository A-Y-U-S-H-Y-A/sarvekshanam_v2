// frontend/tests/setup.js
const fs = require('fs');
const path = require('path');
const { MockWebSocket } = require('./helpers/mockWebSocket');

// Setup global fetch and WebSocket
global.WebSocket = MockWebSocket;

// Load the real Utils rather than a hand-written stub: a partial mock silently
// drifts the moment js/utils.js gains a method, which is how commands.js and
// appointments.js ended up calling a missing Utils.relTime in tests.
const utilsCode = fs.readFileSync(path.resolve(__dirname, '../js/utils.js'), 'utf8');
let Utils;
eval(utilsCode.replace('const Utils =', 'Utils ='));

global.Utils = Utils;
if (typeof window !== 'undefined') {
  window.Utils = Utils;
}