import { execFileSync } from 'node:child_process';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

export default async function globalSetup() {
  const directory = await mkdtemp(join(tmpdir(), 'extension-tls-'));
  try {
    execFileSync('openssl', [
      'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
      '-keyout', join(directory, 'key.pem'), '-out', join(directory, 'cert.pem'),
      '-days', '1', '-subj', '/CN=service.test',
    ], { stdio: 'pipe' });
  } catch (error) {
    await rm(directory, { recursive: true });
    throw new Error('测试证书生成失败：请确认已安装 OpenSSL，且 openssl 可在 PATH 中执行。', { cause: error });
  }
  process.env.EXT_TEST_TLS_DIR = directory;
  return async () => { await rm(directory, { recursive: true }); };
}
