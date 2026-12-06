const { execFile, spawn } = require('node:child_process');
const { existsSync, realpathSync, statSync } = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { setTimeout: delay } = require('node:timers/promises');
const { promisify } = require('node:util');
const { belongsToInstall, listenerPids } = require('./mac_launcher.cjs');
const { assertFreePort } = require('../apps/desktop/runtime.cjs');

const project = path.resolve(__dirname, '..');
const webRoot = path.join(project, 'apps/web');
const host = '127.0.0.1';
const port = 3110;
const apiPort = 8100;
const origin = `http://${host}:${port}`;
const openEditor = promisify(execFile);
const builtInEditor = '/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code';
const editor = process.env.MUSICSCOPE_DEFENSE_EDITOR || (existsSync(builtInEditor) ? builtInEditor : 'code');

function sourceArgument(location) {
  if (typeof location !== 'string') return null;
  const match = /^(apps\/web\/(?:app|components)\/[\w.()[\]/-]+\.tsx):([1-9]\d{0,6}):([1-9]\d{0,6})$/.exec(location);
  if (!match) return null;
  const [, file, line, column] = match;
  try {
    const absolute = realpathSync(path.resolve(project, file));
    const relative = path.relative(webRoot, absolute).split(path.sep).join('/');
    if (!/^(app|components)\/.*\.tsx$/.test(relative) || !statSync(absolute).isFile()) return null;
    return `${absolute}:${line}:${column}`;
  } catch {
    return null;
  }
}

async function handleEditor(request, response) {
  if (request.method !== 'POST' || request.headers.origin !== origin || request.headers.host !== `${host}:${port}`) {
    response.writeHead(403).end();
    return;
  }
  if (request.headers['content-type']?.split(';')[0] !== 'application/json') {
    response.writeHead(415).end();
    return;
  }

  let body = '';
  request.setEncoding('utf8');
  for await (const chunk of request) {
    body += chunk;
    if (body.length > 2048) {
      response.writeHead(413).end();
      return;
    }
  }

  let location;
  try { location = JSON.parse(body)?.location; } catch { /* malformed request */ }
  const argument = sourceArgument(location);
  if (!argument) {
    response.writeHead(400).end();
    return;
  }

  try {
    await openEditor(editor, ['--reuse-window', '--goto', argument], { timeout: 10_000 });
    response.writeHead(204).end();
  } catch (error) {
    console.error(`无法打开 VS Code：${error.message}`);
    response.writeHead(503).end();
  }
}

function proxyApi(request, response) {
  const upstream = http.request({
    hostname: host, port: apiPort, path: request.url, method: request.method,
    headers: { ...request.headers, host: `${host}:${apiPort}` },
  }, (result) => {
    response.writeHead(result.statusCode, result.headers);
    result.pipe(response);
    result.on('error', () => response.destroy());
  });
  upstream.on('error', () => {
    if (response.headersSent) response.destroy();
    else response.writeHead(502).end('MusicScope API unavailable');
  });
  response.on('close', () => upstream.destroy());
  request.on('error', () => upstream.destroy());
  request.pipe(upstream);
}

async function backendReady() {
  const pids = listenerPids(apiPort);
  if (pids.some((pid) => !belongsToInstall(pid, 'api'))) {
    throw new Error('8100 端口被另一份程序占用。请先关闭那份程序，再从本项目开启答辩定位。');
  }
  if (!pids.length) return false;
  try {
    const response = await fetch(`http://${host}:${apiPort}/health`, { signal: AbortSignal.timeout(1000) });
    return response.ok && (await response.json()).service === 'musicscope-v2-api';
  } catch {
    return false;
  }
}

async function launch() {
  const args = process.argv.slice(2);
  if (args.some((arg) => arg !== '--no-open')) throw new Error('答辩定位启动器仅支持可选参数 --no-open。');
  await assertFreePort(port);
  const stop = new AbortController();
  const interrupt = () => stop.abort();
  const signals = ['SIGINT', 'SIGTERM', 'SIGHUP'];
  for (const signal of signals) process.once(signal, interrupt);

  let backend;
  let server;
  let app;
  try {
    if (!await backendReady()) {
      console.log('正在启动本项目的 MusicScope 后端和音频引擎…');
      backend = spawn(process.execPath, [path.join(__dirname, 'mac_launcher.cjs'), '--no-open'], {
        cwd: project, stdio: 'inherit',
      });
      const deadline = Date.now() + 10 * 60 * 1000;
      while (!await backendReady()) {
        if (backend.exitCode !== null || backend.signalCode !== null || Date.now() >= deadline) {
          throw new Error('MusicScope 后端没有启动，请查看上方的启动日志。');
        }
        await delay(1000, undefined, { signal: stop.signal });
      }
    }

    process.chdir(webRoot);
    process.env.MUSICSCOPE_DEFENSE = '1';
    process.env.NEXT_PUBLIC_API_URL = origin;
    process.env.REACT_EDITOR = 'none';
    if (!existsSync(path.join(webRoot, 'node_modules/next'))) {
      throw new Error('缺少前端依赖，请先运行 MusicScope.command 完成安装。');
    }

    const next = require('../apps/web/node_modules/next');
    app = next({ dev: true, webpack: true, dir: webRoot, hostname: host, port });
    await app.prepare();
    if (stop.signal.aborted) return;

    const handle = app.getRequestHandler();
    server = http.createServer((request, response) => {
      const pathname = request.url.split('?')[0];
      if (pathname.startsWith('/api/v1/')) {
        proxyApi(request, response);
        return;
      }
      if (pathname === '/__nextjs_launch-editor') {
        response.writeHead(404).end();
        return;
      }
      const result = pathname === '/__defense_open_source' ? handleEditor(request, response) : handle(request, response);
      result.catch((error) => {
        console.error(error);
        if (response.headersSent) response.destroy();
        else response.writeHead(500).end();
      });
    });
    await new Promise((resolve, reject) => {
      server.once('error', reject);
      server.listen(port, host, resolve);
    });

    console.log(`答辩界面 ${origin}/studio`);
    console.log('在网页按 Option+Shift+I，再点要定位的元素。Esc 退出定位。');
    if (!args.includes('--no-open')) {
      spawn('/usr/bin/open', [`${origin}/studio`], { stdio: 'ignore' }).on('error', console.error);
    }
    if (!stop.signal.aborted) {
      await new Promise((resolve) => stop.signal.addEventListener('abort', resolve, { once: true }));
    }
  } finally {
    server?.close();
    server?.closeAllConnections();
    backend?.kill('SIGTERM');
    // Next's dev watchers can keep the event loop alive after close().
    if (app) setTimeout(() => process.exit(), 3000).unref();
    await app?.close();
    for (const signal of signals) process.removeListener(signal, interrupt);
  }
}

launch().catch((error) => {
  if (error.name === 'AbortError') return;
  console.error(`[答辩代码定位] ${error.message}`);
  process.exitCode = 1;
});
