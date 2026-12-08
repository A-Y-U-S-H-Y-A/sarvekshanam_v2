'use strict';

const asyncHandler = require('../utils/asyncHandler');
const { parse } = require('csv-parse/sync');
const { stringify } = require('csv-stringify/sync');

const MAX_ROWS = 50000;
const SNIFF_ROWS = 200;

// xlsx/xls are zip containers — check the magic bytes, not the filename.
function _looksLikeXlsx(buffer) {
  return buffer.length > 4 && buffer[0] === 0x50 && buffer[1] === 0x4b
    && (buffer[2] === 0x03 || buffer[2] === 0x05 || buffer[2] === 0x07);
}

function _looksLikeLegacyXls(buffer) {
  return buffer.length > 8 && buffer.readUInt32LE(0) === 0xE011CFD0;
}

async function _toMatrix(buffer, filename) {
  if (_looksLikeXlsx(buffer)) {
    const { readSheet } = require('read-excel-file/node');
    // readSheet() yields the 2D array directly. readXlsxFile() returns
    // [{ sheet, data }] — reading its [0] as the header row yields "[object Object]".
    return readSheet(buffer, 1, { trim: true });
  }
  // Everything else is treated as delimited text. Strip a UTF-8 BOM so the
  // first header does not become "﻿Apps link".
  const text = buffer.toString('utf8').replace(/^\uFEFF/, '');
  try {
    return parse(text, {
      skip_empty_lines: true,
      relax_column_count: true,
      relax_quotes: true,
      trim: true,
    });
  } catch (err) {
    if (filename && /\.csv$/i.test(filename)) throw err;
    // Last resort: single-column file that isn't really delimited.
    return text.split(/\r?\n/).filter(l => l.trim() !== '').map(l => [l]);
  }
}

// Empty/duplicate headers are common in scanner exports ("Scanner " with a
// trailing space, blanks). Blank ones get a positional name, duplicates a suffix —
// otherwise row objects silently lose data to last-write-wins.
function _normalizeHeaders(raw) {
  const seen = new Map();
  return raw.map((cell, i) => {
    let name = String(cell == null ? '' : cell).trim();
    if (!name) name = `Column ${i + 1}`;
    const count = seen.get(name) || 0;
    seen.set(name, count + 1);
    return count ? `${name} (${count + 1})` : name;
  });
}

const _IPV4 = /^\d{1,3}(\.\d{1,3}){3}$/;

function _classify(values) {
  let filled = 0, urls = 0, ips = 0, cidrs = 0, hosts = 0, numbers = 0;
  for (const v of values) {
    if (v === '') continue;
    filled++;
    if (/^https?:\/\//i.test(v)) urls++;
    else if (_IPV4.test(v)) ips++;
    else if (/^\d{1,3}(\.\d{1,3}){3}\/\d{1,2}$/.test(v)) cidrs++;
    else if (/^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$/i.test(v)) hosts++;
    if (/^-?\d+(\.\d+)?$/.test(v)) numbers++;
  }
  if (!filled) return 'empty';
  const ratio = { url: urls / filled, ip: ips / filled, cidr: cidrs / filled, host: hosts / filled, number: numbers / filled };
  const best = Object.keys(ratio).reduce((a, b) => (ratio[b] > ratio[a] ? b : a));
  // A column that is mostly plain numbers is a port candidate, not a "number"
  // to offer as a scan target.
  if (ratio.number >= 0.9) return ratio.ip > 0 ? 'ip' : 'number';
  if (ratio[best] >= 0.8) return best;
  return 'text';
}

// Powers the "which column is the address?" hints in the UI without the user
// having to eyeball 40 headers.
function _profileColumns(headers, rows) {
  const profile = {};
  headers.forEach((h, i) => {
    const values = [];
    for (let r = 0; r < rows.length && values.length < SNIFF_ROWS; r++) {
      const v = rows[r][h];
      if (v !== '') values.push(v);
    }
    const distinct = new Set(values);
    profile[h] = {
      kind: _classify(values),
      filled: values.length,
      distinct: distinct.size,
      sample: distinct.size ? Array.from(distinct).slice(0, 3) : [],
    };
    void i;
  });
  return profile;
}

// POST /api/files/upload
exports.uploadTargets = asyncHandler(async (req, res) => {
  if (!req.file) {
    return res.status(400).json({ success: false, error: 'No file uploaded' });
  }

  if (_looksLikeLegacyXls(req.file.buffer)) {
    return res.status(415).json({ success: false, error: 'Legacy .xls files are not supported — re-save as .xlsx or .csv' });
  }

  const matrix = await _toMatrix(req.file.buffer, req.file.originalname);
  if (!matrix || matrix.length < 2) {
    return res.status(400).json({ success: false, error: 'Sheet must contain a header row and one data row' });
  }

  const headers = _normalizeHeaders(matrix[0]);

  const rows = [];
  for (let i = 1; i < matrix.length && rows.length < MAX_ROWS; i++) {
    const rowArr = matrix[i];
    if (!rowArr || rowArr.every(c => c === '' || c == null)) continue;
    const row = {};
    for (let j = 0; j < headers.length; j++) {
      const cell = rowArr[j];
      row[headers[j]] = cell === '' || cell == null ? '' : String(cell).trim();
    }
    rows.push(row);
  }

  const truncated = rows.length >= MAX_ROWS;

  res.json({
    success: true,
    data: {
      filename: req.file.originalname || '',
      headers,
      rows,
      truncated,
      rowCount: rows.length,
      columnProfile: _profileColumns(headers, rows),
    }
  });
});

// POST /api/files/download
exports.downloadTargets = asyncHandler(async (req, res) => {
  const { format = 'csv', entries = [] } = req.body;

  if (!Array.isArray(entries)) {
    return res.status(400).json({ success: false, error: 'entries must be an array' });
  }

  // Union of keys across all rows, not just the first — mapped targets can
  // carry different params per row.
  const headers = [...new Set(entries.flatMap(e => Object.keys(e || {})))];
  const rows = (entries.length ? entries : [{ Target: '' }]).map(e => {
    const r = {};
    for (const h of headers) r[h] = e?.[h] ?? '';
    return r;
  });

  let buffer;
  if (format === 'csv') {
    const csvStr = stringify(rows, { header: true, columns: headers });
    buffer = Buffer.from(csvStr, 'utf8');
    res.setHeader('Content-Type', 'text/csv');
    res.setHeader('Content-Disposition', 'attachment; filename="targets.csv"');
  } else {
    const writeXlsxFile = require('write-excel-file/node');
    const data = [];
    data.push(headers.map(h => ({ value: String(h), fontWeight: 'bold' })));
    for (const row of rows) {
      data.push(headers.map(h => {
        const val = row[h];
        if (val == null || val === '') return { value: '' };
        if (typeof val === 'number') return { type: Number, value: val };
        if (typeof val === 'boolean') return { type: Boolean, value: val };
        return { type: String, value: String(val) };
      }));
    }
    buffer = await writeXlsxFile(data).toBuffer();
    res.setHeader('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');
    res.setHeader('Content-Disposition', 'attachment; filename="targets.xlsx"');
  }

  res.send(buffer);
});
