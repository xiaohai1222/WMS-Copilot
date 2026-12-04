# ====== 阶段 1：安装依赖并构建 ======
FROM node:24-alpine AS builder
WORKDIR /app
RUN corepack enable

# 先只拷锁文件装依赖，利用分层缓存
COPY package.json pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile

# 构建期注入浏览器端 API 地址（本地默认 127.0.0.1:8100，VPS 上线时通过 build-arg 传入公网域名）
ARG NEXT_PUBLIC_AGENT_API_URL=http://127.0.0.1:8100
ENV NEXT_PUBLIC_AGENT_API_URL=$NEXT_PUBLIC_AGENT_API_URL
ENV NEXT_TELEMETRY_DISABLED=1

COPY . .
RUN pnpm build

# ====== 阶段 2：轻量运行时镜像 ======
FROM node:24-alpine AS runner
WORKDIR /app
ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    PORT=3001 \
    HOSTNAME=0.0.0.0

RUN addgroup --system --gid 1001 nodejs \
    && adduser --system --uid 1001 nextjs

# 只拷贝运行必需的 standalone 产物与静态资源
COPY --from=builder /app/public ./public
COPY --from=builder --chown=nextjs:nodejs /app/.next/standalone ./
COPY --from=builder --chown=nextjs:nodejs /app/.next/static ./.next/static

USER nextjs
EXPOSE 3001
CMD ["node", "server.js"]