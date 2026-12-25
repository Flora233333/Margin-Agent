/*
 * 字体都随前端一起打包，不从 Google 加载：在内网、或者连不上 Google 的地方也能正常显示，打开页面也不用等外部网站。
 * 中文字体切成了约 100 块，每块写明包含哪些字（unicode-range），浏览器只下载页面上用到的那几块。
 * 带 Variable 的是可变字体：一个文件包含所有粗细，不用每种粗细各下载一份。
 */

import '@fontsource-variable/noto-sans-sc'
import '@fontsource-variable/noto-serif-sc'
import '@fontsource-variable/inter'
import '@fontsource-variable/source-serif-4/opsz.css'
import '@fontsource/ibm-plex-mono/400.css'
import '@fontsource/ibm-plex-mono/500.css'
