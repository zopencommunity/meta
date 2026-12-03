FROM node:24-bookworm-slim
WORKDIR /app
COPY --chown=node:node broker.js server.js ./
USER node
ENV NODE_ENV=production
EXPOSE 8080
CMD ["node", "server.js"]
