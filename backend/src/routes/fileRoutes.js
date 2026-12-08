'use strict';

const router = require('express').Router();
const multer = require('multer');
const authenticate = require('../middleware/authenticate');
const { heavyLimiter } = require('../middleware/rateLimiter');
const fileController = require('../controllers/fileController');

// Configure multer for memory storage
const upload = multer({
  storage: multer.memoryStorage(),
  limits: { fileSize: 25 * 1024 * 1024 } // 25MB limit
});

router.post('/upload', authenticate, heavyLimiter, upload.single('file'), fileController.uploadTargets);
router.post('/download', authenticate, heavyLimiter, fileController.downloadTargets);

module.exports = router;
