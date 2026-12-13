# 前端生产镜像（两阶段构建）：
#   第 1 阶段用官方 node:24-slim（与后端 python:3.11-slim 及 CI Ubuntu 同为 glibc 环境，原生兼容
#   Vite 8 / Rolldown / LightningCSS 原生模块）执行 TypeScript 类型检查与打包，产出纯静态文件 dist/；
#   第 2 阶段只把编译好的静态文件和 Nginx 配置拷进轻量 nginx:1.27-alpine，不带 Node 和源码，体积小、攻击面小。

FROM node:24-slim AS build
WORKDIR /build/web/app

# 先只复制 package*.json 装依赖：只要没改依赖，改业务代码重新构建时这一层直接命中 Docker 缓存
COPY web/app/package.json web/app/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci

COPY web/app/ ./
RUN npm run build

FROM nginx:1.27-alpine
COPY deploy/nginx/default.conf /etc/nginx/conf.d/default.conf
COPY --from=build /build/web/app/dist /usr/share/nginx/html
EXPOSE 80
