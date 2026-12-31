FROM node:22.24.0-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS base
ENV NEXT_TELEMETRY_DISABLED=1 COPILOTKIT_TELEMETRY_DISABLED=true DO_NOT_TRACK=1
WORKDIR /app

FROM base AS dependencies
RUN npm install --prefix /opt/tools --no-audit --no-fund --ignore-scripts pnpm@11.25.0
ENV PATH="/opt/tools/node_modules/.bin:${PATH}"
COPY package.json pnpm-workspace.yaml pnpm-lock.yaml ./
RUN test "$(node -v)" = v22.24.0 && test "$(pnpm -v)" = 11.25.0 \
    && pnpm install --frozen-lockfile --ignore-scripts

FROM dependencies AS build
COPY tsconfig.json next.config.mjs ./
COPY src ./src
RUN --network=none pnpm build

FROM dependencies AS production
WORKDIR /production
COPY package.json pnpm-workspace.yaml pnpm-lock.yaml ./
RUN --network=none pnpm install --offline --store-dir=/app/.pnpm-store --prod --frozen-lockfile --ignore-scripts

FROM base
ENV NODE_ENV=production
COPY --from=production /production/node_modules ./node_modules
COPY --from=build /app/.next ./.next
COPY package.json next.config.mjs ./
USER node
EXPOSE 3000
CMD ["node", "node_modules/next/dist/bin/next", "start", "--hostname", "0.0.0.0", "--port", "3000"]
