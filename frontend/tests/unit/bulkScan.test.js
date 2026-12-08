const { setupDom, clearDom } = require('../helpers/dom');
const fs = require('fs');
const path = require('path');

const nmapModule = {
    id: 'nmap', name: 'Nmap Port Scan', category: 'Network',
    parameters: [
        { name: 'target', type: 'string', required: true },
        { name: 'ports', type: 'string', required: false },
    ]
};

global.API = {
    modules: {
        list: jest.fn().mockResolvedValue({ categories: { Network: [nmapModule] } })
    },
    runners: {
        list: jest.fn().mockResolvedValue([])
    },
    scans: {
        bulk: jest.fn().mockResolvedValue({ sessions: [{ id: 'bulk1', status: 'pending', targets: ['1.1.1.1'], moduleIds: ['nmap'] }] }),
        list: jest.fn()
    },
    files: {
        upload: jest.fn(),
        download: jest.fn().mockResolvedValue(new Blob([]))
    }
};

// Mirrors what the backend fileController returns for a VMDR-style sheet.
const sampleSheet = {
    filename: 'data.xlsx',
    headers: ['FQDN', 'IP', 'Port', 'Vulnerability', 'Risk Score'],
    rows: [
        { FQDN: 'a.example.com', IP: '10.0.0.1', Port: '8082', Vulnerability: 'Cookie', 'Risk Score': '68.0' },
        { FQDN: 'b.example.com', IP: '10.0.0.2', Port: '443',   Vulnerability: 'SSL',    'Risk Score': '50.0' },
        { FQDN: 'a.example.com', IP: '10.0.0.1', Port: '8082', Vulnerability: 'Cookie', 'Risk Score': '68.0' },
        { FQDN: '',             IP: '',         Port: '',     Vulnerability: '',       'Risk Score': '' }
    ],
    rowCount: 4,
    truncated: false,
    columnProfile: {
        FQDN:          { kind: 'host',   filled: 4, distinct: 2, sample: ['a.example.com'] },
        IP:            { kind: 'ip',     filled: 4, distinct: 2, sample: ['10.0.0.1'] },
        Port:          { kind: 'number', filled: 4, distinct: 2, sample: ['8082'] },
        Vulnerability: { kind: 'text',   filled: 4, distinct: 2, sample: ['Cookie'] },
        'Risk Score':  { kind: 'number', filled: 4, distinct: 2, sample: ['68.0'] }
    }
};

function uploadSheet(sheet = sampleSheet) {
    API.files.upload.mockResolvedValue(sheet);
    const input = document.getElementById('bulk-file-upload');
    Object.defineProperty(input, 'files', { value: [new Blob(['x'])], configurable: true });
    return BulkScan.handleFileUpload({ target: input });
}

global.WsClient = { on: jest.fn(), subscribe: jest.fn() };
global.showToast = jest.fn();
global.PowerUser = { attachSession: jest.fn() };
global.Appointments = { getActive: jest.fn() };

const bsCode = fs.readFileSync(path.resolve(__dirname, '../../js/bulkScan.js'), 'utf8');
let BulkScan;
eval(bsCode.replace('const BulkScan =', 'BulkScan ='));

describe('Bulk Scan Module', () => {
    beforeEach(() => {
        setupDom();
        jest.clearAllMocks();
        global.Appointments.getActive.mockReturnValue('appt-test');
    });

    afterEach(() => {
        clearDom();
    });

    it('loads modules and updates count badge', async () => {
        await BulkScan.init();
        
        const container = document.getElementById('bulk-modules');
        expect(container.innerHTML).toContain('Nmap');
        
        const badge = document.getElementById('bulk-count-badge');
        expect(badge.textContent).toBe('0 targets, 0 modules');
    });

    it('adds target and updates UI', async () => {
        await BulkScan.init();
        BulkScan.addTarget('1.1.1.1', 'nmap');
        
        expect(document.getElementById('bulk-targets').value).toBe('1.1.1.1');
        const checkbox = document.getElementById('bulk-mod-nmap');
        expect(checkbox.checked).toBe(true);
        
        expect(document.getElementById('bulk-count-badge').textContent).toBe('1 target, 1 module');
    });

    it('runs bulk scan', async () => {
        await BulkScan.init();
        document.getElementById('bulk-targets').value = '1.1.1.1\n8.8.8.8';
        const checkbox = document.getElementById('bulk-mod-nmap');
        checkbox.checked = true;
        
        await BulkScan.run();
        
        expect(API.scans.bulk).toHaveBeenCalled();
        const args = API.scans.bulk.mock.calls[0][0];
        expect(args.targets).toEqual(['1.1.1.1', '8.8.8.8']);
        expect(args.moduleIds).toEqual(['nmap']);
        
        expect(global.WsClient.subscribe).toHaveBeenCalledWith('bulk1');
        
        const progressList = document.getElementById('bulk-progress-list');
        expect(progressList.innerHTML).toContain('1.1.1.1');
    });

    it('validates empty target or modules', async () => {
        await BulkScan.init();

        const inlineErrors = () =>
            [...document.querySelectorAll('.inline-error')].map((e) => e.textContent);

        await BulkScan.run();
        expect(inlineErrors()).toContain('Please enter at least one target.');
        expect(document.getElementById('bulk-targets').classList.contains('invalid')).toBe(true);

        document.getElementById('bulk-targets').value = '1.1.1.1';
        await BulkScan.run();
        expect(inlineErrors()).toContain('Please select at least one module.');
    });
});

describe('Bulk Scan column mapping', () => {
    // Inline onchange handlers resolve BulkScan from the global scope, which the
    // eval'd module doesn't populate under jsdom — drive the preview directly.
    const selectMapping = (id, value) => {
        const el = document.getElementById(id);
        el.value = value;
        BulkScan.previewMapping();
    };

    const mapParam = (paramName, colName) => {
        const el = document.querySelector(`.map-col-param[data-param-name="${paramName}"]`);
        el.value = colName;
        BulkScan.previewMapping();
        return el;
    };

    beforeEach(async () => {
        setupDom();
        jest.clearAllMocks();
        global.Appointments.getActive.mockReturnValue('appt-test');
        await BulkScan.init();
        document.getElementById('bulk-mod-nmap').checked = true;
        await uploadSheet();
    });

    afterEach(() => clearDom());

    it('opens the mapper and auto-picks the IP column', () => {
        expect(document.getElementById('bulk-mapping-section').classList.contains('hidden')).toBe(false);
        expect(document.getElementById('map-col-target').value).toBe('IP');
        expect(document.getElementById('bulk-map-fileinfo').textContent).toContain('data.xlsx');
    });

    it('offers a column mapper only for params of checked modules', () => {
        const paramSelects = [...document.querySelectorAll('.map-col-param')];
        expect(paramSelects).toHaveLength(1);
        expect(paramSelects[0].getAttribute('data-param-name')).toBe('ports');
    });

    it('defaults to one scan per row and skips the blank row', () => {
        expect(document.getElementById('map-dedup-mode').value).toBe('row');
        const summary = document.getElementById('bulk-map-summary').textContent;
        expect(summary).toContain('3 scans');
        expect(summary).toContain('1 invalid');
    });

    it('collapses duplicates when dedup mode is target', () => {
        selectMapping('map-dedup-mode', 'target');
        expect(document.getElementById('bulk-map-summary').textContent).toContain('2 scans');
    });

    it('collapses per address:port when dedup mode is target-port', () => {
        selectMapping('map-dedup-mode', 'target-port');
        expect(document.getElementById('map-port-row').classList.contains('hidden')).toBe(false);
        expect(document.getElementById('map-col-port').value).toBe('Port');
        expect(document.getElementById('bulk-map-summary').textContent).toContain('2 scans');
    });

    it('renders a preview row per scanned target', () => {
        selectMapping('map-col-target', 'FQDN');
        const table = document.getElementById('bulk-map-preview');
        expect(table.querySelectorAll('tbody tr')).toHaveLength(3);
        expect(table.textContent).toContain('a.example.com');
    });

    it('nests mapped column values under the module id on run', async () => {
        selectMapping('map-col-target', 'IP');
        mapParam('ports', 'Port');
        BulkScan.applyMapping();

        expect(document.getElementById('bulk-targets').value.split('\n')).toEqual([
            '10.0.0.1', '10.0.0.2', '10.0.0.1'
        ]);

        await BulkScan.run();
        const targets = API.scans.bulk.mock.calls[0][0].targets;
        expect(targets[0]).toEqual({ uri: '10.0.0.1', params: { nmap: { ports: '8082' } } });
        expect(targets[1]).toEqual({ uri: '10.0.0.2', params: { nmap: { ports: '443' } } });
    });

    it('keeps per-row params distinct for duplicate targets', async () => {
        selectMapping('map-col-target', 'IP');
        mapParam('ports', 'Port');
        BulkScan.applyMapping();

        await BulkScan.run();
        const targets = API.scans.bulk.mock.calls[0][0].targets;
        expect(targets).toHaveLength(3);
        expect(targets[0].params.nmap.ports).toBe('8082');
        expect(targets[2].params.nmap.ports).toBe('8082');
    });

    it('drops per-row params once the textarea is edited by hand', async () => {
        selectMapping('map-col-target', 'IP');
        mapParam('ports', 'Port');
        BulkScan.applyMapping();

        const ta = document.getElementById('bulk-targets');
        ta.value = '10.0.0.1\n10.0.0.2\n10.0.0.1\n9.9.9.9';
        BulkScan.onTargetsEdited();

        await BulkScan.run();
        const targets = API.scans.bulk.mock.calls[0][0].targets;
        expect(targets).toEqual(['10.0.0.1', '10.0.0.2', '10.0.0.1', '9.9.9.9']);
    });

    it('flattens mapped params per module on csv export', async () => {
        selectMapping('map-col-target', 'IP');
        mapParam('ports', 'Port');
        BulkScan.applyMapping();

        await BulkScan.downloadTargets('csv');
        const entries = API.files.download.mock.calls[0][0];
        expect(entries[0]).toEqual({ Target: '10.0.0.1', 'nmap.ports': '8082' });
    });

    it('hides the mapping panel on cancel', () => {
        BulkScan.cancelMapping();
        expect(document.getElementById('bulk-mapping-section').classList.contains('hidden')).toBe(true);
    });
});
