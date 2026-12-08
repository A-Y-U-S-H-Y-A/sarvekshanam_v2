'use strict';

const { EventEmitter } = require('events');
const crypto           = require('crypto');
const { getDb }        = require('../db/database');
const { AppointmentChat } = require('../db/models/AppointmentChat');
const registryModule  = require('../modules/registry');
const { getVectorService } = require('./vectorService');

/**
 * ScanSessionService
 *
 * Manages scan sessions in both memory (for speed) and SQLite (for persistence).
 * Emits 'session:update' events consumed by the WebSocket hub.
 */
class ScanSessionService extends EventEmitter {
  constructor() {
    super();
    /** @type {Map<string, object>} Fast in-process cache */
    this._cache = new Map();
  }

  // ── CRUD ──────────────────────────────────────────────────────────────────

  async create(userId, { name, mode = 'single', targets, moduleIds, params = {}, appointmentId = null, runnerId = null, proxyConfig = null, groupId = null }) {
    const { ScanSession } = getDb();
    const id = crypto.randomUUID();
    
    await ScanSession.create({
      id,
      user_id: userId,
      appointment_id: appointmentId,
      name: name || `Scan ${new Date().toLocaleTimeString()}`,
      mode,
      group_id: groupId,
      runner_id: runnerId,
      proxy_config: proxyConfig ? JSON.stringify(proxyConfig) : null,
      targets: JSON.stringify(targets),
      module_ids: JSON.stringify(moduleIds),
      params: JSON.stringify(params),
      status: 'pending',
      retry_count: 0,
      max_retries: 5
    });

    const session = await this._getById(id);
    this._cache.set(id, session);
    return session;
  }

  async get(id) {
    if (this._cache.has(id)) return this._cache.get(id);
    const session = await this._getById(id);
    if (!session) return null;
    this._cache.set(id, session);
    return session;
  }

  async list(userId, { page = 1, limit = 20, status, mode, appointmentId } = {}) {
    const { ScanSession } = getDb();
    const offset = (page - 1) * limit;
    const where = { user_id: userId };
    
    if (status) {
      where.status = status;
    }
    if (mode) {
      where.mode = mode;
    }
    if (appointmentId) {
      where.appointment_id = appointmentId;
    }

    const { count, rows } = await ScanSession.findAndCountAll({
      where,
      order: [['created_at', 'DESC']],
      limit,
      offset
    });

    return { sessions: rows.map(r => this._fromModel(r)), total: count };
  }

  async listGrouped(userId, { page = 1, limit = 10, status, mode, appointmentId } = {}) {
    const { getDb } = require('../db/database');
    const db = getDb();
    const offset = (page - 1) * limit;

    const conditions = ["user_id = :userId", "deleted_at IS NULL"];
    const replacements = { userId, limit, offset };

    if (status) { conditions.push("status = :status"); replacements.status = status; }
    if (mode) { conditions.push("mode = :mode"); replacements.mode = mode; }
    if (appointmentId) { conditions.push("appointment_id = :appointmentId"); replacements.appointmentId = appointmentId; }

    const whereStr = conditions.join(" AND ");

    const groupQuery = `
      SELECT COALESCE(group_id, id) as g_id, MAX(created_at) as max_created
      FROM scan_sessions
      WHERE ${whereStr}
      GROUP BY COALESCE(group_id, id)
      ORDER BY max_created DESC
      LIMIT :limit OFFSET :offset
    `;

    const countQuery = `
      SELECT COUNT(DISTINCT COALESCE(group_id, id)) as total
      FROM scan_sessions
      WHERE ${whereStr}
    `;

    const [groupRows] = await db.sequelize.query(groupQuery, { replacements });
    const [countRows] = await db.sequelize.query(countQuery, { replacements });
    const total = countRows[0].total;

    if (groupRows.length === 0) {
      return { sessions: [], total };
    }

    const gIds = groupRows.map(r => r.g_id);
    const { ScanSession } = getDb();
    const { Op } = require('sequelize');

    const sessions = await ScanSession.findAll({
      where: {
        [Op.and]: [
          { user_id: userId },
          { [Op.or]: [{ id: { [Op.in]: gIds } }, { group_id: { [Op.in]: gIds } }] }
        ]
      },
      order: [['created_at', 'DESC']]
    });

    return { sessions: sessions.map(r => this._fromModel(r)), total };
  }

  async update(id, patch) {
    const session = await this.get(id);
    if (!session) return null;

    const updated = {
      ...session,
      ...patch,
      updated_at: new Date()
    };

    const { ScanSession } = getDb();
    await ScanSession.update({
      status: updated.status,
      result_json: updated.results ? JSON.stringify(updated.results) : null,
      error: updated.error || null,
      name: updated.name,
      updated_at: updated.updated_at
    }, { where: { id } });

    const freshSession = await this._getById(id);
    this._cache.set(id, freshSession);
    this.emit('session:update', freshSession);
    return freshSession;
  }

  async delete(id) {
    const { ScanSession } = getDb();
    await ScanSession.destroy({ where: { id } });
    this._cache.delete(id);
  }

  // ── Execution ────────────────────────────────────────────────────────────

  async run(sessionId, opts = {}) {
    const session = await this.get(sessionId);
    if (!session) throw new Error(`Session ${sessionId} not found`);

    const { getExecutionQueueService } = require('./executionQueueService');
    const queueSvc = getExecutionQueueService();
    await queueSvc.enqueue(session, opts);
    return this.get(sessionId);
  }

  async bulkCreate(userId, { name, targets, moduleIds, params = {}, runnerId = null, proxyConfig = null, appointmentId = null }) {
    if (!Array.isArray(targets)) throw new Error('targets must be an array');
    if (targets.length > 10000) throw new Error('Too many targets for bulk creation');
    const sessions = [];
    const groupId = crypto.randomUUID();
    for (let i = 0; i < targets.length; i++) {
      const targetEntry = targets[i];
      const targetUri = typeof targetEntry === 'string' ? targetEntry : (targetEntry.target || targetEntry.uri);
      if (!targetUri) continue;
      
      // session.params is keyed by moduleId ({ [moduleId]: { name: value } });
      // per-row params arrive in the same shape, so merge module-by-module.
      // A flat spread would hoist row values to the top level where nothing reads them.
      let targetParams = params;
      if (typeof targetEntry !== 'string' && targetEntry.params) {
        targetParams = {};
        for (const modId of moduleIds) {
          const merged = { ...(params[modId] || {}), ...(targetEntry.params[modId] || {}) };
          if (Object.keys(merged).length) targetParams[modId] = merged;
        }
        for (const [k, v] of Object.entries(targetEntry.params)) {
          if (!moduleIds.includes(k)) targetParams[k] = { ...(params[k] || {}), ...v };
        }
      }

      const session = await this.create(userId, {
        name: name ? `${name} [${i + 1}/${targets.length}]` : undefined,
        mode: 'bulk',
        groupId,
        runnerId,
        proxyConfig,
        appointmentId,
        targets: [targetUri],
        moduleIds,
        params: targetParams,
      });
      sessions.push(session);
    }
    return sessions;
  }

  async getByGroupId(groupId) {
    const { ScanSession } = getDb();
    const rows = await ScanSession.findAll({ where: { group_id: groupId } });
    return rows.map(r => this._fromModel(r));
  }

  async recoverStuckSessions() {
    const { ScanSession } = getDb();
    const { Op } = require('sequelize');
    try {
      const [updatedRowsCount] = await ScanSession.update(
        { status: 'failed_permanent', error: 'Server restarted while session was active', updated_at: new Date() },
        { where: { status: { [Op.in]: ['pending', 'running'] } } }
      );
      if (updatedRowsCount > 0) {
        console.log(`[ScanSessionService] Recovered ${updatedRowsCount} stuck sessions by marking them as failed_permanent.`);
      }
    } catch (err) {
      console.error('[ScanSessionService] Failed to recover stuck sessions:', err.message);
    }
  }

  // ── Internal ─────────────────────────────────────────────────────────────

  async _getById(id) {
    const { ScanSession } = getDb();
    const row = await ScanSession.findByPk(id);
    return row ? this._fromModel(row) : null;
  }

  _fromModel(row) {
    return {
      id:        row.id,
      userId:    row.user_id,
      groupId:   row.group_id,
      name:      row.name,
      mode:      row.mode,
      targets:   this._tryParse(row.targets, []),
      moduleIds: this._tryParse(row.module_ids, []),
      params:    this._tryParse(row.params, {}),
      runnerId:  row.runner_id,
      proxyConfig: this._tryParse(row.proxy_config, null),
      retryCount: row.retry_count,
      maxRetries: row.max_retries,
      status:    row.status,
      results:   this._tryParse(row.result_json, null),
      error:     row.error,
      runner_id: row.runner_id,
      runner_name: row.runner_name || row.runner_id,
      retry_count: row.retry_count || 0,
      queue_position: row.queue_position || 0,
      createdAt: row.created_at ? row.created_at.toISOString() : null,
      updatedAt: row.updated_at ? row.updated_at.toISOString() : null,
    };
  }

  _tryParse(val, fallback) {
    if (val === null || val === undefined) return fallback;
    try { return typeof val === 'string' ? JSON.parse(val) : val; } catch (_parseErr) { return fallback; }
  }
}

// Singleton
let _instance = null;
function getScanSessionService() {
  if (!_instance) _instance = new ScanSessionService();
  return _instance;
}
function _resetScanSessionService() { _instance = null; }

module.exports = { getScanSessionService, ScanSessionService, _resetScanSessionService };
