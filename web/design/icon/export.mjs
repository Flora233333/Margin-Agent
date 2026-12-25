/* 把选定的图标放进正式前端：标签页用的 SVG，和手机桌面用的 PNG（用本机 Chrome 转）。先跑 gen.mjs，再运行：node web/design/icon/export.mjs */
import { copyFileSync, readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'

const file = (path) => fileURLToPath(new URL(path, import.meta.url))
const { chromium } = createRequire(file('../../app/package.json'))('@playwright/test') // 借用正式前端装好的 Playwright

copyFileSync(file('2-fold-small.svg'), file('../../app/public/favicon.svg'))
const browser = await chromium.launch({ channel: 'chrome' })
const page = await browser.newPage()
for (const [name, source, size] of [
  ['icon-180', 'phone-apple', 180],
  ['icon-192', '2-fold', 192],
  ['icon-512', '2-fold', 512],
  ['icon-round-512', 'phone-round', 512],
]) {
  const svg = readFileSync(file(`${source}.svg`), 'utf8')
  await page.setViewportSize({ width: size, height: size })
  await page.setContent(`<style>body{margin:0}svg{display:block;width:100vw}</style>${svg}`)
  await page.screenshot({ path: file(`../../app/public/${name}.png`), omitBackground: true }) // 圆角外面透明
}
await browser.close()
