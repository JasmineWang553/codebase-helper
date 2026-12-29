FROM node:24-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY package.json package-lock.json ./
# The skipped scripts only fetch extras for graphics cards.
RUN npm ci --omit=dev --ignore-scripts
COPY src ./src
RUN mkdir /data && chown node:node /data
# Listen inside the container. The setup command lets in only this computer.
ENV DATA_DIR=/data WEB_HOST=0.0.0.0
USER node
ENTRYPOINT ["node", "src/index.ts"]
