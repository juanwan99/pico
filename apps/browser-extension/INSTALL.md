# 安装和本地验收

本目录是侧边栏能力的浏览器延伸，不是产品界面外壳。服务器中转属于下一步；
本步只能接通测试假服务器。源码、默认值和构建产物不含部署主机或登录凭据。

1. 在本目录执行 `npm ci`、`npm run build`。构建默认不预填地址；如需预填，
   在部署方本地通过环境变量 `VITE_BROWSER_SERVICE_URL` 传入 HTTPS 服务地址后构建。
2. Chrome 打开 `chrome://extensions`，Edge 打开 `edge://extensions`。
3. 打开“开发者模式”，点“加载已解压的扩展程序”，选择本目录的 `dist/`。
4. 点击扩展“助手”的图标，在管理页填写并保存服务地址。该设置保存在当前浏览器配置中。
5. 点击“连接”；未登录会打开该服务的 `/login` 页面，并提示先登录。
   登录后回管理页重新点“连接”，再在连接页手选标签页或标签组，点击 Allow。
6. 选中的标签进入“助手”颜色组。管理页点“断开”结束连接；关闭标签页会向服务器
   发出该标签的断开事件。每次新连接都要手选，不支持令牌免确认。
7. 更新源码并重新构建后，在扩展管理页点“重新加载”。

连接可操作的范围是所选标签/组（也可随后手动拖入更多标签）；上游仍允许读取
浏览器配置级的 Cookie。不要把标签隔离理解为 Cookie 隔离。

运行自动验收（需要 Node >=22.12、OpenSSL，Linux 有界面环境或 Xvfb）：

```bash
npm ci
PLAYWRIGHT_SKIP_BROWSER_GC=1 npx playwright install chromium
npm run build
npm run typecheck
openssl req -x509 -newkey rsa:2048 -nodes \
  -keyout "$AP_GPT_SCRATCH/extension-test.key" \
  -out "$AP_GPT_SCRATCH/extension-test.crt" -days 1 -subj '/CN=service.test'
EXT_TEST_KEY="$AP_GPT_SCRATCH/extension-test.key" \
EXT_TEST_CERT="$AP_GPT_SCRATCH/extension-test.crt" xvfb-run -a npm test
```

测试证书只在草稿目录，`service.test` 是测试假站。浏览器配置在 `$TMPDIR` 下临时创建，
结果在仓根 `.gpt-out/browser-extension/`。如果草稿绝对路径过长导致 Chromium 的
Unix socket 超长，可在共享缓存下建立指向本趟 `$TMPDIR` 的短软链，仅在测试命令里
将 `TMPDIR` 设为这条软链；实际临时文件仍落在本趟草稿中。
