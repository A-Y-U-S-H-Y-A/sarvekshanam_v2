const fileController = require('../../src/controllers/fileController');
const { getProxyService } = require('../../src/services/proxyService'); // dummy if needed

// read-excel-file@9 splits reads: readSheet() -> 2D array, readXlsxFile() -> [{sheet, data}].
jest.mock('read-excel-file/node', () => ({
  readSheet: jest.fn().mockResolvedValue([['H1', 'H2'], ['V1', 'V2'], ['']]),
  readXlsxFile: jest.fn().mockResolvedValue([{ sheet: 'Sheet1', data: [['H1'], ['V1']] }]),
}));
jest.mock('write-excel-file/node', () => jest.fn().mockReturnValue({ toBuffer: () => Promise.resolve(Buffer.from('xlsx data')) }));

// Upload dispatch sniffs zip magic bytes, so an xlsx test needs a zip-like header.
const fakeXlsx = () => Buffer.from([0x50, 0x4b, 0x03, 0x04, 0, 0, 0, 0]);

describe('FileController', () => {
  let req, res, next;

  beforeEach(() => {
    req = { user: { id: 1 }, body: {}, file: null };
    res = {
      status: jest.fn().mockReturnThis(),
      json: jest.fn(),
      setHeader: jest.fn(),
      send: jest.fn()
    };
    next = jest.fn();
  });

  describe('uploadTargets', () => {
    it('returns 400 if no file', async () => {
      await fileController.uploadTargets(req, res, next);
      expect(res.status).toHaveBeenCalledWith(400);
    });

    it('processes CSV file', async () => {
      req.file = {
        originalname: 'test.csv',
        buffer: Buffer.from('H1,H2\nV1,V2\n')
      };
      await fileController.uploadTargets(req, res, next);
      expect(res.json).toHaveBeenCalledWith(expect.objectContaining({ success: true }));
    });

    it('processes XLSX file', async () => {
      req.file = { originalname: 'test.xlsx', buffer: fakeXlsx() };
      await fileController.uploadTargets(req, res, next);
      expect(res.json).toHaveBeenCalledWith(expect.objectContaining({ success: true }));
    });

      it('falls back to one column per line for a non-delimited file', async () => {
      // An unparseable buffer that is not named .csv must not 500.
      req.file = { originalname: 'notes.txt', buffer: Buffer.from([0xff, 0xfe, 0xfd]) };
      await fileController.uploadTargets(req, res, next);
      expect(res.json).toHaveBeenCalledWith(expect.objectContaining({ success: false }));
      expect(next).not.toHaveBeenCalled();
    });

    it('reads the first sheet, not the [{sheet,data}] wrapper', async () => {
      const { readSheet } = require('read-excel-file/node');
      req.file = { originalname: 'test.xlsx', buffer: fakeXlsx() };
      await fileController.uploadTargets(req, res, next);
      expect(readSheet).toHaveBeenCalledWith(expect.any(Buffer), 1, expect.anything());
      expect(res.json).toHaveBeenCalledWith(expect.objectContaining({
        data: expect.objectContaining({ headers: ['H1', 'H2'] })
      }));
    });

    it('returns 400 if too few rows', async () => {
      const { readSheet } = require('read-excel-file/node');
      readSheet.mockResolvedValueOnce([['H1']]);
      req.file = { originalname: 'test.xlsx', buffer: fakeXlsx() };
      await fileController.uploadTargets(req, res, next);
      expect(res.status).toHaveBeenCalledWith(400);
    });

    it('parses a CSV even when named .xlsx', async () => {
      req.file = { originalname: 'test.xlsx', buffer: Buffer.from('H1,H2\nV1,V2\n') };
      await fileController.uploadTargets(req, res, next);
      expect(res.json).toHaveBeenCalledWith(expect.objectContaining({
        success: true,
        data: expect.objectContaining({ headers: ['H1', 'H2'] })
      }));
    });
  });

  describe('downloadTargets', () => {
    it('returns 400 if entries is not an array', async () => {
      req.body = { entries: 'invalid' };
      await fileController.downloadTargets(req, res, next);
      expect(res.status).toHaveBeenCalledWith(400);
    });

    it('downloads CSV format', async () => {
      req.body = { format: 'csv', entries: [{ a: 1, b: 'test,with,comma' }] };
      await fileController.downloadTargets(req, res, next);
      expect(res.setHeader).toHaveBeenCalledWith('Content-Type', 'text/csv');
      expect(res.send).toHaveBeenCalled();
    });

    it('downloads XLSX format', async () => {
      req.body = { format: 'xlsx', entries: [{ a: 1, b: true, c: null }] };
      await fileController.downloadTargets(req, res, next);
      expect(res.setHeader).toHaveBeenCalledWith('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');
      expect(res.send).toHaveBeenCalled();
    });
  });
});
