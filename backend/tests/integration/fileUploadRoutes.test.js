'use strict';

process.env.NODE_ENV   = 'test';
process.env.JWT_SECRET = 'test-secret';

const request  = require('supertest');
const { createTestDb } = require('../helpers/testDb');
const dbModule         = require('../../src/db/database');
const { createApp }    = require('../../src/app');

let app, testDb, token;

beforeEach(async () => {
  testDb = await createTestDb();
  dbModule._setDb(testDb);
  app = createApp();
  const res = await request(app).post('/auth/register').send({ username: 'alice', password: 'Pass1234' });
  token = res.body.data.token;
});

const upload = (buffer, filename) =>
  request(app)
    .post('/api/files/upload')
    .set('Authorization', `Bearer ${token}`)
    .attach('file', buffer, filename);

describe('File upload / mapping routes', () => {
  describe('auth', () => {
    it('returns 401 without a token', async () => {
      const res = await request(app)
        .post('/api/files/upload')
        .attach('file', Buffer.from('a,b\n1,2'), 'x.csv');
      expect(res.status).toBe(401);
    });
  });

  describe('CSV parsing', () => {
    it('parses rows and profiles column kinds', async () => {
      const csv = 'FQDN,IP,Port,App link\nhost.example.com,10.0.0.1,8082,http://host.example.com\n';
      const res = await upload(Buffer.from(csv), 'targets.csv');

      expect(res.status).toBe(200);
      expect(res.body.data.headers).toEqual(['FQDN', 'IP', 'Port', 'App link']);
      expect(res.body.data.rows[0]['FQDN']).toBe('host.example.com');
      expect(res.body.data.rowCount).toBe(1);
      expect(res.body.data.columnProfile.IP.kind).toBe('ip');
      expect(res.body.data.columnProfile['App link'].kind).toBe('url');
      expect(res.body.data.columnProfile.Port.kind).toBe('number');
    });

    it('strips a UTF-8 BOM from the first header', async () => {
      const csv = '\uFEFFFQDN,IP\nhost.example.com,10.0.0.1\n';
      const res = await upload(Buffer.from(csv), 'bom.csv');
      expect(res.body.data.headers[0]).toBe('FQDN');
    });

    it('names blank and duplicate headers uniquely', async () => {
      const csv = 'A,,A\n1,2,3\n';
      const res = await upload(Buffer.from(csv), 'dupes.csv');
      expect(res.body.data.headers).toEqual(['A', 'Column 2', 'A (2)']);
      expect(res.body.data.rows[0]['A']).toBe('1');
      expect(res.body.data.rows[0]['A (2)']).toBe('3');
    });

    it('returns 400 when there is no data row', async () => {
      const res = await upload(Buffer.from('A,B\n'), 'empty.csv');
      expect(res.status).toBe(400);
    });
  });

  describe('real xlsx', () => {
    it('reads headers and rows out of an actual workbook', async () => {
      const writeXlsxFile = require('write-excel-file/node');
      const buffer = await writeXlsxFile([
        [{ value: 'FQDN' }, { value: 'IP' }, { value: 'Port' }],
        [{ value: 'a.example.com' }, { value: '10.0.0.1' }, { value: 8082 }],
        [{ value: 'b.example.com' }, { value: '10.0.0.2' }, { value: 443 }],
      ]).toBuffer();

      const res = await upload(buffer, 'targets.xlsx');
      expect(res.status).toBe(200);
      expect(res.body.data.headers).toEqual(['FQDN', 'IP', 'Port']);
      expect(res.body.data.rowCount).toBe(2);
      expect(res.body.data.rows[1]['IP']).toBe('10.0.0.2');
      expect(res.body.data.columnProfile.Port.kind).toBe('number');
    });
  });

  describe('legacy .xls', () => {
    it('rejects with 415 instead of failing as xlsx', async () => {
      const fakeXls = Buffer.alloc(64);
      fakeXls.writeUInt32LE(0xE011CFD0, 0);
      const res = await upload(fakeXls, 'old.xls');
      expect(res.status).toBe(415);
      expect(res.body.error).toMatch(/Legacy \.xls/);
    });
  });
});
