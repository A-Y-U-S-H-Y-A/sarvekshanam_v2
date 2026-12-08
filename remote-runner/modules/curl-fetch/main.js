const { spawnSync } = require('child_process');

function run() {
  let target = '';
  let method = '';
  let timeout = 15;
  let timeoutSet = false;
  let follow = false;
  let maxRedirects = 0;
  let fail = false;
  let insecure = false;
  let browser = false;
  let headOnly = false;
  let ipv4 = false;
  let ipv6 = false;
  let showError = false;
  let smartFallback = false;

  const args = process.argv.slice(2);
  const bare = [];

  for (let i = 0; i < args.length; i++) {
    if (args[i] === '--target') { target = args[++i]; continue; }
    if (args[i] === '--method') { method = args[++i]; continue; }
    if (args[i] === '--timeout') { timeout = parseInt(args[++i], 10) || 0; timeoutSet = true; continue; }
    if (args[i] === '--follow') { follow = true; continue; }
    if (args[i] === '--max-redirects') { maxRedirects = parseInt(args[++i], 10) || 0; continue; }
    if (args[i] === '--fail') { fail = true; continue; }
    if (args[i] === '--insecure') { insecure = true; continue; }
    if (args[i] === '--browser') { browser = true; continue; }
    if (args[i] === '--head-only') { headOnly = true; continue; }
    if (args[i] === '--ipv4') { ipv4 = true; continue; }
    if (args[i] === '--ipv6') { ipv6 = true; continue; }
    if (args[i] === '--show-error') { showError = true; continue; }
    if (args[i] === '--smart-fallback') { smartFallback = true; continue; }

    if (args[i] !== '' && !args[i].startsWith('--')) bare.push(args[i]);
  }

  // Every parameter except `target` is a --flag in the manifest, so the only
  // positional arg is the target — which the runner appends last in bulk runs.
  if (!target) {
    for (let i = bare.length - 1; i >= 0; i--) {
      if (bare[i] !== '') { target = bare[i]; break; }
    }
  }

  if (!target) {
    console.error("Target parameter is required");
    process.exit(1);
  }

  function executeCurl(testUrl, extraFlags = []) {
    const curlArgs = ['-s'];
    
    if (showError) curlArgs.push('-S');
    if (method) curlArgs.push('-X', method);
    if (timeout > 0) curlArgs.push('-m', Math.min(timeout, 30).toString());
    if (follow) {
      curlArgs.push('-L');
      if (maxRedirects > 0) curlArgs.push('--max-redirs', maxRedirects.toString());
    }
    if (fail) curlArgs.push('-f');
    if (insecure) curlArgs.push('-k');
    if (browser) curlArgs.push('-A', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36');
    if (headOnly) curlArgs.push('-I');
    if (ipv4) curlArgs.push('-4');
    if (ipv6) curlArgs.push('-6');

    // Add extra flags (e.g. override insecure for https fallback)
    curlArgs.push(...extraFlags);

    curlArgs.push('-w', '\n---HTTP_STATUS:%{http_code}---');
    curlArgs.push(testUrl);

    try {
      const result = spawnSync('curl', curlArgs, { encoding: 'utf8', maxBuffer: 10 * 1024 * 1024 });
      let output = result.stdout || '';
      const match = output.match(/\n---HTTP_STATUS:(\d+)---$/);
      let statusCode = '000';
      
      if (match) {
        statusCode = match[1];
        output = output.substring(0, output.length - match[0].length);
      }

      return {
        success: result.status === 0 && (statusCode.startsWith('2') || statusCode.startsWith('3')),
        status: statusCode,
        body: output,
        stderr: result.stderr ? result.stderr.trim().replace(/\r?\n/g, ' ') : '',
        exitCode: result.status
      };
    } catch (error) {
      return {
        success: false,
        status: '000',
        body: '',
        stderr: error.message,
        exitCode: 1
      };
    }
  }

  const originalRes = executeCurl(target);
  const trueOriginalStatus = originalRes.status;

  if (!smartFallback) {
    console.log(`Status Code: ${originalRes.status}`);
    console.log(originalRes.body);
    if (originalRes.exitCode !== 0 && originalRes.stderr) {
       console.error(originalRes.stderr);
    }
    process.exit(originalRes.exitCode);
  } else {
    let finalState = 'Failed';
    let baseHttp = 'Skipped';
    let baseHttps = 'Skipped';
    let outputBody = originalRes.body;
    let outputError = originalRes.stderr;

    if (originalRes.success) {
      finalState = 'Success';
    } else {
      // --- Stage 1: SSL Bypass (only when SSL error detected) ---
      let isSslError = originalRes.exitCode === 35 || originalRes.exitCode === 60 || originalRes.exitCode === 51 || originalRes.stderr.toLowerCase().includes('certificate');

      if (isSslError) {
        const insecureRes = executeCurl(target, ['-k']);
        if (insecureRes.exitCode === 0) {
          finalState = 'Invalid Cert';
          outputBody = insecureRes.body;
          outputError = insecureRes.stderr;
        }
      }

      // --- Stage 2: Protocol Swap (flip http↔https on same host:port) ---
      // Only attempt when curl couldn't connect at all (non-zero exit code).
      // If curl exited 0, the HTTP status (even 4xx/5xx) is the real answer.
      if (finalState === 'Failed' && originalRes.exitCode !== 0) {
        try {
          const urlObj = new URL(target);

          if (urlObj.protocol === 'https:') {
            // Original was HTTPS — try HTTP on the same host:port
            const swappedUrl = target.replace(/^https:/i, 'http:');
            const swapRes = executeCurl(swappedUrl);
            if (swapRes.exitCode === 0) {
              finalState = 'Protocol Mismatch';
              outputBody = swapRes.body;
              outputError = swapRes.stderr;
            }
          } else {
            // Original was HTTP — try HTTPS on the same host:port
            const swappedUrl = target.replace(/^http:/i, 'https:');
            // Try clean HTTPS first to check cert validity
            const swapRes = executeCurl(swappedUrl);
            if (swapRes.exitCode === 0) {
              finalState = 'Protocol Mismatch';
              outputBody = swapRes.body;
              outputError = swapRes.stderr;
            } else {
              // If cert error, retry with -k — cert issues must not block validation
              const swapSslError = swapRes.exitCode === 35 || swapRes.exitCode === 60 || swapRes.exitCode === 51 || swapRes.stderr.toLowerCase().includes('certificate');
              if (swapSslError) {
                const swapInsecureRes = executeCurl(swappedUrl, ['-k']);
                if (swapInsecureRes.exitCode === 0) {
                  finalState = 'Protocol Mismatch (Cert Invalid)';
                  outputBody = swapInsecureRes.body;
                  outputError = swapInsecureRes.stderr;
                }
              }
            }
          }
        } catch (e) {
          // Target wasn't a valid URL to parse
        }
      }

      // --- Stage 3: Base Domain Fallback (port-aware) ---
      // Only attempt when curl couldn't connect (non-zero exit code).
      if (finalState === 'Failed' && originalRes.exitCode !== 0) {
        try {
          const urlObj = new URL(target);
          const host = urlObj.host;         // includes port (e.g. "example.com:8443")
          const hostname = urlObj.hostname;  // without port (e.g. "example.com")
          const hasCustomPort = urlObj.port !== '';

          if (host) {
            // Try base domain with original port
            const httpRes = executeCurl(`http://${host}`);
            const httpsRes = executeCurl(`https://${host}`, ['-k']);

            baseHttp = httpRes.status;
            baseHttps = httpsRes.status;

            if (httpRes.success || httpsRes.success) {
              finalState = 'Base Recovered';
              if (httpsRes.success) {
                outputBody = httpsRes.body;
                outputError = httpsRes.stderr;
              } else {
                outputBody = httpRes.body;
                outputError = httpRes.stderr;
              }
            } else if (hasCustomPort) {
              // Also try without port (default 80/443) as a last resort
              const httpResNP = executeCurl(`http://${hostname}`);
              const httpsResNP = executeCurl(`https://${hostname}`, ['-k']);

              if (httpResNP.success || httpsResNP.success) {
                baseHttp = httpResNP.status;
                baseHttps = httpsResNP.status;
                finalState = 'Base Recovered';
                if (httpsResNP.success) {
                  outputBody = httpsResNP.body;
                  outputError = httpsResNP.stderr;
                } else {
                  outputBody = httpResNP.body;
                  outputError = httpResNP.stderr;
                }
              } else {
                outputError += ` | Base Err (port): ${httpRes.stderr} / ${httpsRes.stderr} | Base Err (no port): ${httpResNP.stderr} / ${httpsResNP.stderr}`;
              }
            } else {
              if (httpRes.stderr || httpsRes.stderr) {
                outputError += ` | Base HTTP Err: ${httpRes.stderr} | Base HTTPS Err: ${httpsRes.stderr}`;
              }
            }
          }
        } catch (e) {
          // Target wasn't a valid URL to parse
        }
      }
    }

    console.log(`Original Status: ${trueOriginalStatus}`);
    console.log(`Base HTTP Status: ${baseHttp}`);
    console.log(`Base HTTPS Status: ${baseHttps}`);
    console.log(`Final State: ${finalState}`);
    console.log(`Error: ${outputError}`);
    console.log('===BODY===');
    console.log(outputBody);
    
    // We always exit 0 when using smart fallback so the Python script can read the stdout
    process.exit(0);
  }
}

run();
